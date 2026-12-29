from __future__ import annotations

import asyncio
import logging
import os

import httpx

from app.core.config import get_settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
# Prevent httpx from logging Telegram Bot API URLs (which contain bot tokens)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("polling")


async def _poll_bot(
    name: str,
    token: str,
    webhook_url: str,
    webhook_secret: str,
    allowed_updates: list[str],
) -> None:
    if not token:
        logger.warning("[%s] Bot token missing; skipping polling loop.", name)
        return

    tg_base = f"https://api.telegram.org/bot{token}"
    headers = {"X-Telegram-Bot-Api-Secret-Token": webhook_secret} if webhook_secret else {}
    offset: int | None = None

    async with httpx.AsyncClient(timeout=httpx.Timeout(40.0, connect=10.0)) as client:
        # Ensure webhook mode is cleared so getUpdates works locally
        try:
            info_resp = await client.get(f"{tg_base}/getWebhookInfo")
            prev_url = (info_resp.json().get("result") or {}).get("url") or ""
            if prev_url:
                logger.info("[%s] Clearing previous webhook (%s) for local polling.", name, prev_url)
            await client.post(f"{tg_base}/deleteWebhook", json={"drop_pending_updates": False})
        except Exception as exc:
            logger.warning("[%s] Could not clear webhook: %s", name, exc)

        logger.info("[%s] Polling started -> forwarding updates to %s", name, webhook_url)

        while True:
            try:
                params: dict[str, object] = {
                    "timeout": 25,
                    "allowed_updates": allowed_updates,
                }
                if offset is not None:
                    params["offset"] = offset

                resp = await client.post(f"{tg_base}/getUpdates", json=params)
                if resp.status_code != 200:
                    logger.warning("[%s] getUpdates HTTP %s: %s", name, resp.status_code, resp.text[:160])
                    await asyncio.sleep(3)
                    continue

                data = resp.json()
                updates = data.get("result") or []
                for update in updates:
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        offset = update_id + 1

                    try:
                        fwd = await client.post(webhook_url, headers=headers, json=update)
                        body = fwd.json() if fwd.headers.get("content-type", "").startswith("application/json") else {}
                        if name == "LISTENER":
                            logger.info(
                                "[LISTENER] update=%s status=%s matches=%s provider=%s",
                                update_id,
                                body.get("status") or body.get("action") or body.get("ignored") or fwd.status_code,
                                body.get("matched_count"),
                                body.get("affiliate_provider"),
                            )
                        else:
                            msg = update.get("message") or {}
                            cb = update.get("callback_query") or {}
                            label = (msg.get("text") or f"cb:{cb.get('data')}" if cb else "").replace("\n", " ")[:60]
                            logger.info(
                                "[WISHLIST] update=%s event=%r reply_sent=%s",
                                update_id,
                                label,
                                body.get("reply_sent"),
                            )
                    except Exception as exc:
                        logger.error("[%s] Failed forwarding update=%s: %s", name, update_id, exc)
            except asyncio.CancelledError:
                logger.info("[%s] Polling stopped.", name)
                raise
            except httpx.ReadTimeout:
                continue
            except Exception as exc:
                logger.warning("[%s] Polling error: %s — retrying in 3s", name, exc)
                await asyncio.sleep(3)


async def main() -> None:
    settings = get_settings()
    base_url = os.getenv("LOCAL_ENGINE_URL", "http://127.0.0.1:8000").rstrip("/")

    await asyncio.gather(
        _poll_bot(
            name="LISTENER",
            token=settings.listener_bot_token,
            webhook_url=f"{base_url}/webhooks/listener",
            webhook_secret=settings.listener_webhook_secret,
            allowed_updates=["message", "edited_message", "channel_post", "edited_channel_post"],
        ),
        _poll_bot(
            name="WISHLIST",
            token=settings.wishlist_bot_token,
            webhook_url=f"{base_url}/webhooks/wishlist",
            webhook_secret=settings.wishlist_webhook_secret,
            allowed_updates=["message", "callback_query"],
        ),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
