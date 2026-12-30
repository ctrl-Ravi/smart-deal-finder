from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.metrics import metrics
from app.core.security import require_scope
from app.db.models import AppSetting, Deal, ForwardLog, ForwardRule, Notification, Source, User, UserIdentity, Wishlist
from app.db.session import get_db
from app.schemas.api import (
    AckRequest,
    BulkSourceCreate,
    CapSettingsUpdate,
    ClaimRequest,
    DealExpireRequest,
    DealIngestRequest,
    DealIngestResponse,
    DealResponse,
    DryRunEvaluation,
    DryRunResponse,
    ForwardDraftPublishRequest,
    ForwardRuleCreate,
    ForwardRuleResponse,
    ForwardRuleUpdate,
    SourceCreate,
    SourceResponse,
    SourceUpdate,
    UserCreate,
    UserPreferencesUpdate,
    UserResponse,
    WishlistCreate,
    WishlistResponse,
    WishlistUpdate,
)
from app.services.forwarder import publish_forward_draft, resend_deal_to_active_rules
from app.services.matcher import evaluate_wishlist_match
from app.services.normalizer import extract_attributes, extract_brand, infer_category, normalize_text, unique_tokens
from app.services.notifier import (
    ack_notification,
    claim_notifications,
    count_pending_notifications,
    dispatch_pending_telegram_notifications,
    load_wishlist_filters,
)
from app.services.parser import parse_deal_message
from app.services.pipeline import DealIngestionInput, mark_deal_expired_by_message, process_incoming_deal
from app.services.referrals import (
    compute_effective_all_deals_cap,
    get_referral_stats_map,
    load_cap_settings,
    save_cap_settings,
)
from app.services.telegram import create_wishlist_record, get_or_create_telegram_user

router = APIRouter(prefix="/api/v1", tags=["v1"])


@router.post("/users", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def upsert_user(
    body: UserCreate,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("bot", "admin")),
) -> User:
    if body.channel_type.lower() == "telegram":
        return get_or_create_telegram_user(
            db,
            telegram_user_id=body.external_id,
            username=body.username,
            display_name=body.display_name,
        )
    user = User(display_name=body.display_name or body.external_id)
    db.add(user)
    db.flush()
    from app.db.models import UserIdentity

    db.add(
        UserIdentity(
            user_id=user.id,
            channel_type=body.channel_type.lower(),
            external_id=body.external_id,
            username=body.username,
        )
    )
    db.commit()
    db.refresh(user)
    return user


@router.get("/users/{user_id}", response_model=UserResponse)
def get_user(
    user_id: int,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("bot", "admin")),
) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.patch("/users/{user_id}/preferences", response_model=UserResponse)
def update_preferences(
    user_id: int,
    body: UserPreferencesUpdate,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("bot", "admin")),
) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    for field_name, val in body.model_dump(exclude_unset=True).items():
        setattr(user, field_name, val)
    db.commit()
    db.refresh(user)
    return user


def _derive_source_name(identifier: str, fallback: str | None = None) -> str:
    """Derive a clean readable channel name when none is provided."""
    if fallback and fallback.strip():
        return fallback.strip()[:150]
    from bots.userbot_forwarder import parse_channel_ref

    ref = parse_channel_ref(identifier)
    if ref is None:
        return identifier.strip()[:150]
    if ref.kind == "addlist":
        return f"Folder ({ref.value[:8]})"
    if ref.kind == "username":
        return f"@{ref.value}"
    if ref.kind == "invite":
        return f"Private ({ref.value[:8]})"
    return f"Channel {ref.value}"


def _canonical_source_identifier(identifier: str) -> str:
    from bots.userbot_forwarder import parse_channel_ref

    cleaned = identifier.strip()
    ref = parse_channel_ref(cleaned)
    if ref is None:
        return cleaned
    if ref.kind == "addlist":
        return f"https://t.me/addlist/{ref.value}"
    if ref.kind == "username":
        return f"https://t.me/{ref.value}"
    if ref.kind == "invite":
        return f"https://t.me/+{ref.value}"
    return ref.value


