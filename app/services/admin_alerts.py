from __future__ import annotations

import html
import logging
import time
from threading import Lock

import httpx

from app.core.config import Settings

logger = logging.getLogger(__name__)

_ALERT_LOCK = Lock()
_LAST_SENT: dict[str, float] = {}


def should_send_alert(alert_key: str, cooldown_seconds: float = 1800.0) -> bool:
    """Rate-limit admin Telegram alerts so one outage never spams the admin."""
    now = time.monotonic()
    with _ALERT_LOCK:
        last = _LAST_SENT.get(alert_key)
        if last is not None and (now - last) < cooldown_seconds:
            return False
        _LAST_SENT[alert_key] = now
        return True


def clear_admin_alert_cooldowns() -> None:
    with _ALERT_LOCK:
        _LAST_SENT.clear()


async def send_admin_alert(
    settings: Settings,
    alert_key: str,
    message: str,
    *,
    cooldown_seconds: float = 1800.0,
    http_client: httpx.AsyncClient | None = None,
) -> bool:
    """Send a cooldown-throttled alert to ADMIN_TELEGRAM_CHAT_ID via Listener/Wishlist Bot."""
    chat_id = (settings.admin_telegram_chat_id or "").strip()
    token = settings.listener_bot_token or settings.wishlist_bot_token
    if not chat_id or not token:
        return False
    if not should_send_alert(alert_key, cooldown_seconds=cooldown_seconds):
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": f"🚨 <b>DealEngine Alert</b>\n\n{html.escape(message)}",
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=8.0)
    try:
        resp = await client.post(url, json=payload)
        return resp.status_code == 200
    except httpx.HTTPError as exc:
        logger.warning("Failed sending admin alert '%s': %s", alert_key, exc)
        return False
    finally:
        if owns_client:
            await client.aclose()
