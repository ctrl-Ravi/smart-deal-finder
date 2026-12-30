from __future__ import annotations

import html
import logging
import re
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock

import httpx
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.base import utcnow
from app.db.models import Deal, ForwardLog, ForwardRule
from app.services.affiliate import AffiliateConverter, verify_links_converted
from app.services.normalizer import extract_urls
from app.services.tg_format import (
    apply_promo_filters_html,
    strip_html_tags,
    swap_urls_in_html,
    truncate_html,
)

logger = logging.getLogger(__name__)

_NON_DEAL_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "twitter.com",
    "x.com",
    "facebook.com",
    "t.me",
    "telegram.me",
    "whatsapp.com",
)


def is_forwardable_real_deal(deal: Deal) -> bool:
    """
    Filter out non-shopping noise (YouTube videos, chat announcements, links-less posts)
    before polluting destination channels OR the Drafts queue.
    """
    if deal.is_expired:
        return False
    if not deal.raw_url:
        return False
    low_url = deal.raw_url.lower()
    if any(dom in low_url for dom in _NON_DEAL_DOMAINS):
        return False
    return bool(
        deal.merchant_platform is not None
        or deal.price is not None
        or deal.discount_percent is not None
    )

# Bounded in-memory lock to prevent same-second duplicate posts to the same destination channel
_CHANNEL_DEDUP_LOCK = Lock()
_CHANNEL_SENT_KEYS: OrderedDict[tuple[int, str], datetime] = OrderedDict()
_CHANNEL_SENT_MAX = 2000


def _claim_channel_key(rule_id: int, key: str, ttl_hours: int) -> bool:
    if not key:
        return True
    now = utcnow()
    cutoff = now - timedelta(hours=max(1, ttl_hours))
    full_key = (rule_id, key)
    with _CHANNEL_DEDUP_LOCK:
        ts = _CHANNEL_SENT_KEYS.get(full_key)
        if ts is not None and ts >= cutoff:
            return False
        _CHANNEL_SENT_KEYS[full_key] = now
        _CHANNEL_SENT_KEYS.move_to_end(full_key)
        while len(_CHANNEL_SENT_KEYS) > _CHANNEL_SENT_MAX:
            _CHANNEL_SENT_KEYS.popitem(last=False)
        return True


def _release_channel_key(rule_id: int, key: str) -> None:
    if not key:
        return
    with _CHANNEL_DEDUP_LOCK:
        _CHANNEL_SENT_KEYS.pop((rule_id, key), None)


def clear_channel_dedup_cache() -> None:
    """Helper for tests."""
    with _CHANNEL_DEDUP_LOCK:
        _CHANNEL_SENT_KEYS.clear()


def rule_has_custom_affiliate(rule: ForwardRule) -> bool:
    return bool(
        (rule.custom_affiliaters_api_key and rule.custom_affiliaters_api_key.strip())
        or (rule.custom_earnkaro_api_key and rule.custom_earnkaro_api_key.strip())
        or (rule.custom_amazon_tag and rule.custom_amazon_tag.strip())
        or (rule.custom_priority and rule.custom_priority.strip())
    )


def build_rule_affiliate_converter(base_settings: Settings, rule: ForwardRule) -> AffiliateConverter:
    """Build an isolated per-rule AffiliateConverter using that rule's custom API keys/tag/priority."""
    updates: dict[str, object] = {}
    if rule.custom_affiliaters_api_key and rule.custom_affiliaters_api_key.strip():
        updates["affiliaters_api_key"] = rule.custom_affiliaters_api_key.strip()
    if rule.custom_earnkaro_api_key and rule.custom_earnkaro_api_key.strip():
        updates["earnkaro_api_key"] = rule.custom_earnkaro_api_key.strip()
    if rule.custom_priority and rule.custom_priority.strip():
        updates["affiliate_priority_amazon"] = rule.custom_priority.strip()
        updates["affiliate_priority_default"] = rule.custom_priority.strip()
    if rule.custom_amazon_tag and rule.custom_amazon_tag.strip():
        updates["amazon_associate_tag"] = rule.custom_amazon_tag.strip()
        updates["enable_global_amazon_direct"] = True
    else:
        updates["enable_global_amazon_direct"] = False
    rule_settings = base_settings.model_copy(update=updates)
    return AffiliateConverter(rule_settings)