@router.post("/sources", response_model=SourceResponse, status_code=status.HTTP_201_CREATED)
def create_source(
    body: SourceCreate,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("ingest", "admin")),
) -> Source:
    ident = _canonical_source_identifier(body.identifier)
    existing = db.execute(
        select(Source).where(
            Source.source_type == body.source_type,
            Source.identifier == ident,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    source = Source(
        name=_derive_source_name(ident, body.name),
        source_type=body.source_type,
        identifier=ident,
        default_platform=body.default_platform.lower() if body.default_platform else None,
        is_active=True,
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    return source


@router.post("/sources/bulk")
def bulk_create_sources(
    body: BulkSourceCreate,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("ingest", "admin")),
) -> dict[str, object]:
    """Add multiple public/private Telegram channels in one paste (auto-names from username/invite)."""
    import re
    from bots.userbot_forwarder import parse_channel_ref

    raw_items = [x.strip() for x in re.split(r"[\s,;]+", body.identifiers) if x.strip()]
    added: list[dict[str, object]] = []
    skipped_existing: list[str] = []
    invalid: list[str] = []
    seen_batch: set[str] = set()

    for raw in raw_items:
        ref = parse_channel_ref(raw)
        if ref is None:
            invalid.append(raw)
            continue
        ident = _canonical_source_identifier(raw)
        if ident in seen_batch:
            skipped_existing.append(ident)
            continue
        seen_batch.add(ident)

        existing = db.execute(
            select(Source).where(
                Source.source_type == body.source_type,
                Source.identifier == ident,
            )
        ).scalar_one_or_none()
        if existing is not None:
            if not existing.is_active:
                existing.is_active = True
            skipped_existing.append(ident)
            continue

        src = Source(
            name=_derive_source_name(ident),
            source_type=body.source_type,
            identifier=ident,
            default_platform=body.default_platform.lower() if body.default_platform else None,
            is_active=True,
        )
        db.add(src)
        db.flush()
        added.append({"id": src.id, "name": src.name, "identifier": src.identifier})

    db.commit()
    return {
        "added_count": len(added),
        "added": added,
        "skipped_existing": skipped_existing,
        "invalid": invalid,
    }


@router.get("/sources", response_model=list[SourceResponse])
def list_sources(
    source_type: str | None = None,
    active_only: bool = False,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("ingest", "admin")),
) -> list[Source]:
    stmt = select(Source)
    if source_type:
        stmt = stmt.where(Source.source_type == source_type)
    if active_only:
        stmt = stmt.where(Source.is_active.is_(True))
    return list(db.execute(stmt.order_by(Source.id.asc())).scalars().all())


@router.patch("/sources/{source_id}", response_model=SourceResponse)
def update_source(
    source_id: int,
    body: SourceUpdate,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("ingest", "admin")),
) -> Source:
    source = db.get(Source, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found")
    for field_name, val in body.model_dump(exclude_unset=True).items():
        if field_name == "default_platform" and val:
            val = val.lower()
        setattr(source, field_name, val)
    db.commit()
    db.refresh(source)
    return source


@router.delete("/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_source(
    source_id: int,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("ingest", "admin")),
) -> None:
    source = db.get(Source, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found")
    source.is_active = False
    db.commit()


@router.post("/wishlists", response_model=WishlistResponse, status_code=status.HTTP_201_CREATED)
def create_wishlist(
    body: WishlistCreate,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("bot", "admin")),
) -> Wishlist:
    if db.get(User, body.user_id) is None:
        raise HTTPException(status_code=404, detail="User not found")
    if body.min_price is not None and body.max_price is not None and body.min_price > body.max_price:
        raise HTTPException(status_code=400, detail="min_price cannot exceed max_price")
    return create_wishlist_record(db, **body.model_dump())


@router.get("/wishlists", response_model=list[WishlistResponse])
def list_wishlists(
    user_id: int | None = None,
    active_only: bool = True,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("bot", "admin")),
) -> list[Wishlist]:
    stmt = select(Wishlist)
    if user_id is not None:
        stmt = stmt.where(Wishlist.user_id == user_id)
    if active_only:
        stmt = stmt.where(Wishlist.is_active.is_(True))
    return list(db.execute(stmt.order_by(Wishlist.id.asc())).scalars().all())


