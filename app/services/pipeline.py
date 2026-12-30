from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.metrics import metrics
from app.db.base import utcnow
from app.db.models import Deal, Source
from app.db.session import get_session_factory
from app.services.affiliate import AffiliateConverter
from app.services.dedup import (
    MemoryDedupCache,
    check_raw_message_idempotency,
    evaluate_deal_dedup,
)
from app.services.forwarder import execute_forward_rules, get_matching_forward_rules
from app.services.matcher import MatchEvaluation, match_deal_against_wishlists
from app.services.normalizer import (
    build_dedup_key,
    detect_platform,
    extract_external_product_id,
    extract_urls,
    is_shortener_url,
)
from app.services.notifier import dispatch_pending_telegram_notifications, enqueue_notifications
from app.services.parser import parse_deal_message
from app.services.url_resolver import resolve_shortlink_cached


@dataclass
class DealIngestionInput:
    raw_text: str
    raw_html: str | None = None
    source_id: int | None = None
    source_type: str | None = None
    source_identifier: str | None = None
    source_name: str | None = None
    source_chat_id: str | None = None
    source_message_id: str | None = None
    posted_at: datetime | None = None
    # Optional structured overrides when caller already parsed fields
    product_name: str | None = None
    price: Decimal | None = None
    original_price: Decimal | None = None
    discount_percent: Decimal | None = None
    brand: str | None = None
    category: str | None = None
    platform: str | None = None
    url: str | None = None
    image_bytes: bytes | None = None
    media_type: str | None = None


@dataclass
class DealIngestionResult:
    deal: Deal
    status: str  # "matched", "no_match", "duplicate", "idempotent_retry", "expired"
    dedup_reason: str
    matched_count: int
    notifications_enqueued: int
    matched_users: list[int]
    affiliate_converted: bool
    affiliate_provider: str | None
    dispatched: dict[str, int] | None = None


