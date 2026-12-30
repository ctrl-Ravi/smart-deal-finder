from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

import httpx
from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.base import utcnow
from app.db.models import AppSetting, Deal, Notification, User, UserIdentity, Wishlist
from app.services.affiliate import verify_links_converted
from app.services.forwarder import apply_promo_filters
from app.services.matcher import MatchEvaluation
from app.services.referrals import (
    build_referral_links,
    compute_effective_all_deals_cap,
    ensure_referral_code,
    get_active_referral_boost_map,
    load_cap_settings,
)
from app.services.tg_format import (
    apply_promo_filters_html,
    strip_html_tags,
    swap_urls_in_html,
    truncate_html,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClaimedNotification:
    id: int
    user_id: int
    deal_id: int
    wishlist_id: int | None
    channel_type: str
    recipient_external_id: str | None
    raw_text: str
    affiliate_text: str | None
    product_name: str
    wishlist_name: str | None
    price: Decimal | None
    original_price: Decimal | None
    discount_percent: Decimal | None
    merchant_platform: str | None
    raw_url: str | None
    url: str | None
    affiliate_provider: str | None
    image_path: str | None
    wishlist_photo_file_id: str | None
    is_price_drop: bool
    max_price: Decimal | None
    match_score: Decimal
    match_reason: str | None
    raw_html: str | None = None
    is_lowest_30d: bool = False


def enqueue_notifications(
    db: Session,
    deal: Deal,
    matches: list[MatchEvaluation],
    *,
    channel_type: str = "telegram",
) -> int:
    """
    Bulk-insert pending notification rows in the current transaction.
    Enforces Layer 4 deduplication via UNIQUE(user_id, deal_id).
    Also skips users who already hit their daily alert limit or are in quiet hours.
    """
    if not matches:
        return 0

    now = utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    user_ids = [m.user_id for m in matches]

    users_map = {
        u.id: u
        for u in db.execute(select(User).where(User.id.in_(user_ids))).scalars().all()
    }
    cap_settings = load_cap_settings(db)
    boost_map = (
        get_active_referral_boost_map(db, user_ids, now)
        if any(m.match_reason == "all_unique_deals_mode" for m in matches)
        else {}
    )
    identities_map = {
        ident.user_id: ident
        for ident in db.execute(
            select(UserIdentity).where(
                UserIdentity.user_id.in_(user_ids),
                UserIdentity.channel_type == channel_type,
                UserIdentity.is_reachable.is_(True),
            )
        )
        .scalars()
        .all()
    }

    # Layer 4b: Guard against two different deal_ids sharing the exact same dedup_key OR
    # normalized_title being notified to the same user within 48h (even across different shortlinks!).
    already_notified_users: set[int] = set()
    clean_norm = (deal.normalized_title or "").strip(" .,:;!?-–—|")
    if not deal.is_price_drop and deal.duplicate_of_id is None:
        dedup_cutoff = now - timedelta(hours=48)
        if deal.dedup_key:
            already_notified_users.update(
                db.execute(
                    select(Notification.user_id).where(
                        Notification.user_id.in_(user_ids),
                        Notification.dedup_key == deal.dedup_key,
                        Notification.channel_type == channel_type,
                        Notification.created_at >= dedup_cutoff,
                        Notification.status.in_(("pending", "processing", "sent")),
                    )
                )
                .scalars()
                .all()
            )
        if clean_norm and len(clean_norm) >= 8:
            already_notified_users.update(
                db.execute(
                    select(Notification.user_id)
                    .join(Deal, Deal.id == Notification.deal_id)
                    .where(
                        Notification.user_id.in_(user_ids),
                        Deal.normalized_title.in_([deal.normalized_title, clean_norm]),
                        Notification.channel_type == channel_type,
                        Notification.created_at >= dedup_cutoff,
                        Notification.status.in_(("pending", "processing", "sent")),
                    )
                )
                .scalars()
                .all()
            )

    # Require verified converted links for All Unique Deals alerts (never send raw ddime.in/unconverted links!)
    all_deals_conv_ok = True
    all_deals_conv_reason: str | None = None
    if any(m.match_reason == "all_unique_deals_mode" for m in matches):
        conv_text = deal.affiliate_text or (
            (deal.raw_text or "").replace(deal.raw_url, deal.affiliate_url)
            if (deal.raw_url and deal.affiliate_url and deal.affiliate_url != deal.raw_url)
            else ""
        )
        all_deals_conv_ok, all_deals_conv_reason = verify_links_converted(
            deal.raw_text or "",
            conv_text,
            provider=deal.affiliate_provider,
            converted=bool(deal.affiliate_provider and deal.affiliate_provider != "none"),
            platform=deal.merchant_platform,
        )

    rows: list[dict[str, object]] = []
    for match in matches:
        if match.user_id in already_notified_users:
            continue
        user = users_map.get(match.user_id)
        if user is None or not user.is_active or user.notifications_paused:
            continue
        if channel_type == "telegram" and match.user_id not in identities_map:
            continue

        status = "pending"
        error_message = None

        # Skip unconverted/unchanged links for All Unique Deals mode (personal wishlists still deliver!)
        if match.match_reason == "all_unique_deals_mode" and not all_deals_conv_ok:
            status = "skipped"
            error_message = f"unconverted_link:{all_deals_conv_reason}"

        # Quiet hours check (simple UTC hour check; skip alert politely)
        if user.quiet_start_hour is not None and user.quiet_end_hour is not None:
            hour = now.hour
            start, end = user.quiet_start_hour, user.quiet_end_hour
            in_quiet = (start <= hour < end) if start < end else (hour >= start or hour < end)
            if in_quiet:
                status = "skipped"
                error_message = "quiet_hours"

        # Daily alert cap + referral boost check (applies ONLY to All Unique Deals mode!)
        if status == "pending" and match.match_reason == "all_unique_deals_mode":
            global_cap = cap_settings["global_daily_cap"]
            user_boost = boost_map.get(user.id, 0)
            _base_cap, effective_cap, _src = compute_effective_all_deals_cap(user, global_cap, user_boost)
            if effective_cap is not None:
                sent_all_today = db.execute(
                    select(Notification.id).where(
                        Notification.user_id == user.id,
                        Notification.match_reason == "all_unique_deals_mode",
                        Notification.created_at >= day_start,
                        Notification.status.in_(("pending", "processing", "sent")),
                    )
                ).all()
                if len(sent_all_today) >= effective_cap:
                    status = "skipped"
                    error_message = "daily_alert_limit_reached"

        rows.append(
            {
                "user_id": match.user_id,
                "deal_id": deal.id,
                "wishlist_id": match.wishlist_id,
                "channel_type": channel_type,
                "dedup_key": deal.dedup_key,
                "match_score": match.score,
                "match_reason": match.match_reason,
                "status": status,
                "retry_count": 0,
                "next_retry_at": None,
                "error_message": error_message,
                "created_at": now,
            }
        )

    if not rows:
        return 0

    dialect = db.bind.dialect.name if db.bind is not None else "sqlite"
    if dialect == "postgresql":
        stmt = (
            pg_insert(Notification)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["user_id", "deal_id"])
            .returning(Notification.id)
        )
    else:
        stmt = (
            sqlite_insert(Notification)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["user_id", "deal_id"])
            .returning(Notification.id)
        )

    result = db.execute(stmt)
    return len(result.scalars().all())