@router.patch("/wishlists/{wishlist_id}", response_model=WishlistResponse)
def update_wishlist(
    wishlist_id: int,
    body: WishlistUpdate,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("bot", "admin")),
) -> Wishlist:
    w = db.get(Wishlist, wishlist_id)
    if w is None:
        raise HTTPException(status_code=404, detail="Wishlist not found")
    updates = body.model_dump(exclude_unset=True)
    if "product_name" in updates:
        norm = normalize_text(updates["product_name"])
        w.normalized_name = norm[:255]
        w.required_tokens = unique_tokens(norm, remove_stopwords=True)
        if "brand" not in updates:
            w.brand = extract_brand(norm)
        w.category = infer_category(norm)
        if "attributes" not in updates:
            w.attributes = extract_attributes(updates["product_name"])
    if "exclude_tokens" in updates and updates["exclude_tokens"] is not None:
        updates["exclude_tokens"] = [normalize_text(t) for t in updates["exclude_tokens"] if t.strip()]
    if "preferred_platforms" in updates and updates["preferred_platforms"] is not None:
        updates["preferred_platforms"] = [p.lower().strip() for p in updates["preferred_platforms"] if p.strip()]
    for field_name, val in updates.items():
        setattr(w, field_name, val)
    db.commit()
    db.refresh(w)
    return w


@router.delete("/wishlists/{wishlist_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_wishlist(
    wishlist_id: int,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("bot", "admin")),
) -> None:
    w = db.get(Wishlist, wishlist_id)
    if w is None:
        raise HTTPException(status_code=404, detail="Wishlist not found")
    w.is_active = False
    db.commit()


@router.post("/ingest/deals", response_model=DealIngestResponse)
async def ingest_deal(
    body: DealIngestRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    _client=Depends(require_scope("ingest", "admin")),
) -> DealIngestResponse:
    image_bytes: bytes | None = None
    if body.image_base64:
        import base64

        try:
            image_bytes = base64.b64decode(body.image_base64)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid image_base64: {exc}") from exc
        if len(image_bytes) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="image_base64 exceeds 5 MB limit")

    result = await process_incoming_deal(
        db,
        DealIngestionInput(
            raw_text=body.raw_text,
            raw_html=body.raw_html,
            source_id=body.source_id,
            source_type=body.source_type,
            source_identifier=body.source_identifier,
            source_name=body.source_name,
            source_chat_id=body.source_chat_id,
            source_message_id=body.source_message_id,
            posted_at=body.posted_at,
            product_name=body.product_name,
            price=body.price,
            original_price=body.original_price,
            discount_percent=body.discount_percent,
            brand=body.brand,
            category=body.category,
            platform=body.platform,
            url=body.url,
            image_bytes=image_bytes,
            media_type=body.media_type or ("photo" if image_bytes else None),
        ),
        settings=settings,
        affiliate_converter=request.app.state.affiliate_converter,
        memory_cache=request.app.state.memory_dedup_cache,
        dispatch_now=body.dispatch_now,
    )
    return DealIngestResponse(
        status=result.status,
        dedup_reason=result.dedup_reason,
        matched_count=result.matched_count,
        notifications_enqueued=result.notifications_enqueued,
        matched_users=result.matched_users,
        affiliate_converted=result.affiliate_converted,
        affiliate_provider=result.affiliate_provider,
        dispatched=result.dispatched,
        deal=DealResponse.model_validate(result.deal),
    )


@router.post("/deals/expire")
def expire_deal(
    body: DealExpireRequest,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("ingest", "admin")),
) -> dict[str, object]:
    deal = mark_deal_expired_by_message(db, body.source_chat_id, body.source_message_id)
    if deal is None:
        return {"ok": True, "found": False, "deal_id": None}
    return {"ok": True, "found": True, "deal_id": deal.id, "is_expired": deal.is_expired}