def get_matching_forward_rules(
    db: Session,
    *,
    source_id: int | None,
    is_duplicate: bool,
    is_expired: bool,
) -> list[ForwardRule]:
    """Return active ForwardRules that match the given incoming deal source."""
    if is_expired:
        return []
    rules = list(
        db.execute(select(ForwardRule).where(ForwardRule.is_active.is_(True))).scalars().all()
    )
    matched: list[ForwardRule] = []
    for rule in rules:
        if is_duplicate and rule.skip_duplicates:
            continue
        src_filter = [int(x) for x in (rule.source_ids or [])]
        if not src_filter or (source_id is not None and source_id in src_filter):
            matched.append(rule)
    return matched


def _already_sent_to_rule(
    db: Session,
    rule_id: int,
    dedup_key: str,
    norm_title: str,
    ttl_hours: int,
) -> bool:
    cutoff = utcnow() - timedelta(hours=max(1, ttl_hours))
    clean_norm = (norm_title or "").strip(" .,:;!?-–—|")
    conds = [ForwardLog.dedup_key == dedup_key] if dedup_key else []
    if clean_norm and len(clean_norm) >= 8:
        conds.append(ForwardLog.normalized_title == clean_norm)
    if not conds:
        return False
    hit = db.execute(
        select(ForwardLog.id)
        .where(
            ForwardLog.rule_id == rule_id,
            ForwardLog.status == "sent",
            ForwardLog.created_at >= cutoff,
            or_(*conds),
        )
        .limit(1)
    ).scalar_one_or_none()
    return hit is not None


def apply_promo_filters(
    text: str,
    blacklist_phrases: list[str] | None,
    replace_rules: dict[str, str] | None,
) -> str:
    """Strip lines matching blacklisted phrases and apply case-insensitive text replacements."""
    lines = text.splitlines()
    bl = [p.strip().lower() for p in (blacklist_phrases or []) if p and p.strip()]
    if bl:
        lines = [line for line in lines if not any(phrase in line.lower() for phrase in bl)]
    result = "\n".join(lines).strip()

    if replace_rules:
        for find_str, repl_str in replace_rules.items():
            if find_str:
                result = re.sub(re.escape(find_str), str(repl_str), result, flags=re.IGNORECASE)
    return result.strip()


def format_forwarded_text(
    rule: ForwardRule,
    deal: Deal,
    *,
    converted_text_override: str | None = None,
    converted_url_override: str | None = None,
    max_length: int = 4096,
) -> str:
    """Format exact original deal text (preserving Telegram HTML formatting when available) with promo cleanup, header/footer, and affiliate URL swap."""
    eff_url = converted_url_override if converted_url_override is not None else deal.affiliate_url
    conv_text = converted_text_override if converted_text_override is not None else deal.affiliate_text

    body_html: str | None = None
    if deal.raw_html:
        if rule.apply_affiliate:
            swapped = swap_urls_in_html(
                deal.raw_html,
                raw_text=deal.raw_text or "",
                converted_text=conv_text,
                raw_url=deal.raw_url,
                affiliate_url=eff_url,
            )
            if swapped is not None:
                body_html = apply_promo_filters_html(swapped, rule.blacklist_phrases, rule.replace_rules)
        else:
            body_html = apply_promo_filters_html(deal.raw_html, rule.blacklist_phrases, rule.replace_rules)

    if body_html is None:
        if rule.apply_affiliate:
            source_body = (
                converted_text_override
                if converted_text_override is not None
                else (deal.affiliate_text or deal.raw_text or deal.product_name)
            )
        else:
            source_body = deal.raw_text or deal.product_name

        body = source_body.strip()
        body = apply_promo_filters(body, rule.blacklist_phrases, rule.replace_rules)

        if (
            rule.apply_affiliate
            and converted_text_override is None
            and not deal.affiliate_text
            and deal.raw_url
            and eff_url
            and eff_url != deal.raw_url
        ):
            body = body.replace(deal.raw_url, eff_url)
        body_html = html.escape(body) if body else ""

    parts: list[str] = []
    if rule.header_text and rule.header_text.strip():
        parts.append(html.escape(rule.header_text.strip()))
    if body_html:
        parts.append(body_html)
    if rule.footer_text and rule.footer_text.strip():
        parts.append(html.escape(rule.footer_text.strip()))

    full = "\n\n".join(parts)
    return truncate_html(full, max_length)