def claim_notifications(
    db: Session,
    *,
    channel_type: str = "telegram",
    limit: int = 25,
    min_age_seconds: int = 0,
) -> list[ClaimedNotification]:
    """
    Atomically claim ready outbox rows using FOR UPDATE SKIP LOCKED on PostgreSQL
    (and safe guarded selection on SQLite).
    min_age_seconds lets the background sweeper avoid stealing brand-new rows whose
    in-memory photo bytes are still being uploaded by the live ingest task!
    """
    now = utcnow()
    stale_lock_cutoff = now - timedelta(minutes=5)
    pending_conds = [
        Notification.status == "pending",
        or_(Notification.next_retry_at.is_(None), Notification.next_retry_at <= now),
    ]
    if min_age_seconds > 0:
        pending_conds.append(Notification.created_at <= (now - timedelta(seconds=min_age_seconds)))

    stmt = (
        select(Notification)
        .where(
            Notification.channel_type == channel_type,
            or_(
                and_(*pending_conds),
                and_(
                    Notification.status == "processing",
                    Notification.locked_at.is_not(None),
                    Notification.locked_at <= stale_lock_cutoff,
                ),
            ),
        )
        .order_by(Notification.id.asc())
        .limit(limit)
    )

    dialect = db.bind.dialect.name if db.bind is not None else "sqlite"
    if dialect == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)

    rows = list(db.execute(stmt).scalars().all())
    if not rows:
        return []

    for row in rows:
        row.status = "processing"
        row.locked_at = now
    db.commit()

    deal_ids = {r.deal_id for r in rows}
    user_ids = {r.user_id for r in rows}
    wishlist_ids = {r.wishlist_id for r in rows if r.wishlist_id is not None}

    deals = {d.id: d for d in db.execute(select(Deal).where(Deal.id.in_(deal_ids))).scalars().all()}
    wishlists = (
        {w.id: w for w in db.execute(select(Wishlist).where(Wishlist.id.in_(wishlist_ids))).scalars().all()}
        if wishlist_ids
        else {}
    )
    identities = {
        i.user_id: i
        for i in db.execute(
            select(UserIdentity).where(
                UserIdentity.user_id.in_(user_ids),
                UserIdentity.channel_type == channel_type,
            )
        )
        .scalars()
        .all()
    }

    # Compute 30-day lowest-price badges in ONE grouped query (zero N+1!)
    lowest_30d_deal_ids: set[int] = set()
    priced_keys = list({d.dedup_key for d in deals.values() if d.price is not None and d.dedup_key})
    if priced_keys:
        from sqlalchemy import func as _func

        cutoff_30d = now - timedelta(days=30)
        hist_rows = dict(
            db.execute(
                select(Deal.dedup_key, _func.min(Deal.price))
                .where(
                    Deal.dedup_key.in_(priced_keys),
                    Deal.price.is_not(None),
                    Deal.created_at >= cutoff_30d,
                    Deal.id.notin_(list(deal_ids)),
                )
                .group_by(Deal.dedup_key)
            ).all()
        )
        for d in deals.values():
            if d.price is None or not d.dedup_key:
                continue
            prev_min = hist_rows.get(d.dedup_key)
            if prev_min is not None and d.price < prev_min:
                lowest_30d_deal_ids.add(d.id)

    claimed: list[ClaimedNotification] = []
    for row in rows:
        deal = deals.get(row.deal_id)
        if deal is None:
            continue
        wishlist = wishlists.get(row.wishlist_id) if row.wishlist_id else None
        ident = identities.get(row.user_id)
        target_url = deal.affiliate_url or deal.raw_url

        claimed.append(
            ClaimedNotification(
                id=row.id,
                user_id=row.user_id,
                deal_id=row.deal_id,
                wishlist_id=row.wishlist_id,
                channel_type=row.channel_type,
                recipient_external_id=ident.external_id if ident else None,
                raw_text=deal.raw_text,
                affiliate_text=deal.affiliate_text,
                product_name=deal.product_name,
                wishlist_name=wishlist.product_name if wishlist else None,
                price=deal.price,
                original_price=deal.original_price,
                discount_percent=deal.discount_percent,
                merchant_platform=deal.merchant_platform,
                raw_url=deal.raw_url,
                url=target_url,
                affiliate_provider=deal.affiliate_provider,
                image_path=deal.image_path,
                wishlist_photo_file_id=deal.wishlist_photo_file_id,
                is_price_drop=deal.is_price_drop,
                max_price=wishlist.max_price if wishlist else None,
                match_score=row.match_score,
                match_reason=row.match_reason,
                raw_html=deal.raw_html,
                is_lowest_30d=deal.id in lowest_30d_deal_ids,
            )
        )
    return claimed