@router.post("/deals/dry-run", response_model=DryRunResponse)
def dry_run_deal(
    body: DealIngestRequest,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("ingest", "bot", "admin")),
) -> DryRunResponse:
    """Debug endpoint: inspect parsing & per-wishlist match/reject reasons without saving or calling EarnKaro."""
    parsed = parse_deal_message(
        body.raw_text,
        override_product_name=body.product_name,
        override_price=body.price,
        override_original_price=body.original_price,
        override_discount_percent=body.discount_percent,
        override_brand=body.brand,
        override_category=body.category,
        override_platform=body.platform,
        override_url=body.url,
    )
    temp_deal = Deal(
        raw_text=parsed.raw_text,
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
        merchant_platform=parsed.merchant_platform,
        raw_url=parsed.raw_url,
        canonical_url=parsed.canonical_url,
        external_product_id=parsed.external_product_id,
        dedup_key=parsed.dedup_key,
        is_expired=parsed.is_expired,
    )
    wishlists = db.execute(select(Wishlist).where(Wishlist.is_active.is_(True))).scalars().all()
    evals = [
        DryRunEvaluation(
            wishlist_id=ev.wishlist_id,
            user_id=ev.user_id,
            matched=ev.matched,
            score=ev.score,
            match_reason=ev.match_reason,
            reject_reason=ev.reject_reason,
        )
        for ev in (evaluate_wishlist_match(w, temp_deal) for w in wishlists)
    ]
    return DryRunResponse(
        parsed={
            "product_name": parsed.product_name,
            "price": str(parsed.price) if parsed.price is not None else None,
            "original_price": str(parsed.original_price) if parsed.original_price is not None else None,
            "discount_percent": str(parsed.discount_percent) if parsed.discount_percent is not None else None,
            "brand": parsed.brand,
            "model_key": parsed.model_key,
            "category": parsed.category,
            "attributes": parsed.attributes,
            "merchant_platform": parsed.merchant_platform,
            "external_product_id": parsed.external_product_id,
            "canonical_url": parsed.canonical_url,
            "dedup_key": parsed.dedup_key,
            "is_expired": parsed.is_expired,
            "parse_status": parsed.parse_status,
        },
        evaluations=evals,
    )


@router.get("/deals", response_model=list[DealResponse])
def list_deals(
    include_duplicates: bool = False,
    limit: int = 50,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("ingest", "bot", "admin")),
) -> list[Deal]:
    stmt = select(Deal)
    if not include_duplicates:
        stmt = stmt.where(Deal.is_duplicate.is_(False))
    return list(db.execute(stmt.order_by(Deal.id.desc()).limit(min(limit, 200))).scalars().all())


@router.get("/notifications")
def list_notifications(
    status_filter: str | None = None,
    limit: int = 50,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("bot", "admin")),
) -> list[dict[str, object]]:
    stmt = select(Notification)
    if status_filter:
        stmt = stmt.where(Notification.status == status_filter)
    rows = db.execute(stmt.order_by(Notification.id.desc()).limit(min(limit, 200))).scalars().all()
    return [
        {
            "id": r.id,
            "user_id": r.user_id,
            "deal_id": r.deal_id,
            "wishlist_id": r.wishlist_id,
            "channel_type": r.channel_type,
            "match_score": str(r.match_score),
            "match_reason": r.match_reason,
            "status": r.status,
            "retry_count": r.retry_count,
            "error_message": r.error_message,
            "sent_at": r.sent_at.isoformat() if r.sent_at else None,
        }
        for r in rows
    ]


@router.post("/notifications/claim")
def claim_outbox(
    body: ClaimRequest,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("bot", "admin")),
) -> list[dict[str, object]]:
    items = claim_notifications(db, channel_type=body.channel_type, limit=body.limit)
    return [
        {
            "id": item.id,
            "user_id": item.user_id,
            "deal_id": item.deal_id,
            "wishlist_id": item.wishlist_id,
            "channel_type": item.channel_type,
            "recipient_external_id": item.recipient_external_id,
            "product_name": item.product_name,
            "price": str(item.price) if item.price is not None else None,
            "original_price": str(item.original_price) if item.original_price is not None else None,
            "discount_percent": str(item.discount_percent) if item.discount_percent is not None else None,
            "merchant_platform": item.merchant_platform,
            "url": item.url,
            "affiliate_provider": item.affiliate_provider,
            "is_price_drop": item.is_price_drop,
            "max_price": str(item.max_price) if item.max_price is not None else None,
            "match_score": str(item.match_score),
            "match_reason": item.match_reason,
        }
        for item in items
    ]


@router.post("/notifications/{notification_id}/ack")
def ack_outbox(
    notification_id: int,
    body: AckRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    _client=Depends(require_scope("bot", "admin")),
) -> dict[str, object]:
    notif = ack_notification(
        db,
        notification_id,
        status=body.status,
        error_message=body.error_message,
        retry_after_seconds=body.retry_after_seconds,
        user_blocked=body.user_blocked,
        max_retries=settings.outbox_max_retries,
    )
    if notif is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"id": notif.id, "status": notif.status, "retry_count": notif.retry_count}


