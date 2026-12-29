from __future__ import annotations

import html
import logging
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.base import utcnow
from app.db.models import Deal, ForwardRule

logger = logging.getLogger(__name__)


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
        import re

        for find_str, repl_str in replace_rules.items():
            if find_str:
                result = re.sub(re.escape(find_str), str(repl_str), result, flags=re.IGNORECASE)
    return result.strip()


def format_forwarded_text(rule: ForwardRule, deal: Deal, *, max_length: int = 4096) -> str:
    """Format exact original deal text with promo cleanup, header/footer, and optional affiliate URL swap."""
    source_body = deal.affiliate_text if (rule.apply_affiliate and deal.affiliate_text) else (deal.raw_text or deal.product_name)
    body = source_body.strip()
    body = apply_promo_filters(body, rule.blacklist_phrases, rule.replace_rules)

    if (
        rule.apply_affiliate
        and not deal.affiliate_text
        and deal.raw_url
        and deal.affiliate_url
        and deal.affiliate_url != deal.raw_url
    ):
        body = body.replace(deal.raw_url, deal.affiliate_url)

    parts: list[str] = []
    if rule.header_text and rule.header_text.strip():
        parts.append(html.escape(rule.header_text.strip()))
    if body:
        parts.append(html.escape(body))
    if rule.footer_text and rule.footer_text.strip():
        parts.append(html.escape(rule.footer_text.strip()))

    full = "\n\n".join(parts)
    if len(full) <= max_length:
        return full
    return full[: max(40, max_length - 1)] + "…"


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
    Send deal to destination channel(s) using the Listener Bot token.
    Uploads photo bytes ONCE and caches deal.listener_photo_file_id on Telegram's CDN
    for instant reuse across all remaining destination channels (zero disk needed!).
    """
    stats = {"rules_matched": len(rules), "forwarded": 0, "failed": 0}
    if not rules or not settings.listener_bot_token:
        return stats

    msg_url = f"https://api.telegram.org/bot{settings.listener_bot_token}/sendMessage"
    photo_url = f"https://api.telegram.org/bot{settings.listener_bot_token}/sendPhoto"
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0)
    now = utcnow()

    cached_bytes = image_bytes
    if cached_bytes is None and deal.image_path:
        p = Path(deal.image_path)
        if p.is_file():
            cached_bytes = p.read_bytes()

    try:
        for rule in rules:
            resp: httpx.Response | None = None
            caption = format_forwarded_text(rule, deal, max_length=1024)

            if rule.include_image and (deal.listener_photo_file_id or cached_bytes):
                try:
                    if deal.listener_photo_file_id:
                        resp = await client.post(
                            photo_url,
                            json={
                                "chat_id": rule.destination_chat_id,
                                "photo": deal.listener_photo_file_id,
                                "caption": caption,
                                "parse_mode": "HTML",
                            },
                        )
                    elif cached_bytes:
                        resp = await client.post(
                            photo_url,
                            data={
                                "chat_id": rule.destination_chat_id,
                                "caption": caption,
                                "parse_mode": "HTML",
                            },
                            files={"photo": (f"deal_{deal.id}.jpg", cached_bytes, "image/jpeg")},
                        )
                    if resp is not None and resp.status_code == 200:
                        # Cache Telegram's hosted file_id so remaining channels skip re-upload!
                        if not deal.listener_photo_file_id:
                            photos = (resp.json().get("result") or {}).get("photo") or []
                            if photos and photos[-1].get("file_id"):
                                deal.listener_photo_file_id = str(photos[-1]["file_id"])
                    elif resp is not None:
                        logger.warning(
                            "ForwardRule #%s sendPhoto HTTP %s: %s; falling back to sendMessage",
                            rule.id,
                            resp.status_code,
                            resp.text[:140],
                        )
                        resp = None
                except httpx.HTTPError as exc:
                    logger.warning("ForwardRule #%s sendPhoto error: %s", rule.id, exc)
                    resp = None

            if resp is None:
                try:
                    resp = await client.post(
                        msg_url,
                        json={
                            "chat_id": rule.destination_chat_id,
                            "text": format_forwarded_text(rule, deal, max_length=4096),
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True,
                        },
                    )
                except httpx.HTTPError as exc:
                    logger.warning("ForwardRule #%s sendMessage error: %s", rule.id, exc)
                    stats["failed"] += 1
                    continue

            if resp.status_code == 200:
                rule.forwarded_count += 1
                rule.last_forwarded_at = now
                stats["forwarded"] += 1
            else:
                logger.warning(
                    "ForwardRule #%s failed HTTP %s -> dest=%s: %s",
                    rule.id,
                    resp.status_code,
                    rule.destination_chat_id,
                    resp.text[:160],
                )
                stats["failed"] += 1
    finally:
        if owns_client:
            await client.aclose()

    db.commit()
    return stats