def ack_notification(
    db: Session,
    notification_id: int,
    *,
    status: str,
    error_message: str | None = None,
    retry_after_seconds: int | None = None,
    user_blocked: bool = False,
    max_retries: int = 5,
) -> Notification | None:
    """Update delivery state with exponential backoff or 403 auto-disable."""
    notif = db.get(Notification, notification_id)
    if notif is None:
        return None

    now = utcnow()
    notif.locked_at = None

    if status == "sent":
        notif.status = "sent"
        notif.sent_at = now
        notif.error_message = None
        notif.next_retry_at = None
    elif user_blocked:
        notif.status = "failed"
        notif.error_message = error_message or "user_blocked_bot"
        notif.next_retry_at = None
        ident = db.execute(
            select(UserIdentity).where(
                UserIdentity.user_id == notif.user_id,
                UserIdentity.channel_type == notif.channel_type,
            )
        ).scalar_one_or_none()
        if ident is not None:
            ident.is_reachable = False
    elif status == "retry":
        notif.retry_count += 1
        notif.error_message = error_message
        if notif.retry_count >= max_retries:
            notif.status = "failed"
            notif.next_retry_at = None
        else:
            delay = retry_after_seconds if retry_after_seconds is not None else min(600, 15 * (2 ** (notif.retry_count - 1)))
            notif.status = "pending"
            notif.next_retry_at = now + timedelta(seconds=delay)
    else:
        notif.status = "failed"
        notif.error_message = error_message
        notif.next_retry_at = None

    db.commit()
    db.refresh(notif)
    return notif


