from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.security import verify_webhook_secret
from app.db.session import get_db
from app.services.pipeline import (
    DealIngestionInput,
    mark_deal_expired_by_message,
    process_incoming_deal,
)
from app.services.telegram import (
    answer_callback_query,
    handle_wishlist_bot_message,
    handle_wishlist_callback,
    send_wishlist_reply,
)
from app.services.tg_format import append_missing_urls_html, entities_to_html

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def _extract_forward_source_info(msg: dict[str, Any]) -> tuple[str, str]:
    """Identify the original channel for forwarded Telegram messages (Bot API v7 forward_origin + legacy)."""
    origin = msg.get("forward_origin") or {}
    if origin.get("type") == "channel" and isinstance(origin.get("chat"), dict):
        chat = origin["chat"]
        return str(chat.get("id") or "forwarded"), str(chat.get("title") or chat.get("username") or "Forwarded Channel")

    legacy_chat = msg.get("forward_from_chat")
    if isinstance(legacy_chat, dict):
        return str(legacy_chat.get("id") or "forwarded"), str(
            legacy_chat.get("title") or legacy_chat.get("username") or "Forwarded Channel"
        )

    chat = msg.get("chat") or {}
    return str(chat.get("id") or "listener"), str(chat.get("title") or chat.get("username") or "Listener Chat")