@router.post("/notifications/dispatch")
async def dispatch_outbox(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    _client=Depends(require_scope("bot", "admin")),
) -> dict[str, object]:
    stats = await dispatch_pending_telegram_notifications(db, settings)
    return {"pending_remaining": count_pending_notifications(db), **stats}


@router.post("/notifications/{notification_id}/retry")
def retry_failed_notification(
    notification_id: int,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> dict[str, object]:
    notif = db.get(Notification, notification_id)
    if notif is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    notif.status = "pending"
    notif.retry_count = 0
    notif.next_retry_at = None
    notif.locked_at = None
    notif.error_message = None
    db.commit()
    return {"id": notif.id, "status": notif.status}


@router.get("/affiliates/status")
def affiliate_status(
    request: Request,
    _client=Depends(require_scope("admin", "ingest")),
) -> dict[str, object]:
    return request.app.state.affiliate_converter.provider_status()


def _serialize_forward_rule(rule: ForwardRule) -> dict[str, object]:
    return {
        "id": rule.id,
        "name": rule.name,
        "source_ids": list(rule.source_ids or []),
        "destination_chat_id": rule.destination_chat_id,
        "apply_affiliate": rule.apply_affiliate,
        "include_image": rule.include_image,
        "header_text": rule.header_text,
        "footer_text": rule.footer_text,
        "blacklist_phrases": list(rule.blacklist_phrases or []),
        "replace_rules": dict(rule.replace_rules or {}),
        "skip_duplicates": rule.skip_duplicates,
        "require_converted_link": rule.require_converted_link,
        "has_custom_affiliaters_key": bool(rule.custom_affiliaters_api_key and rule.custom_affiliaters_api_key.strip()),
        "has_custom_earnkaro_key": bool(rule.custom_earnkaro_api_key and rule.custom_earnkaro_api_key.strip()),
        "custom_amazon_tag": rule.custom_amazon_tag,
        "custom_priority": rule.custom_priority,
        "is_active": rule.is_active,
        "forwarded_count": rule.forwarded_count,
        "last_forwarded_at": rule.last_forwarded_at,
        "created_at": rule.created_at,
    }


@router.get("/forward-rules", response_model=list[ForwardRuleResponse])
def list_forward_rules(
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin", "ingest")),
) -> list[dict[str, object]]:
    rules = list(db.execute(select(ForwardRule).order_by(ForwardRule.id.desc())).scalars().all())
    return [_serialize_forward_rule(r) for r in rules]


@router.post("/forward-rules", response_model=ForwardRuleResponse, status_code=status.HTTP_201_CREATED)
def create_forward_rule(
    body: ForwardRuleCreate,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> dict[str, object]:
    rule = ForwardRule(
        name=body.name.strip(),
        source_ids=[int(x) for x in body.source_ids],
        destination_chat_id=body.destination_chat_id.strip(),
        apply_affiliate=body.apply_affiliate,
        include_image=body.include_image,
        header_text=body.header_text,
        footer_text=body.footer_text,
        blacklist_phrases=[p.strip() for p in body.blacklist_phrases if p.strip()],
        replace_rules={k: v for k, v in body.replace_rules.items() if k.strip()},
        skip_duplicates=body.skip_duplicates,
        require_converted_link=body.require_converted_link,
        custom_affiliaters_api_key=(body.custom_affiliaters_api_key.strip() or None) if body.custom_affiliaters_api_key else None,
        custom_earnkaro_api_key=(body.custom_earnkaro_api_key.strip() or None) if body.custom_earnkaro_api_key else None,
        custom_amazon_tag=(body.custom_amazon_tag.strip() or None) if body.custom_amazon_tag else None,
        custom_priority=(body.custom_priority.strip() or None) if body.custom_priority else None,
        is_active=True,
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return _serialize_forward_rule(rule)


@router.patch("/forward-rules/{rule_id}", response_model=ForwardRuleResponse)
def update_forward_rule(
    rule_id: int,
    body: ForwardRuleUpdate,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> dict[str, object]:
    rule = db.get(ForwardRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="Forward rule not found")
    for field_name, val in body.model_dump(exclude_unset=True).items():
        if field_name in ("custom_affiliaters_api_key", "custom_earnkaro_api_key", "custom_amazon_tag", "custom_priority"):
            val = val.strip() if isinstance(val, str) else None
            val = val or None
        setattr(rule, field_name, val)
    db.commit()
    db.refresh(rule)
    return _serialize_forward_rule(rule)


@router.get("/forward-drafts")
def list_forward_drafts(
    status_filter: str = "draft",
    limit: int = 50,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> list[dict[str, object]]:
    stmt = (
        select(ForwardLog)
        .where(ForwardLog.status == status_filter)
        .order_by(ForwardLog.created_at.desc())
        .limit(min(max(1, limit), 200))
    )
    logs = list(db.execute(stmt).scalars().all())
    rules_map = {r.id: r for r in db.execute(select(ForwardRule)).scalars().all()}
    return [
        {
            "id": log.id,
            "rule_id": log.rule_id,
            "rule_name": rules_map[log.rule_id].name if log.rule_id in rules_map else f"Rule #{log.rule_id}",
            "destination_chat_id": rules_map[log.rule_id].destination_chat_id if log.rule_id in rules_map else "",
            "deal_id": log.deal_id,
            "status": log.status,
            "reason": log.reason,
            "rendered_text": log.rendered_text,
            "raw_url": log.raw_url,
            "affiliate_url": log.affiliate_url,
            "affiliate_provider": log.affiliate_provider,
            "has_image": bool(log.image_file_id),
            "created_at": log.created_at.isoformat() if log.created_at else None,
        }
        for log in logs
    ]


@router.post("/forward-drafts/{draft_id}/publish")
async def publish_draft_endpoint(
    draft_id: int,
    body: ForwardDraftPublishRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    _client=Depends(require_scope("admin")),
) -> dict[str, object]:
    draft = db.get(ForwardLog, draft_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="Draft not found")
    ok, err = await publish_forward_draft(db, settings, draft, override_text=body.rendered_text)
    if not ok:
        raise HTTPException(status_code=400, detail=f"Failed to publish draft: {err}")
    return {"ok": True, "id": draft.id, "status": draft.status}


@router.delete("/forward-drafts/{draft_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_forward_draft(
    draft_id: int,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> None:
    draft = db.get(ForwardLog, draft_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="Draft not found")
    db.delete(draft)
    db.commit()


@router.post("/deals/{deal_id}/resend-channel")
async def resend_deal_channel_endpoint(
    deal_id: int,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    _client=Depends(require_scope("admin")),
) -> dict[str, object]:
    deal = db.get(Deal, deal_id)
    if deal is None:
        raise HTTPException(status_code=404, detail="Deal not found")
    stats = await resend_deal_to_active_rules(db, settings, deal, request.app.state.affiliate_converter)
    return {"ok": True, "deal_id": deal.id, **stats}


@router.get("/admin/export")
def export_admin_backup(
    format: str = "json",
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
):
    import csv
    import io
    from fastapi.responses import Response

    users = db.execute(select(User).order_by(User.id.asc())).scalars().all()
    identities = db.execute(select(UserIdentity)).scalars().all()
    wishlists = db.execute(select(Wishlist).order_by(Wishlist.id.asc())).scalars().all()
    sources = db.execute(select(Source).order_by(Source.id.asc())).scalars().all()

    ident_map: dict[int, list[dict[str, object]]] = {}
    for i in identities:
        ident_map.setdefault(i.user_id, []).append(
            {"channel_type": i.channel_type, "external_id": i.external_id, "username": i.username}
        )
    wish_map: dict[int, list[dict[str, object]]] = {}
    for w in wishlists:
        wish_map.setdefault(w.user_id, []).append(
            {
                "id": w.id,
                "product_name": w.product_name,
                "max_price": str(w.max_price) if w.max_price is not None else None,
                "is_active": w.is_active,
            }
        )

    if format.lower() == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["user_id", "display_name", "telegram_id", "receive_all_deals", "all_deals_platforms", "wishlists"])
        for u in users:
            tg_id = next((i["external_id"] for i in ident_map.get(u.id, []) if i["channel_type"] == "telegram"), "")
            wl_txt = " | ".join(w["product_name"] for w in wish_map.get(u.id, []) if w["is_active"])
            writer.writerow([u.id, u.display_name or "", tg_id, u.receive_all_deals, ",".join(u.all_deals_platforms or []), wl_txt])
        return Response(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="smart_deal_finder_backup.csv"'},
        )

    return {
        "users": [
            {
                "id": u.id,
                "display_name": u.display_name,
                "receive_all_deals": u.receive_all_deals,
                "all_deals_platforms": list(u.all_deals_platforms or []),
                "daily_alert_limit": u.daily_alert_limit,
                "cap_unlimited_override": u.cap_unlimited_override,
                "identities": ident_map.get(u.id, []),
                "wishlists": wish_map.get(u.id, []),
            }
            for u in users
        ],
        "sources": [
            {"id": s.id, "name": s.name, "source_type": s.source_type, "identifier": s.identifier, "is_active": s.is_active}
            for s in sources
        ],
    }


@router.delete("/forward-rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_forward_rule(
    rule_id: int,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> None:
    rule = db.get(ForwardRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="Forward rule not found")
    db.delete(rule)
    db.commit()


@router.post("/worker/heartbeat")
def record_worker_heartbeat(
    body: dict[str, object],
    _client=Depends(require_scope("ingest", "admin")),
) -> dict[str, object]:
    worker = str(body.get("worker") or "userbot_forwarder")[:64]
    channels = int(body.get("channels_monitored") or 0)
    meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
    metrics.record_heartbeat(worker, channels_monitored=channels, meta=meta)
    return {"ok": True, "worker": worker}


@router.get("/admin/overview")
def admin_overview(
    request: Request,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> dict[str, object]:
    from sqlalchemy import func

    total_sources = db.execute(select(func.count(Source.id))).scalar_one()
    active_sources = db.execute(select(func.count(Source.id)).where(Source.is_active.is_(True))).scalar_one()
    total_rules = db.execute(select(func.count(ForwardRule.id))).scalar_one()
    active_rules = db.execute(
        select(func.count(ForwardRule.id)).where(ForwardRule.is_active.is_(True))
    ).scalar_one()
    total_users = db.execute(select(func.count(User.id))).scalar_one()
    active_wishlists = db.execute(
        select(func.count(Wishlist.id)).where(Wishlist.is_active.is_(True))
    ).scalar_one()
    total_deals = db.execute(select(func.count(Deal.id))).scalar_one()
    duplicate_deals = db.execute(
        select(func.count(Deal.id)).where(Deal.is_duplicate.is_(True))
    ).scalar_one()
    sent_alerts = db.execute(
        select(func.count(Notification.id)).where(Notification.status == "sent")
    ).scalar_one()
    pending_alerts = db.execute(
        select(func.count(Notification.id)).where(Notification.status == "pending")
    ).scalar_one()
    drafts_pending = db.execute(
        select(func.count(ForwardLog.id)).where(ForwardLog.status == "draft")
    ).scalar_one()
    return {
        "sources_total": total_sources,
        "sources_active": active_sources,
        "forward_rules_total": total_rules,
        "forward_rules_active": active_rules,
        "users_total": total_users,
        "wishlists_active": active_wishlists,
        "deals_total": total_deals,
        "deals_duplicates": duplicate_deals,
        "alerts_sent": sent_alerts,
        "alerts_pending": pending_alerts,
        "drafts_pending": drafts_pending,
        "affiliates": request.app.state.affiliate_converter.provider_status(),
        "telemetry": metrics.snapshot(),
    }


@router.get("/admin/wishlist-filters")
def get_wishlist_filters(
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> dict[str, object]:
    return load_wishlist_filters(db)


@router.put("/admin/wishlist-filters")
def update_wishlist_filters(
    body: dict[str, object],
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> dict[str, object]:
    raw_repl = body.get("replace_rules") if isinstance(body.get("replace_rules"), dict) else {}
    replace_rules = {str(k).strip(): str(v) for k, v in raw_repl.items() if str(k).strip()}
    raw_bl = body.get("blacklist_phrases") if isinstance(body.get("blacklist_phrases"), list) else []
    blacklist_phrases = [str(p).strip() for p in raw_bl if str(p).strip()]
    footer = str(body.get("footer_text")).strip() if body.get("footer_text") else None

    payload = {
        "replace_rules": replace_rules,
        "blacklist_phrases": blacklist_phrases,
        "footer_text": footer,
    }
    setting = db.get(AppSetting, "wishlist_filters")
    if setting is None:
        db.add(AppSetting(key="wishlist_filters", value=payload))
    else:
        setting.value = payload
    db.commit()
    return payload


@router.get("/admin/cap-settings")
def get_admin_cap_settings(
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> dict[str, int | None]:
    return load_cap_settings(db)


@router.put("/admin/cap-settings")
def update_admin_cap_settings(
    body: CapSettingsUpdate,
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> dict[str, object]:
    return save_cap_settings(
        db,
        global_daily_cap=body.global_daily_cap,
        referral_bonus_per_day=body.referral_bonus_per_day,
        referral_bonus_days=body.referral_bonus_days,
        reset_user_overrides=body.reset_user_overrides,
    )


@router.get("/admin/users")
def admin_users_with_wishlists(
    db: Session = Depends(get_db),
    _client=Depends(require_scope("admin")),
) -> list[dict[str, object]]:
    from sqlalchemy import func
    from app.db.base import utcnow

    now = utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    users = db.execute(select(User).order_by(User.id.asc())).scalars().all()
    user_ids = [u.id for u in users]
    identities = db.execute(select(UserIdentity)).scalars().all()
    wishlists = db.execute(select(Wishlist).order_by(Wishlist.id.asc())).scalars().all()
    cap_cfg = load_cap_settings(db)
    ref_stats_map = get_referral_stats_map(db, user_ids, now)
    today_counts = dict(
        db.execute(
            select(Notification.user_id, func.count(Notification.id))
            .where(
                Notification.created_at >= day_start,
                Notification.status.in_(("pending", "processing", "sent")),
            )
            .group_by(Notification.user_id)
        ).all()
    )
    all_deals_today_counts = dict(
        db.execute(
            select(Notification.user_id, func.count(Notification.id))
            .where(
                Notification.created_at >= day_start,
                Notification.match_reason == "all_unique_deals_mode",
                Notification.status.in_(("pending", "processing", "sent")),
            )
            .group_by(Notification.user_id)
        ).all()
    )

    ident_map: dict[int, list[dict[str, object]]] = {}
    for ident in identities:
        ident_map.setdefault(ident.user_id, []).append(
            {
                "channel_type": ident.channel_type,
                "external_id": ident.external_id,
                "username": ident.username,
                "is_reachable": ident.is_reachable,
            }
        )

    wish_map: dict[int, list[dict[str, object]]] = {}
    for w in wishlists:
        wish_map.setdefault(w.user_id, []).append(
            {
                "id": w.id,
                "product_name": w.product_name,
                "max_price": str(w.max_price) if w.max_price is not None else None,
                "min_discount_percent": str(w.min_discount_percent) if w.min_discount_percent is not None else None,
                "brand": w.brand,
                "preferred_platforms": w.preferred_platforms,
                "exclude_tokens": w.exclude_tokens,
                "is_active": w.is_active,
            }
        )

    result: list[dict[str, object]] = []
    for u in users:
        rstat = ref_stats_map.get(
            u.id,
            {"active_boost": 0, "active_boost_count": 0, "rewarded_count": 0, "pending_count": 0, "nearest_expiry": None},
        )
        base_cap, effective_cap, cap_source = compute_effective_all_deals_cap(
            u, cap_cfg["global_daily_cap"], int(rstat["active_boost"])
        )
        result.append(
            {
                "id": u.id,
                "display_name": u.display_name,
                "is_active": u.is_active,
                "notifications_paused": u.notifications_paused,
                "receive_all_deals": u.receive_all_deals,
                "all_deals_platforms": list(u.all_deals_platforms or []),
                "daily_alert_limit": u.daily_alert_limit,
                "cap_unlimited_override": u.cap_unlimited_override,
                "base_cap": base_cap,
                "effective_cap": effective_cap,
                "cap_source": cap_source,
                "referral_code": u.referral_code,
                "active_referral_boost": int(rstat["active_boost"]),
                "active_boost_count": int(rstat["active_boost_count"]),
                "referral_count": int(rstat["rewarded_count"]),
                "pending_referral_count": int(rstat["pending_count"]),
                "nearest_boost_expiry": rstat["nearest_expiry"].isoformat() if rstat["nearest_expiry"] else None,
                "alerts_today": int(today_counts.get(u.id, 0)),
                "all_deals_today": int(all_deals_today_counts.get(u.id, 0)),
                "identities": ident_map.get(u.id, []),
                "wishlists": wish_map.get(u.id, []),
            }
        )
    return result