def load_wishlist_filters(db: Session) -> dict[str, Any]:
    """Load global Wishlist Bot replace/blacklist/footer filters from app_settings."""
    setting = db.get(AppSetting, "wishlist_filters")
    data = setting.value if (setting is not None and isinstance(setting.value, dict)) else {}
    return {
        "replace_rules": data.get("replace_rules") if isinstance(data.get("replace_rules"), dict) else {},
        "blacklist_phrases": data.get("blacklist_phrases") if isinstance(data.get("blacklist_phrases"), list) else [],
        "footer_text": str(data.get("footer_text")).strip() if data.get("footer_text") else None,
    }


def format_deal_alert(
    item: ClaimedNotification,
    *,
    max_length: int = 4096,
    replace_rules: dict[str, str] | None = None,
    blacklist_phrases: list[str] | None = None,
    footer_text: str | None = None,
) -> str:
    """
    Preserve the original deal post AS-IS, applying global Wishlist Bot promo cleanup
    (blacklist lines, @mention/word replacements, optional footer) and swapping the
    product URL with the converted EarnKaro/Affiliaters affiliate URL.
    """
    if item.match_reason == "all_unique_deals_mode":
        footer_badge = "⚡ <i>Fresh Deal Alert</i>"
    elif item.is_price_drop:
        label = item.wishlist_name or item.product_name
        footer_badge = (
            f"📉 <i>Price drop! You are receiving this post because you saved "
            f"<b>{html.escape(label)}</b> in your wishlist.</i>"
        )
    else:
        label = item.wishlist_name or item.product_name
        footer_badge = (
            f"🎯 <i>You are receiving this post because you saved "
            f"<b>{html.escape(label)}</b> in your wishlist.</i>"
        )

    escaped_body: str | None = None
    if item.raw_html:
        swapped = swap_urls_in_html(
            item.raw_html,
            raw_text=item.raw_text or "",
            converted_text=item.affiliate_text,
            raw_url=item.raw_url,
            affiliate_url=item.url,
        )
        if swapped is not None:
            escaped_body = (
                apply_promo_filters_html(swapped, blacklist_phrases, replace_rules)
                if (replace_rules or blacklist_phrases)
                else swapped
            )

    if escaped_body is None:
        body_text = (item.affiliate_text or item.raw_text or item.product_name).strip()
        if replace_rules or blacklist_phrases:
            body_text = apply_promo_filters(body_text, blacklist_phrases, replace_rules)
        if not item.affiliate_text and item.raw_url and item.url and item.url != item.raw_url:
            body_text = body_text.replace(item.raw_url, item.url)
        escaped_body = html.escape(body_text)

    if footer_text:
        escaped_body = f"{escaped_body}\n\n{html.escape(footer_text)}"
    if item.is_lowest_30d:
        escaped_body = f"{escaped_body}\n\n🔥 <b>Lowest price seen in 30 days!</b>"

    full = f"{escaped_body}\n\n{footer_badge}"
    if len(full) <= max_length:
        return full
    available = max(40, max_length - len(footer_badge) - 2)
    return f"{truncate_html(escaped_body, available)}\n\n{footer_badge}"