def _resolve_source(db: Session, payload: DealIngestionInput) -> Source | None:
    if payload.source_id is not None:
        return db.get(Source, payload.source_id)
    if payload.source_type and payload.source_identifier:
        existing = db.execute(
            select(Source).where(
                Source.source_type == payload.source_type,
                Source.identifier == payload.source_identifier,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        # Prevent duplicate rows when a channel was originally added by https://t.me/... link
        # and the userbot starts reporting its canonical numeric -100... chat_id.
        if payload.source_name and payload.source_identifier.startswith("-100"):
            by_name = db.execute(
                select(Source).where(
                    Source.source_type == payload.source_type,
                    Source.name == payload.source_name,
                    Source.identifier.like("https://t.me/%"),
                )
            ).scalar_one_or_none()
            if by_name is not None:
                by_name.identifier = payload.source_identifier
                db.flush()
                return by_name
        source = Source(
            name=payload.source_name or payload.source_identifier,
            source_type=payload.source_type,
            identifier=payload.source_identifier,
            default_platform=payload.platform,
            is_active=True,
        )
        db.add(source)
        db.flush()
        return source
    return None


async def process_incoming_deal(
    db: Session,
    payload: DealIngestionInput,
    settings: Settings,
    affiliate_converter: AffiliateConverter,
    memory_cache: MemoryDedupCache | None = None,
    *,
    dispatch_now: bool | None = None,
) -> DealIngestionResult:
    """
    Full low-compute deal pipeline:
      1. Layer 1 raw idempotency (source_chat_id + source_message_id)
      2. Parse & normalize
      3. Layer 2 & 3 dedup (raw_hash + price-aware semantic dedup_key)
      4. Save deal row
      5. SQL candidate retrieval + hybrid matching (skipped if duplicate/expired)
      6. Convert affiliate URL via Affiliaters/EarnKaro ONLY if >=1 match (cached once per deal!)
      7. Bulk enqueue notifications in DB outbox
      8. Optionally dispatch Telegram alerts immediately
    """
    # Layer 1: exact Telegram retry idempotency
    existing = check_raw_message_idempotency(db, payload.source_chat_id, payload.source_message_id)
    if existing is not None:
        return DealIngestionResult(
            deal=existing,
            status="idempotent_retry",
            dedup_reason="source_message_already_processed",
            matched_count=0,
            notifications_enqueued=0,
            matched_users=[],
            affiliate_converted=bool(existing.affiliate_url and existing.affiliate_provider not in (None, "none")),
            affiliate_provider=existing.affiliate_provider,
        )

    source = _resolve_source(db, payload)
    # Never ingest/alert from paused sources
    if source is not None and not source.is_active:
        existing_placeholder = Deal(
            source_id=source.id,
            raw_text="",
            raw_hash="",
            product_name="[ignored: source paused]",
            normalized_title="",
            dedup_key="ignored",
            is_duplicate=True,
        )
        return DealIngestionResult(
            deal=existing_placeholder,
            status="ignored_paused_source",
            dedup_reason="source_is_paused",
            matched_count=0,
            notifications_enqueued=0,
            matched_users=[],
            affiliate_converted=False,
            affiliate_provider=None,
        )

    parsed = parse_deal_message(
        payload.raw_text,
        override_product_name=payload.product_name,
        override_price=payload.price,
        override_original_price=payload.original_price,
        override_discount_percent=payload.discount_percent,
        override_brand=payload.brand,
        override_category=payload.category,
        override_platform=payload.platform,
        override_url=payload.url,
        default_platform=source.default_platform if source else None,
    )

    # Resolve shortened links (amzn.to, fkrt.site, myntr.it, link.amazon, etc.) with SSRF guard + DB cache
    # so different shortlinks pointing to the same ASIN/PID deduplicate accurately.
    resolved_primary_raw_url: str | None = None
    if parsed.raw_url and not parsed.external_product_id:
        resolved = await resolve_shortlink_cached(db, parsed.raw_url, settings)
        if resolved is not None:
            resolved_primary_raw_url = resolved.resolved_url
            parsed.canonical_url = resolved.canonical_url or parsed.canonical_url
            parsed.merchant_platform = resolved.merchant_platform or parsed.merchant_platform
            parsed.external_product_id = resolved.external_product_id or parsed.external_product_id
            parsed.dedup_key = build_dedup_key(
                platform=parsed.merchant_platform,
                external_product_id=parsed.external_product_id,
                canonical_url=parsed.canonical_url,
                brand=parsed.brand,
                normalized_title=parsed.normalized_title,
            )

    # Layer 2 & 3 dedup BEFORE matching (saves CPU & affiliate quota)
    dedup = evaluate_deal_dedup(db, parsed, settings, memory_cache=memory_cache)

    # Smart Photo-Upgrade Exception (disabled by default via ENABLE_PHOTO_UPGRADE_RESEND=false
    # so the Wishlist Bot never sends the same deal twice — once without image and once with image).
    photo_upgrade_of: Deal | None = None
    clean_norm_cur = (parsed.normalized_title or "").strip(" .,:;!?-–—|")
    if (
        settings.enable_photo_upgrade_resend
        and dedup.is_duplicate
        and payload.image_bytes
        and dedup.duplicate_of_id is not None
    ):
        orig_deal = db.get(Deal, dedup.duplicate_of_id)
        if (
            orig_deal is not None
            and orig_deal.media_type != "photo"
            and not orig_deal.wishlist_photo_file_id
            and not orig_deal.image_path
        ):
            from datetime import timedelta as _td
            from sqlalchemy import or_ as _or

            photo_cutoff = utcnow() - _td(hours=settings.dedup_window_hours)
            conds = [Deal.dedup_key == parsed.dedup_key] if parsed.dedup_key else []
            if clean_norm_cur and len(clean_norm_cur) >= 8:
                conds.append(Deal.normalized_title.in_([parsed.normalized_title, clean_norm_cur]))
            any_photo_exists = None
            if conds:
                any_photo_exists = db.execute(
                    select(Deal.id)
                    .where(
                        Deal.created_at >= photo_cutoff,
                        _or(*conds),
                        _or(
                            Deal.media_type == "photo",
                            Deal.wishlist_photo_file_id.is_not(None),
                            Deal.image_path.is_not(None),
                        ),
                    )
                    .limit(1)
                ).scalar_one_or_none()

            price_ok = (
                parsed.price is None
                or orig_deal.price is None
                or parsed.price <= orig_deal.price
            )
            title_claim_key = f"title:{clean_norm_cur}" if (clean_norm_cur and len(clean_norm_cur) >= 8) else None
            claimed_photo = (
                memory_cache.try_claim_photo(parsed.dedup_key, settings.dedup_window_hours)
                and (
                    memory_cache.try_claim_photo(title_claim_key, settings.dedup_window_hours)
                    if title_claim_key
                    else True
                )
                if memory_cache is not None
                else True
            )
            if any_photo_exists is None and price_ok and claimed_photo:
                photo_upgrade_of = orig_deal
                # Mark immediately BEFORE commit/dispatch so concurrent requests cannot race a 2nd photo!
                orig_deal.media_type = "photo"

    deal = Deal(
        source_id=source.id if source else None,
        source_chat_id=payload.source_chat_id,
        source_message_id=payload.source_message_id,
        raw_text=parsed.raw_text,
        raw_html=payload.raw_html,
        raw_hash=parsed.raw_hash,
        product_name=parsed.product_name,
        normalized_title=parsed.normalized_title,
        brand=parsed.brand,
        model_key=parsed.model_key,
        category=parsed.category,
        attributes=parsed.attributes,
        price=parsed.price,
        original_price=parsed.original_price,
        discount_percent=parsed.discount_percent,
        currency=parsed.currency,
        merchant_platform=parsed.merchant_platform,
        raw_url=parsed.raw_url,
        canonical_url=parsed.canonical_url,
        external_product_id=parsed.external_product_id,
        dedup_key=parsed.dedup_key,
        is_duplicate=False if photo_upgrade_of is not None else dedup.is_duplicate,
        duplicate_of_id=dedup.duplicate_of_id,
        is_price_drop=dedup.is_price_drop,
        is_expired=parsed.is_expired,
        media_type="photo" if (payload.image_bytes and not dedup.is_duplicate) or photo_upgrade_of is not None else None,
        parse_status=parsed.parse_status,
        parse_confidence=parsed.parse_confidence,
        posted_at=payload.posted_at or utcnow(),
    )
    if photo_upgrade_of is not None and photo_upgrade_of.affiliate_converted_at:
        # Reuse original converted affiliate URL/text -> 0 extra affiliate API calls!
        deal.affiliate_url = photo_upgrade_of.affiliate_url
        deal.affiliate_text = photo_upgrade_of.affiliate_text
        deal.affiliate_provider = photo_upgrade_of.affiliate_provider
        deal.affiliate_error = photo_upgrade_of.affiliate_error
        deal.affiliate_converted_at = photo_upgrade_of.affiliate_converted_at

    db.add(deal)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        retry_existing = check_raw_message_idempotency(db, payload.source_chat_id, payload.source_message_id)
        if retry_existing is not None:
            return DealIngestionResult(
                deal=retry_existing,
                status="idempotent_retry",
                dedup_reason="source_message_race_duplicate",
                matched_count=0,
                notifications_enqueued=0,
                matched_users=[],
                affiliate_converted=bool(
                    retry_existing.affiliate_url and retry_existing.affiliate_provider not in (None, "none")
                ),
                affiliate_provider=retry_existing.affiliate_provider,
            )
        raise

    if source is not None and payload.source_message_id:
        source.last_message_id = payload.source_message_id

    if memory_cache is not None:
        memory_cache.remember_raw_hash(parsed.raw_hash)
        if payload.image_bytes and not dedup.is_duplicate:
            memory_cache.try_claim_photo(parsed.dedup_key, settings.dedup_window_hours)
            if clean_norm_cur and len(clean_norm_cur) >= 8:
                memory_cache.try_claim_photo(f"title:{clean_norm_cur}", settings.dedup_window_hours)

    # Stop early on duplicate or expired deals (ZERO matcher / EarnKaro / Affiliaters calls!)
    if parsed.is_expired:
        db.commit()
        db.refresh(deal)
        return DealIngestionResult(
            deal=deal,
            status="expired",
            dedup_reason=dedup.reason,
            matched_count=0,
            notifications_enqueued=0,
            matched_users=[],
            affiliate_converted=False,
            affiliate_provider=None,
        )

    if dedup.is_duplicate and photo_upgrade_of is None:
        metrics.record_ingest(is_duplicate=True)
        db.commit()
        db.refresh(deal)
        # Allow forward rules with skip_duplicates=False if explicitly configured
        dup_rules = get_matching_forward_rules(
            db, source_id=deal.source_id, is_duplicate=True, is_expired=False
        )
        if dup_rules:
            await execute_forward_rules(db, settings, deal, dup_rules)
        return DealIngestionResult(
            deal=deal,
            status="duplicate",
            dedup_reason=dedup.reason,
            matched_count=0,
            notifications_enqueued=0,
            matched_users=[],
            affiliate_converted=False,
            affiliate_provider=None,
        )

    metrics.record_ingest(is_duplicate=False)

    # Hybrid matching (SQL pre-filter -> hard gates -> RapidFuzz weighted score)
    t_match = time.perf_counter()
    matches: list[MatchEvaluation] = match_deal_against_wishlists(db, deal)
    metrics.record_match_ms((time.perf_counter() - t_match) * 1000.0)

    forward_rules = (
        []
        if photo_upgrade_of is not None
        else get_matching_forward_rules(
            db, source_id=deal.source_id, is_duplicate=False, is_expired=False
        )
    )

    needs_affiliate = bool(matches) or any(r.apply_affiliate for r in forward_rules)
    needs_image = bool(matches) or any(r.include_image for r in forward_rules)

    enqueued = 0
    affiliate_converted = False

    if needs_affiliate and not deal.affiliate_converted_at:
        # Resolve Amazon shortlinks when AMAZON_ASSOCIATE_TAG is set (preserves query params for /ax/claim, /b, /s!)
        resolved_asins: dict[str, str] = {}
        resolved_urls: dict[str, str] = {}
        if deal.raw_url and resolved_primary_raw_url:
            resolved_urls[deal.raw_url] = resolved_primary_raw_url
        if settings.enable_global_amazon_direct and settings.amazon_associate_tag and deal.raw_text:
            unique_urls = list(dict.fromkeys(extract_urls(deal.raw_text)))
            if len(unique_urls) >= 2 and all(detect_platform(u) == "amazon" for u in unique_urls):
                for u in unique_urls:
                    if u == deal.raw_url and deal.external_product_id:
                        resolved_asins[u] = deal.external_product_id
                        continue
                    direct_asin = extract_external_product_id(u, "amazon")
                    if direct_asin:
                        resolved_asins[u] = direct_asin
                        continue
                    if is_shortener_url(u):
                        res_u = await resolve_shortlink_cached(db, u, settings)
                        if res_u:
                            resolved_urls[u] = res_u.resolved_url
                            if res_u.merchant_platform == "amazon" and res_u.external_product_id:
                                resolved_asins[u] = res_u.external_product_id

        # GOLDEN RULE: convert ONCE per deal (ALL links in 1 single step!)
        t_aff = time.perf_counter()
        conv = await affiliate_converter.convert_deal(
            raw_text=deal.raw_text,
            raw_url=deal.raw_url,
            platform=deal.merchant_platform,
            canonical_url=deal.canonical_url,
            external_product_id=deal.external_product_id,
            resolved_asins=resolved_asins or None,
            resolved_urls=resolved_urls or None,
        )
        metrics.record_affiliate_ms((time.perf_counter() - t_aff) * 1000.0)
        deal.affiliate_url = conv.url
        deal.affiliate_text = conv.converted_text
        deal.affiliate_provider = conv.provider
        deal.affiliate_error = conv.error
        deal.affiliate_converted_at = utcnow()
        affiliate_converted = conv.converted

    # Pass image_bytes directly in memory to Telegram (uploaded ONCE per bot, cached as file_id!).
    # Write a fallback local file ONLY if auto-dispatch is off (so an external consumer can still read it).
    should_dispatch = settings.auto_dispatch_notifications if dispatch_now is None else dispatch_now
    if needs_image and payload.image_bytes and not should_dispatch and not forward_rules:
        media_dir = Path(settings.media_dir)
        media_dir.mkdir(parents=True, exist_ok=True)
        img_file = media_dir / f"deal_{deal.id}.jpg"
        img_file.write_bytes(payload.image_bytes)
        deal.image_path = str(img_file)
        deal.media_type = payload.media_type or "photo"

    if matches:
        enqueued = enqueue_notifications(db, deal, matches, channel_type="telegram")

    db.commit()
    db.refresh(deal)

    dispatched: dict[str, int] | None = None
    inline_bytes = payload.image_bytes if needs_image else None

    def _mirror_photo_file_id_to_original(sync_db: Session, current_deal_id: int, orig_id: int | None) -> None:
        if orig_id is None:
            return
        cur = sync_db.get(Deal, current_deal_id)
        orig = sync_db.get(Deal, orig_id)
        if cur and orig and cur.wishlist_photo_file_id and not orig.wishlist_photo_file_id:
            orig.wishlist_photo_file_id = cur.wishlist_photo_file_id
            sync_db.commit()

    orig_upgrade_id = photo_upgrade_of.id if photo_upgrade_of is not None else None

    # Non-blocking fast ingest mode (returns HTTP 200 immediately while BOTH Telegram bots send in parallel!)
    if settings.fast_ingest_mode and dispatch_now is None and (forward_rules or (enqueued > 0 and should_dispatch)):
        deal_id_bg = deal.id
        rule_ids_bg = [r.id for r in forward_rules]
        pending_log_ids: list[int] = []

        # Persist durable 'pending' forward rows BEFORE returning 200 OK so a Render deploy restart never loses a deal!
        if rule_ids_bg and settings.listener_bot_token:
            from app.db.models import ForwardLog
            from app.services.forwarder import is_forwardable_real_deal

            if is_forwardable_real_deal(deal):
                now_ts = utcnow()
                for rid in rule_ids_bg:
                    plog = ForwardLog(
                        rule_id=rid,
                        deal_id=deal.id,
                        dedup_key=deal.dedup_key,
                        normalized_title=(deal.normalized_title or "").strip(" .,:;!?-–—|")[:255],
                        status="pending",
                        raw_text=deal.raw_text or "",
                        rendered_text="",
                        raw_url=deal.raw_url,
                        affiliate_url=deal.affiliate_url,
                        affiliate_provider=deal.affiliate_provider,
                        created_at=now_ts,
                    )
                    db.add(plog)
                db.commit()
                pending_log_ids = [
                    r[0]
                    for r in db.execute(
                        select(ForwardLog.id).where(
                            ForwardLog.deal_id == deal.id,
                            ForwardLog.status == "pending",
                        )
                    ).all()
                ]

        async def _send_forward_bg() -> None:
            session_factory = get_session_factory()
            with session_factory() as fwd_db:
                from sqlalchemy import delete as _delete
                from app.db.models import ForwardLog, ForwardRule

                bg_deal = fwd_db.get(Deal, deal_id_bg)
                if bg_deal is None:
                    return
                bg_rules = list(
                    fwd_db.execute(select(ForwardRule).where(ForwardRule.id.in_(rule_ids_bg))).scalars().all()
                )
                await execute_forward_rules(fwd_db, settings, bg_deal, bg_rules, image_bytes=inline_bytes)
                # Delete durable pending placeholders ONLY AFTER execute_forward_rules completes!
                if pending_log_ids:
                    fwd_db.execute(_delete(ForwardLog).where(ForwardLog.id.in_(pending_log_ids), ForwardLog.status == "pending"))
                    fwd_db.commit()

        async def _send_wishlist_bg() -> None:
            session_factory = get_session_factory()
            with session_factory() as wl_db:
                inline_imgs = {deal_id_bg: inline_bytes} if inline_bytes else None
                await dispatch_pending_telegram_notifications(wl_db, settings, inline_images=inline_imgs)
                _mirror_photo_file_id_to_original(wl_db, deal_id_bg, orig_upgrade_id)

        if rule_ids_bg and settings.listener_bot_token:
            asyncio.create_task(_send_forward_bg())
        if enqueued > 0 and should_dispatch and settings.wishlist_bot_token:
            asyncio.create_task(_send_wishlist_bg())
    else:
        if forward_rules and settings.listener_bot_token:
            await execute_forward_rules(db, settings, deal, forward_rules, image_bytes=inline_bytes)

        if enqueued > 0 and should_dispatch and settings.wishlist_bot_token:
            inline_imgs = {deal.id: inline_bytes} if inline_bytes else None
            dispatched = await dispatch_pending_telegram_notifications(
                db,
                settings,
                inline_images=inline_imgs,
            )
            _mirror_photo_file_id_to_original(db, deal.id, orig_upgrade_id)

    return DealIngestionResult(
        deal=deal,
        status="matched" if matches else "no_match",
        dedup_reason=dedup.reason,
        matched_count=len(matches),
        notifications_enqueued=enqueued,
        matched_users=[m.user_id for m in matches],
        affiliate_converted=affiliate_converted,
        affiliate_provider=deal.affiliate_provider,
        dispatched=dispatched,
    )


def mark_deal_expired_by_message(
    db: Session,
    source_chat_id: str,
    source_message_id: str,
) -> Deal | None:
    deal = check_raw_message_idempotency(db, source_chat_id, source_message_id)
    if deal is None:
        return None
    deal.is_expired = True
    deal.parse_status = "expired"
    db.commit()
    db.refresh(deal)
    return deal