async def _send_to_channel(
    client: httpx.AsyncClient,
    settings: Settings,
    *,
    destination_chat_id: str,
    text_html: str,
    caption_html: str,
    include_image: bool,
    image_file_id: str | None,
    cached_bytes: bytes | None,
    deal_id: int | None = None,
) -> tuple[bool, str | None, str | None]:
    """Send photo (with file_id reuse) or text message to a channel. Returns (ok, learned_file_id, err)."""
    msg_url = f"https://api.telegram.org/bot{settings.listener_bot_token}/sendMessage"
    photo_url = f"https://api.telegram.org/bot{settings.listener_bot_token}/sendPhoto"
    resp: httpx.Response | None = None
    learned_fid = image_file_id

    if include_image and (image_file_id or cached_bytes):
        try:
            if image_file_id:
                resp = await client.post(
                    photo_url,
                    json={
                        "chat_id": destination_chat_id,
                        "photo": image_file_id,
                        "caption": caption_html,
                        "parse_mode": "HTML",
                    },
                )
            elif cached_bytes:
                resp = await client.post(
                    photo_url,
                    data={
                        "chat_id": destination_chat_id,
                        "caption": caption_html,
                        "parse_mode": "HTML",
                    },
                    files={"photo": (f"deal_{deal_id or 0}.jpg", cached_bytes, "image/jpeg")},
                )
            if resp is not None and resp.status_code == 200:
                if not learned_fid:
                    photos = (resp.json().get("result") or {}).get("photo") or []
                    if photos and photos[-1].get("file_id"):
                        learned_fid = str(photos[-1]["file_id"])
            elif resp is not None and resp.status_code == 400 and "parse entities" in resp.text.lower():
                # 1-time plain-text photo fallback so a rare HTML entity quirk never drops formatting photo
                plain_cap = strip_html_tags(caption_html)[:1024]
                if image_file_id:
                    resp = await client.post(
                        photo_url,
                        json={
                            "chat_id": destination_chat_id,
                            "photo": image_file_id,
                            "caption": plain_cap,
                        },
                    )
                elif cached_bytes:
                    resp = await client.post(
                        photo_url,
                        data={"chat_id": destination_chat_id, "caption": plain_cap},
                        files={"photo": (f"deal_{deal_id or 0}.jpg", cached_bytes, "image/jpeg")},
                    )
                if resp is not None and resp.status_code == 200:
                    if not learned_fid:
                        photos = (resp.json().get("result") or {}).get("photo") or []
                        if photos and photos[-1].get("file_id"):
                            learned_fid = str(photos[-1]["file_id"])
                else:
                    resp = None
            elif resp is not None:
                logger.warning("sendPhoto HTTP %s -> %s; falling back to text", resp.status_code, resp.text[:140])
                resp = None
        except httpx.HTTPError as exc:
            logger.warning("sendPhoto error: %s", exc)
            resp = None

    if resp is None:
        try:
            resp = await client.post(
                msg_url,
                json={
                    "chat_id": destination_chat_id,
                    "text": text_html,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            if resp.status_code == 400 and "parse entities" in resp.text.lower():
                resp = await client.post(
                    msg_url,
                    json={
                        "chat_id": destination_chat_id,
                        "text": strip_html_tags(text_html)[:4096],
                        "disable_web_page_preview": True,
                    },
                )
        except httpx.HTTPError as exc:
            return False, learned_fid, f"http_error:{type(exc).__name__}"

    if resp.status_code == 200:
        return True, learned_fid, None
    return False, learned_fid, f"HTTP {resp.status_code}: {resp.text[:160]}"


async def execute_forward_rules(
    db: Session,
    settings: Settings,
    deal: Deal,
    rules: list[ForwardRule],
    *,
    image_bytes: bytes | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, int]:
    """
    Send deal to destination channel(s) using Listener Bot token with:
      - Channel-level duplicate protection (forward_logs + atomic memory lock)
      - Optional per-rule custom Affiliaters / EarnKaro API key / Amazon tag / priority
      - Strict conversion verification gate: if link didn't change, saves as DRAFT instead of posting!
    """
    stats = {"rules_matched": len(rules), "forwarded": 0, "drafted": 0, "skipped_dup": 0, "failed": 0}
    if not rules or not settings.listener_bot_token:
        return stats

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0)
    now = utcnow()
    clean_norm = (deal.normalized_title or "").strip(" .,:;!?-–—|")

    cached_bytes = image_bytes
    if cached_bytes is None and deal.image_path:
        p = Path(deal.image_path)
        if p.is_file():
            cached_bytes = p.read_bytes()

    try:
        for rule in rules:
            # Noise filter: skip YouTube videos / non-product chat announcements before Drafts
            if not is_forwardable_real_deal(deal):
                continue

            # Channel-level dedup (even catches concurrent bursts & photo-upgrade re-posts!)
            if rule.skip_duplicates:
                if _already_sent_to_rule(db, rule.id, deal.dedup_key, clean_norm, settings.dedup_window_hours):
                    stats["skipped_dup"] += 1
                    continue
                if not _claim_channel_key(rule.id, deal.dedup_key, settings.dedup_window_hours):
                    stats["skipped_dup"] += 1
                    continue
                if clean_norm and len(clean_norm) >= 8 and not _claim_channel_key(
                    rule.id, f"title:{clean_norm}", settings.dedup_window_hours
                ):
                    _release_channel_key(rule.id, deal.dedup_key)
                    stats["skipped_dup"] += 1
                    continue

            # Resolve affiliate text: per-rule custom converter OR global deal conversion
            eff_aff_text: str | None = deal.affiliate_text
            eff_aff_url: str | None = deal.affiliate_url
            eff_provider: str | None = deal.affiliate_provider
            eff_converted = bool(eff_provider and eff_provider != "none")
            custom_used = False

            if rule.apply_affiliate and rule_has_custom_affiliate(rule):
                custom_used = True
                rule_conv = build_rule_affiliate_converter(settings, rule)
                conv = await rule_conv.convert_deal(
                    raw_text=deal.raw_text,
                    raw_url=deal.raw_url,
                    platform=deal.merchant_platform,
                    canonical_url=deal.canonical_url,
                    external_product_id=deal.external_product_id,
                )
                eff_aff_text = conv.converted_text
                eff_aff_url = conv.url
                eff_provider = conv.provider
                eff_converted = conv.converted

            # Strict conversion gate -> hold as DRAFT if any link failed to convert or stayed unchanged!
            if rule.apply_affiliate and rule.require_converted_link:
                text_to_check = eff_aff_text if eff_aff_text is not None else (eff_aff_url or "")
                if not text_to_check and deal.raw_url and eff_aff_url and eff_aff_url != deal.raw_url:
                    text_to_check = (deal.raw_text or "").replace(deal.raw_url, eff_aff_url)
                ok_conv, hold_reason = verify_links_converted(
                    deal.raw_text or "",
                    text_to_check,
                    provider=eff_provider,
                    converted=eff_converted,
                    platform=deal.merchant_platform,
                )
                if not ok_conv:
                    # Release dedup claim so a later properly-converted copy CAN still publish!
                    if rule.skip_duplicates:
                        _release_channel_key(rule.id, deal.dedup_key)
                        if clean_norm and len(clean_norm) >= 8:
                            _release_channel_key(rule.id, f"title:{clean_norm}")
                    draft_body = format_forwarded_text(
                        rule,
                        deal,
                        converted_text_override=eff_aff_text if custom_used else None,
                        converted_url_override=eff_aff_url if custom_used else None,
                        max_length=4096,
                    )
                    # Store plain unescaped editable body for the Drafts UI
                    plain_draft = apply_promo_filters(
                        (eff_aff_text if (rule.apply_affiliate and eff_aff_text) else (deal.raw_text or deal.product_name)).strip(),
                        rule.blacklist_phrases,
                        rule.replace_rules,
                    )
                    err_low = str(deal.affiliate_error or "").lower()
                    is_transient = any(tok in err_low for tok in ("timeout", "429", "http_error", "500", "502", "503"))
                    db.add(
                        ForwardLog(
                            rule_id=rule.id,
                            deal_id=deal.id,
                            dedup_key=deal.dedup_key,
                            normalized_title=clean_norm[:255],
                            status="draft",
                            reason=hold_reason,
                            retry_count=0,
                            next_retry_at=(now + timedelta(minutes=2)) if is_transient else None,
                            raw_text=deal.raw_text or "",
                            rendered_text=plain_draft or draft_body,
                            raw_url=deal.raw_url,
                            affiliate_url=eff_aff_url,
                            affiliate_provider=eff_provider,
                            image_file_id=deal.listener_photo_file_id,
                            created_at=now,
                        )
                    )
                    stats["drafted"] += 1
                    continue

            caption_html = format_forwarded_text(
                rule,
                deal,
                converted_text_override=eff_aff_text if custom_used else None,
                converted_url_override=eff_aff_url if custom_used else None,
                max_length=1024,
            )
            text_html = format_forwarded_text(
                rule,
                deal,
                converted_text_override=eff_aff_text if custom_used else None,
                converted_url_override=eff_aff_url if custom_used else None,
                max_length=4096,
            )

            ok, learned_fid, err = await _send_to_channel(
                client,
                settings,
                destination_chat_id=rule.destination_chat_id,
                text_html=text_html,
                caption_html=caption_html,
                include_image=rule.include_image,
                image_file_id=deal.listener_photo_file_id,
                cached_bytes=cached_bytes,
                deal_id=deal.id,
            )
            if learned_fid and not deal.listener_photo_file_id:
                deal.listener_photo_file_id = learned_fid

            if ok:
                rule.forwarded_count += 1
                rule.last_forwarded_at = now
                db.add(
                    ForwardLog(
                        rule_id=rule.id,
                        deal_id=deal.id,
                        dedup_key=deal.dedup_key,
                        normalized_title=clean_norm[:255],
                        status="sent",
                        reason=None,
                        raw_text=deal.raw_text or "",
                        rendered_text=text_html,
                        raw_url=deal.raw_url,
                        affiliate_url=eff_aff_url,
                        affiliate_provider=eff_provider,
                        image_file_id=learned_fid,
                        created_at=now,
                        published_at=now,
                    )
                )
                stats["forwarded"] += 1
            else:
                if rule.skip_duplicates:
                    _release_channel_key(rule.id, deal.dedup_key)
                    if clean_norm and len(clean_norm) >= 8:
                        _release_channel_key(rule.id, f"title:{clean_norm}")
                logger.warning("ForwardRule #%s failed -> %s: %s", rule.id, rule.destination_chat_id, err)
                db.add(
                    ForwardLog(
                        rule_id=rule.id,
                        deal_id=deal.id,
                        dedup_key=deal.dedup_key,
                        normalized_title=clean_norm[:255],
                        status="failed",
                        reason=err,
                        raw_text=deal.raw_text or "",
                        rendered_text=text_html,
                        raw_url=deal.raw_url,
                        affiliate_url=eff_aff_url,
                        affiliate_provider=eff_provider,
                        image_file_id=learned_fid,
                        created_at=now,
                    )
                )
                stats["failed"] += 1
    finally:
        if owns_client:
            await client.aclose()

    db.commit()
    return stats


async def publish_forward_draft(
    db: Session,
    settings: Settings,
    draft: ForwardLog,
    *,
    override_text: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[bool, str | None]:
    """Manually publish a held ForwardLog draft (with optional edited text) to its destination channel."""
    rule = db.get(ForwardRule, draft.rule_id)
    if rule is None:
        return False, "forward_rule_deleted"
    if not settings.listener_bot_token:
        return False, "listener_bot_token_missing"

    body = (override_text if override_text is not None else draft.rendered_text).strip()
    if not body:
        return False, "empty_message"

    parts: list[str] = []
    if rule.header_text and rule.header_text.strip():
        parts.append(html.escape(rule.header_text.strip()))
    parts.append(html.escape(body))
    if rule.footer_text and rule.footer_text.strip():
        parts.append(html.escape(rule.footer_text.strip()))
    full_html = "\n\n".join(parts)
    cap_html = full_html if len(full_html) <= 1024 else full_html[:1023] + "…"
    txt_html = full_html if len(full_html) <= 4096 else full_html[:4095] + "…"

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0)
    try:
        ok, learned_fid, err = await _send_to_channel(
            client,
            settings,
            destination_chat_id=rule.destination_chat_id,
            text_html=txt_html,
            caption_html=cap_html,
            include_image=rule.include_image,
            image_file_id=draft.image_file_id,
            cached_bytes=None,
            deal_id=draft.deal_id,
        )
    finally:
        if owns_client:
            await client.aclose()

    if ok:
        now = utcnow()
        draft.status = "sent"
        draft.rendered_text = body
        draft.reason = None
        draft.published_at = now
        draft.image_file_id = learned_fid
        rule.forwarded_count += 1
        rule.last_forwarded_at = now
        # Update affiliate_url snapshot if user edited in a new link
        new_urls = extract_urls(body)
        if new_urls:
            draft.affiliate_url = new_urls[0]
        db.commit()
        return True, None
    return False, err


async def sweep_pending_forward_logs(
    db: Session,
    settings: Settings,
    affiliate_converter: AffiliateConverter,
    *,
    limit: int = 10,
) -> dict[str, int]:
    """
    1. Auto-retry transient drafts ONCE after next_retry_at (e.g. brief EarnKaro/Affiliaters timeout or 429).
    2. Deliver durable 'pending' forward rows that survived a deploy/restart.
    """
    stats = {"pending_sent": 0, "drafts_retried": 0, "drafts_published": 0, "failed": 0}
    if not settings.listener_bot_token:
        return stats

    now = utcnow()
    # 1. Auto-retry transient drafts once
    drafts = list(
        db.execute(
            select(ForwardLog)
            .where(
                ForwardLog.status == "draft",
                ForwardLog.retry_count == 0,
                ForwardLog.next_retry_at.is_not(None),
                ForwardLog.next_retry_at <= now,
            )
            .limit(limit)
        )
        .scalars()
        .all()
    )
    for draft in drafts:
        draft.retry_count = 1
        draft.next_retry_at = None
        rule = db.get(ForwardRule, draft.rule_id)
        deal = db.get(Deal, draft.deal_id) if draft.deal_id else None
        if rule is None or deal is None or not rule.is_active:
            continue
        stats["drafts_retried"] += 1
        conv_engine = build_rule_affiliate_converter(settings, rule) if rule_has_custom_affiliate(rule) else affiliate_converter
        conv = await conv_engine.convert_deal(
            raw_text=deal.raw_text or "",
            raw_url=deal.raw_url,
            platform=deal.merchant_platform,
            canonical_url=deal.canonical_url,
            external_product_id=deal.external_product_id,
        )
        ok_conv, reason = verify_links_converted(
            deal.raw_text or "",
            conv.converted_text or "",
            provider=conv.provider,
            converted=conv.converted,
            platform=deal.merchant_platform,
        )
        if ok_conv and conv.converted_text:
            clean_txt = apply_promo_filters(conv.converted_text.strip(), rule.blacklist_phrases, rule.replace_rules)
            pub_ok, _err = await publish_forward_draft(db, settings, draft, override_text=clean_txt)
            if pub_ok:
                draft.affiliate_url = conv.url
                draft.affiliate_provider = conv.provider
                stats["drafts_published"] += 1
            else:
                stats["failed"] += 1
        else:
            draft.reason = reason or draft.reason
    db.commit()

    # 2. Drain durable 'pending' forward rows (older than 25s so live tasks finish first)
    pending_rows = list(
        db.execute(
            select(ForwardLog)
            .where(
                ForwardLog.status == "pending",
                ForwardLog.created_at <= (now - timedelta(seconds=25)),
            )
            .order_by(ForwardLog.id.asc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    for row in pending_rows:
        rule = db.get(ForwardRule, row.rule_id)
        deal = db.get(Deal, row.deal_id) if row.deal_id else None
        if rule is None or deal is None or not rule.is_active:
            row.status = "skipped"
            row.reason = "rule_or_deal_inactive"
            continue
        db.delete(row)
        db.commit()
        res = await execute_forward_rules(db, settings, deal, [rule])
        stats["pending_sent"] += res.get("forwarded", 0)
        stats["failed"] += res.get("failed", 0)
    db.commit()
    return stats


async def resend_deal_to_active_rules(
    db: Session,
    settings: Settings,
    deal: Deal,
    affiliate_converter: AffiliateConverter,
) -> dict[str, int]:
    """Manually re-convert (if missing) and forward a specific deal to all active matching rules."""
    if not deal.affiliate_url or deal.affiliate_provider in (None, "none", "amazon_direct"):
        conv = await affiliate_converter.convert_deal(
            raw_text=deal.raw_text or "",
            raw_url=deal.raw_url,
            platform=deal.merchant_platform,
            canonical_url=deal.canonical_url,
            external_product_id=deal.external_product_id,
        )
        if conv.converted:
            deal.affiliate_url = conv.url
            deal.affiliate_text = conv.converted_text
            deal.affiliate_provider = conv.provider
            deal.affiliate_error = conv.error
            deal.affiliate_converted_at = utcnow()
            db.commit()
    rules = get_matching_forward_rules(db, source_id=deal.source_id, is_duplicate=False, is_expired=False)
    if not rules:
        return {"rules_matched": 0, "forwarded": 0, "drafted": 0, "skipped_dup": 0, "failed": 0}
    return await execute_forward_rules(db, settings, deal, rules)


def cleanup_old_records(db: Session, *, retention_days: int = 60) -> dict[str, int]:
    """Prune old forward logs and expired/duplicate deals to keep Neon free tier compact."""
    cutoff = utcnow() - timedelta(days=max(7, retention_days))
    fl_res = db.execute(delete(ForwardLog).where(ForwardLog.created_at < cutoff))
    deals_res = db.execute(
        delete(Deal).where(
            Deal.created_at < cutoff,
            or_(Deal.is_duplicate.is_(True), Deal.is_expired.is_(True)),
        )
    )
    db.commit()
    return {
        "forward_logs_deleted": int(fl_res.rowcount or 0),
        "deals_deleted": int(deals_res.rowcount or 0),
    }