async def dispatch_pending_telegram_notifications(
    db: Session,
    settings: Settings,
    *,
    limit: int | None = None,
    min_age_seconds: int = 0,
    inline_images: dict[int, bytes] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, int]:
    """
    Claim pending Telegram notifications and send them concurrently.
    Upload-once optimization: if a deal has photo bytes (in-memory or fallback file),
    upload ONCE to Telegram for the first recipient, cache deal.wishlist_photo_file_id,
    and send that hosted file_id to all remaining users (zero re-upload, zero disk needed!).
    """
    stats = {"claimed": 0, "sent": 0, "retried": 0, "failed": 0, "blocked": 0}
    if not settings.wishlist_bot_token:
        return stats

    batch = claim_notifications(
        db,
        channel_type="telegram",
        limit=limit or settings.outbox_batch_size,
        min_age_seconds=min_age_seconds,
    )
    stats["claimed"] = len(batch)
    if not batch:
        await send_pending_cap_notices(db, settings, http_client=http_client)
        return stats

    import json as _json

    wl_filters = load_wishlist_filters(db)
    repl_rules = wl_filters["replace_rules"]
    bl_phrases = wl_filters["blacklist_phrases"]
    wl_footer = wl_filters["footer_text"]

    semaphore = asyncio.Semaphore(max(1, settings.telegram_send_concurrency))
    msg_url = f"https://api.telegram.org/bot{settings.wishlist_bot_token}/sendMessage"
    photo_url = f"https://api.telegram.org/bot{settings.wishlist_bot_token}/sendPhoto"
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0)

    # Seed per-deal cached file_id map so batch recipients share 1 upload
    file_id_by_deal: dict[int, str] = {
        item.deal_id: item.wishlist_photo_file_id
        for item in batch
        if item.wishlist_photo_file_id
    }
    upload_locks: dict[int, asyncio.Lock] = {}

    def _get_photo_bytes(item: ClaimedNotification) -> bytes | None:
        if inline_images and item.deal_id in inline_images:
            return inline_images[item.deal_id]
        if item.image_path:
            p = Path(item.image_path)
            if p.is_file():
                return p.read_bytes()
        return None

    async def _send_one(item: ClaimedNotification) -> tuple[ClaimedNotification, str, str | None, int | None, bool, str | None]:
        if not item.recipient_external_id:
            return item, "failed", "missing_telegram_chat_id", None, False, None

        reply_markup = (
            {"inline_keyboard": [[{"text": "View Deal", "url": item.url}]]}
            if item.url
            else None
        )
        learned_file_id: str | None = None

        async with semaphore:
            resp: httpx.Response | None = None
            has_photo = (
                item.deal_id in file_id_by_deal
                or (inline_images and item.deal_id in inline_images)
                or (item.image_path and Path(item.image_path).is_file())
            )
            if has_photo:
                # Serialize only the FIRST upload per deal so remaining users reuse file_id
                lock = upload_locks.setdefault(item.deal_id, asyncio.Lock())
                async with lock:
                    fid = file_id_by_deal.get(item.deal_id)
                    if fid:
                        payload_photo: dict[str, object] = {
                            "chat_id": item.recipient_external_id,
                            "photo": fid,
                            "caption": format_deal_alert(
                                item,
                                max_length=1024,
                                replace_rules=repl_rules,
                                blacklist_phrases=bl_phrases,
                                footer_text=wl_footer,
                            ),
                            "parse_mode": "HTML",
                        }
                        if reply_markup is not None:
                            payload_photo["reply_markup"] = reply_markup
                        try:
                            resp = await client.post(photo_url, json=payload_photo)
                        except httpx.HTTPError as exc:
                            logger.warning("sendPhoto file_id error deal=%s: %s", item.deal_id, exc)
                            resp = None
                    else:
                        photo_bytes = _get_photo_bytes(item)
                        if photo_bytes:
                            form_data: dict[str, str] = {
                                "chat_id": item.recipient_external_id,
                                "caption": format_deal_alert(
                                    item,
                                    max_length=1024,
                                    replace_rules=repl_rules,
                                    blacklist_phrases=bl_phrases,
                                    footer_text=wl_footer,
                                ),
                                "parse_mode": "HTML",
                            }
                            if reply_markup is not None:
                                form_data["reply_markup"] = _json.dumps(reply_markup)
                            try:
                                resp = await client.post(
                                    photo_url,
                                    data=form_data,
                                    files={"photo": (f"deal_{item.deal_id}.jpg", photo_bytes, "image/jpeg")},
                                )
                                if resp.status_code == 200:
                                    photos = (resp.json().get("result") or {}).get("photo") or []
                                    if photos and photos[-1].get("file_id"):
                                        learned_file_id = str(photos[-1]["file_id"])
                                        file_id_by_deal[item.deal_id] = learned_file_id
                            except httpx.HTTPError as exc:
                                logger.warning("sendPhoto upload error deal=%s: %s", item.deal_id, exc)
                                resp = None

                    if resp is not None and resp.status_code == 400 and "parse entities" in resp.text.lower():
                        plain_cap = strip_html_tags(
                            format_deal_alert(
                                item,
                                max_length=1024,
                                replace_rules=repl_rules,
                                blacklist_phrases=bl_phrases,
                                footer_text=wl_footer,
                            )
                        )[:1024]
                        fid_retry = file_id_by_deal.get(item.deal_id)
                        if fid_retry:
                            payload_plain: dict[str, object] = {
                                "chat_id": item.recipient_external_id,
                                "photo": fid_retry,
                                "caption": plain_cap,
                            }
                            if reply_markup is not None:
                                payload_plain["reply_markup"] = reply_markup
                            resp = await client.post(photo_url, json=payload_plain)
                        else:
                            photo_bytes_retry = _get_photo_bytes(item)
                            if photo_bytes_retry:
                                form_plain: dict[str, str] = {
                                    "chat_id": item.recipient_external_id,
                                    "caption": plain_cap,
                                }
                                if reply_markup is not None:
                                    form_plain["reply_markup"] = _json.dumps(reply_markup)
                                resp = await client.post(
                                    photo_url,
                                    data=form_plain,
                                    files={"photo": (f"deal_{item.deal_id}.jpg", photo_bytes_retry, "image/jpeg")},
                                )
                                if resp.status_code == 200:
                                    photos = (resp.json().get("result") or {}).get("photo") or []
                                    if photos and photos[-1].get("file_id"):
                                        learned_file_id = str(photos[-1]["file_id"])
                                        file_id_by_deal[item.deal_id] = learned_file_id

                    if resp is not None and resp.status_code != 200:
                        logger.warning(
                            "sendPhoto returned HTTP %s for deal=%s; falling back to sendMessage",
                            resp.status_code,
                            item.deal_id,
                        )
                        resp = None

            if resp is None:
                alert_html = format_deal_alert(
                    item,
                    max_length=4096,
                    replace_rules=repl_rules,
                    blacklist_phrases=bl_phrases,
                    footer_text=wl_footer,
                )
                payload: dict[str, object] = {
                    "chat_id": item.recipient_external_id,
                    "text": alert_html,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
                if reply_markup is not None:
                    payload["reply_markup"] = reply_markup
                try:
                    resp = await client.post(msg_url, json=payload)
                    if resp.status_code == 400 and "parse entities" in resp.text.lower():
                        plain_payload: dict[str, object] = {
                            "chat_id": item.recipient_external_id,
                            "text": strip_html_tags(alert_html)[:4096],
                            "disable_web_page_preview": True,
                        }
                        if reply_markup is not None:
                            plain_payload["reply_markup"] = reply_markup
                        resp = await client.post(msg_url, json=plain_payload)
                except httpx.HTTPError as exc:
                    return item, "retry", f"http_error:{type(exc).__name__}", None, False, learned_file_id

        if resp.status_code == 200:
            return item, "sent", None, None, False, learned_file_id

        try:
            body = resp.json()
        except ValueError:
            body = {}
        desc = str(body.get("description") or resp.text[:160])

        if resp.status_code == 429:
            retry_after = int(body.get("parameters", {}).get("retry_after", 30))
            return item, "retry", f"429:{desc}", retry_after, False, learned_file_id
        if resp.status_code == 403:
            return item, "failed", f"403:{desc}", None, True, learned_file_id
        if 500 <= resp.status_code < 600:
            return item, "retry", f"{resp.status_code}:{desc}", None, False, learned_file_id
        return item, "failed", f"{resp.status_code}:{desc}", None, False, learned_file_id

    try:
        outcomes = await asyncio.gather(*(_send_one(item) for item in batch))
    finally:
        if owns_client:
            await client.aclose()

    # Persist any newly learned Telegram file_ids (so future retries/users never need disk!)
    for deal_id, fid in file_id_by_deal.items():
        deal_obj = db.get(Deal, deal_id)
        if deal_obj is not None and not deal_obj.wishlist_photo_file_id:
            deal_obj.wishlist_photo_file_id = fid
    db.commit()

    for item, status, error, retry_after, blocked, _fid in outcomes:
        ack_notification(
            db,
            item.id,
            status=status,
            error_message=error,
            retry_after_seconds=retry_after,
            user_blocked=blocked,
            max_retries=settings.outbox_max_retries,
        )
        if status == "sent":
            stats["sent"] += 1
        elif blocked:
            stats["blocked"] += 1
            stats["failed"] += 1
        elif status == "retry":
            stats["retried"] += 1
        else:
            stats["failed"] += 1

    await send_pending_cap_notices(db, settings, http_client=http_client)
    return stats


async def send_pending_cap_notices(
    db: Session,
    settings: Settings,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> int:
    """
    Send at most ONE polite cap-reached message per UTC day to users whose All Unique Deals
    alert was skipped due to daily_alert_limit_reached, including their referral deep link.
    """
    if not settings.wishlist_bot_token:
        return 0

    now = utcnow()
    today_str = now.strftime("%Y-%m-%d")
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    skipped_user_ids = list(
        db.execute(
            select(Notification.user_id)
            .where(
                Notification.channel_type == "telegram",
                Notification.created_at >= day_start,
                Notification.status == "skipped",
                Notification.error_message == "daily_alert_limit_reached",
            )
            .distinct()
        )
        .scalars()
        .all()
    )
    if not skipped_user_ids:
        return 0

    candidates = list(
        db.execute(
            select(User).where(
                User.id.in_(skipped_user_ids),
                or_(User.cap_notice_sent_date.is_(None), User.cap_notice_sent_date != today_str),
            )
        )
        .scalars()
        .all()
    )
    if not candidates:
        return 0

    cap_cfg = load_cap_settings(db)
    boost_map = get_active_referral_boost_map(db, [u.id for u in candidates], now)
    bonus = int(cap_cfg["referral_bonus_per_day"] or 100)
    days = int(cap_cfg["referral_bonus_days"] or 30)

    identities = {
        i.user_id: i.external_id
        for i in db.execute(
            select(UserIdentity).where(
                UserIdentity.user_id.in_([u.id for u in candidates]),
                UserIdentity.channel_type == "telegram",
                UserIdentity.is_reachable.is_(True),
            )
        )
        .scalars()
        .all()
    }

    # Mark sent date BEFORE making network calls so concurrent sweeps never double-notify
    targets: list[tuple[str, str, dict[str, object]]] = []
    for u in candidates:
        chat_id = identities.get(u.id)
        if not chat_id:
            continue
        u.cap_notice_sent_date = today_str
        code = ensure_referral_code(db, u)
        deep_link, share_url = build_referral_links(settings.wishlist_bot_username, code)
        base_cap, eff_cap, _src = compute_effective_all_deals_cap(u, cap_cfg["global_daily_cap"], boost_map.get(u.id, 0))
        limit_txt = f"{eff_cap}/day" if eff_cap is not None else "your daily limit"
        text = (
            f"<b>Daily All Unique Deals Limit Reached ({limit_txt}) ⚡</b>\n\n"
            f"You've received today's All Unique Deals quota. "
            f"<i>Your personal wishlist matches will still arrive normally!</i>\n\n"
            f"Want more deals? Invite a friend with your link — once they add a wishlist "
            f"or enable All Unique Deals, you get <b>+{bonus}/day extra deals for {days} days</b>!\n\n"
            f"🔗 <code>{html.escape(deep_link)}</code>"
        )
        markup: dict[str, object] = {
            "inline_keyboard": [
                [{"text": "🚀 Share Referral Link", "url": share_url}],
                [{"text": "🎁 My Referrals", "callback_data": "menu:refer"}],
            ]
        }
        targets.append((chat_id, text, markup))

    db.commit()
    if not targets:
        return 0

    msg_url = f"https://api.telegram.org/bot{settings.wishlist_bot_token}/sendMessage"
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=10.0)
    sent = 0
    try:
        for chat_id, text, markup in targets:
            try:
                resp = await client.post(
                    msg_url,
                    json={
                        "chat_id": chat_id,
                        "text": text,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                        "reply_markup": markup,
                    },
                )
                if resp.status_code == 200:
                    sent += 1
            except httpx.HTTPError as exc:
                logger.warning("Failed sending cap notice chat=%s: %s", chat_id, exc)
    finally:
        if owns_client:
            await client.aclose()
    return sent


def cleanup_old_media(media_dir: str, max_age_hours: int = 24) -> int:
    """Delete any temporary fallback media files older than max_age_hours."""
    import time

    base = Path(media_dir)
    if not base.is_dir():
        return 0
    cutoff = time.time() - (max_age_hours * 3600)
    removed = 0
    for f in base.glob("deal_*.jpg"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def count_pending_notifications(db: Session, channel_type: str = "telegram") -> int:
    return len(
        db.execute(
            select(Notification.id).where(
                Notification.channel_type == channel_type,
                Notification.status == "pending",
            )
        ).all()
    )


def summarize_user_wishlists(wishlists: Iterable[Wishlist]) -> str:
    items = list(wishlists)
    if not items:
        return "Your wishlist is empty.\nUse:\n<code>/add Samsung 990 EVO SSD 1TB | 5000</code>"

    lines = ["<b>Your Active Wishlists:</b>", ""]
    for w in items:
        parts = [f"• <b>#{w.id}</b> {html.escape(w.product_name)}"]
        meta: list[str] = []
        if w.max_price is not None:
            meta.append(f"≤ ₹{w.max_price:,.0f}")
        if w.min_discount_percent is not None:
            meta.append(f"≥ {w.min_discount_percent:.0f}% off")
        if w.preferred_platforms:
            meta.append("/".join(w.preferred_platforms))
        if meta:
            parts.append(f"({', '.join(meta)})")
        lines.append(" ".join(parts))
    lines.extend(["", "Remove: <code>/remove &lt;id&gt;</code>"])
    return "\n".join(lines)