@router.post("/listener")
async def listener_webhook(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    secret_header: str | None = Header(default=None, alias="X-Telegram-Bot-Api-Secret-Token"),
) -> dict[str, object]:
    """Receives forwarded deals, group posts, or admin channel posts via Telegram Bot API webhook."""
    if not verify_webhook_secret(
        settings.listener_webhook_secret,
        secret_header,
        is_production=(settings.environment.lower() == "production"),
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook secret")

    update = await request.json()
    is_edit = "edited_message" in update or "edited_channel_post" in update
    msg = (
        update.get("channel_post")
        or update.get("edited_channel_post")
        or update.get("message")
        or update.get("edited_message")
    )
    if not isinstance(msg, dict):
        return {"ok": True, "ignored": "unsupported_update"}

    chat_id = str((msg.get("chat") or {}).get("id") or "")
    allowed = settings.allowed_listener_chat_ids()
    if allowed and chat_id not in allowed:
        return {"ok": True, "ignored": "chat_not_allowed"}

    text = msg.get("text") or msg.get("caption") or ""
    if not text.strip():
        return {"ok": True, "ignored": "empty_text"}
    if text.lstrip().startswith("/"):
        return {"ok": True, "ignored": "bot_command"}

    message_id = str(msg.get("message_id")) if msg.get("message_id") is not None else None

    # Handle edited posts marked expired/OOS
    if is_edit and message_id:
        lower = text.lower()
        if any(k in lower for k in ("expired", "out of stock", "oos", "sold out", "deal over")):
            expired_deal = mark_deal_expired_by_message(db, chat_id, message_id)
            return {
                "ok": True,
                "action": "marked_expired",
                "deal_id": expired_deal.id if expired_deal else None,
            }

    # Include hidden inline link URLs from Telegram message entities if not present in text
    entities = msg.get("entities") or msg.get("caption_entities") or []
    extra_urls = [
        str(ent["url"])
        for ent in entities
        if ent.get("type") == "text_link" and ent.get("url") and str(ent["url"]) not in text
    ]
    full_text = text if not extra_urls else f"{text}\n" + "\n".join(extra_urls)
    raw_html = entities_to_html(text, entities)
    if raw_html:
        raw_html = append_missing_urls_html(raw_html, full_text)

    source_identifier, source_name = _extract_forward_source_info(msg)
    posted_ts = msg.get("date")
    posted_at = datetime.fromtimestamp(posted_ts, tz=timezone.utc) if isinstance(posted_ts, (int, float)) else None

    # Download photo from Listener Bot if present (saved to disk ONLY if a wishlist matches)
    image_bytes: bytes | None = None
    photos = msg.get("photo")
    if isinstance(photos, list) and photos and settings.listener_bot_token:
        file_id = photos[-1].get("file_id")
        if file_id:
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    meta = await client.get(
                        f"https://api.telegram.org/bot{settings.listener_bot_token}/getFile",
                        params={"file_id": file_id},
                    )
                    file_path = (meta.json().get("result") or {}).get("file_path")
                    if file_path:
                        dl = await client.get(
                            f"https://api.telegram.org/file/bot{settings.listener_bot_token}/{file_path}"
                        )
                        if dl.status_code == 200 and len(dl.content) <= 5 * 1024 * 1024:
                            image_bytes = dl.content
            except Exception:
                image_bytes = None

    result = await process_incoming_deal(
        db,
        DealIngestionInput(
            raw_text=full_text,
            raw_html=raw_html,
            source_type="telegram_forward",
            source_identifier=source_identifier,
            source_name=source_name,
            source_chat_id=chat_id or None,
            source_message_id=message_id,
            posted_at=posted_at,
            image_bytes=image_bytes,
            media_type="photo" if image_bytes else None,
        ),
        settings=settings,
        affiliate_converter=request.app.state.affiliate_converter,
        memory_cache=request.app.state.memory_dedup_cache,
    )

    return {
        "ok": True,
        "status": result.status,
        "deal_id": result.deal.id,
        "matched_count": result.matched_count,
        "notifications_enqueued": result.notifications_enqueued,
        "affiliate_provider": result.affiliate_provider,
    }


@router.post("/wishlist")
async def wishlist_webhook(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    secret_header: str | None = Header(default=None, alias="X-Telegram-Bot-Api-Secret-Token"),
) -> dict[str, object]:
    """Handles menu buttons, smart free-text prompts, and commands on the Wishlist Bot."""
    if not verify_webhook_secret(
        settings.wishlist_webhook_secret,
        secret_header,
        is_production=(settings.environment.lower() == "production"),
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook secret")

    update = await request.json()

    # Inline keyboard button clicks
    cb = update.get("callback_query")
    if isinstance(cb, dict):
        cb_id = str(cb.get("id") or "")
        sender = cb.get("from") or {}
        cb_msg = cb.get("message") or {}
        chat = cb_msg.get("chat") or {}
        telegram_user_id = str(sender.get("id") or chat.get("id") or "")
        if not telegram_user_id:
            return {"ok": True, "ignored": "missing_user"}
        reply_obj = handle_wishlist_callback(
            db,
            telegram_user_id=telegram_user_id,
            username=sender.get("username"),
            display_name=" ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])) or None,
            data=str(cb.get("data") or ""),
            bot_username=settings.wishlist_bot_username,
        )
        await answer_callback_query(settings, cb_id, reply_obj.toast)
        sent = await send_wishlist_reply(
            settings,
            str(chat.get("id") or telegram_user_id),
            reply_obj.text,
            reply_markup=reply_obj.reply_markup,
            message_id_to_edit=cb_msg.get("message_id") if reply_obj.edit_message else None,
        )
        for target_chat_id, note_text in reply_obj.side_notifications:
            await send_wishlist_reply(settings, target_chat_id, note_text)
        return {"ok": True, "reply_sent": sent, "reply": reply_obj.text}

    msg = update.get("message")
    if not isinstance(msg, dict):
        return {"ok": True, "ignored": "unsupported_update"}

    text = msg.get("text") or ""
    sender = msg.get("from") or {}
    chat = msg.get("chat") or {}
    telegram_user_id = str(sender.get("id") or chat.get("id") or "")
    if not telegram_user_id:
        return {"ok": True, "ignored": "missing_user"}

    reply_obj = handle_wishlist_bot_message(
        db,
        telegram_user_id=telegram_user_id,
        username=sender.get("username"),
        display_name=" ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])) or None,
        text=text,
        bot_username=settings.wishlist_bot_username,
    )

    sent = await send_wishlist_reply(
        settings,
        str(chat.get("id") or telegram_user_id),
        reply_obj.text,
        reply_markup=reply_obj.reply_markup,
        remove_legacy_keyboard=reply_obj.remove_legacy_keyboard,
    )
    for target_chat_id, note_text in reply_obj.side_notifications:
        await send_wishlist_reply(settings, target_chat_id, note_text)
    return {"ok": True, "reply_sent": sent, "reply": reply_obj.text}
