"""
Sankmo-style MTProto Userbot Forwarder (Option 3).

Runs ONE dedicated secondary Telegram account on your server so end-users never log in.
Supports BOTH:
  - Public channels: @channelname, https://t.me/channelname, https://t.me/s/channelname
  - Private channels: https://t.me/+inviteHash, https://t.me/joinchat/inviteHash
  - Numeric channel IDs: -1001234567890

Channels can be provided in two ways:
  1. Seeded in .env via USERBOT_CHANNELS (comma-separated)
  2. Added dynamically via POST /api/v1/sources with source_type="telegram_userbot"
     (the worker periodically syncs active sources and auto-joins new ones with anti-ban delay!)

Usage:
  1. Install extra:  uv pip install -e ".[userbot]"
  2. One-time login: python -m bots.userbot_forwarder --login
  3. Run 24/7:       python -m bots.userbot_forwarder
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [userbot] %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("userbot_forwarder")

_ADDLIST_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/addlist/([A-Za-z0-9_\-]+)",
    re.IGNORECASE,
)
_INVITE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)([A-Za-z0-9_\-]+)",
    re.IGNORECASE,
)
_PUBLIC_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,})(?:[/?]|$)",
    re.IGNORECASE,
)
_USERNAME_RE = re.compile(r"^@([A-Za-z][A-Za-z0-9_]{3,})$")
_NUMERIC_ID_RE = re.compile(r"^-?\d{5,20}$")
_EXPIRED_KEYWORDS = ("expired", "out of stock", "oos", "sold out", "deal over", "price increased")


@dataclass(frozen=True)
class ChannelRef:
    kind: str  # "invite", "username", "numeric_id"
    value: str
    raw: str


def parse_channel_ref(raw: str) -> ChannelRef | None:
    """Normalize a user-supplied channel reference, invite link, or addlist folder link."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None

    m = _ADDLIST_RE.search(cleaned)
    if m:
        return ChannelRef(kind="addlist", value=m.group(1), raw=cleaned)

    m = _INVITE_RE.search(cleaned)
    if m:
        return ChannelRef(kind="invite", value=m.group(1), raw=cleaned)

    if _NUMERIC_ID_RE.match(cleaned):
        return ChannelRef(kind="numeric_id", value=cleaned, raw=cleaned)

    m = _USERNAME_RE.match(cleaned)
    if m:
        return ChannelRef(kind="username", value=m.group(1).lower(), raw=cleaned)

    m = _PUBLIC_URL_RE.search(cleaned)
    if m:
        slug = m.group(1).lower()
        if slug not in {"share", "proxy", "socks", "addstickers", "addemoji", "iv", "c"}:
            return ChannelRef(kind="username", value=slug, raw=cleaned)

    return None


def extract_full_message_text(text: str, entities: list[Any] | None) -> str:
    """Append hidden inline URLs (MessageEntityTextUrl) so affiliate/product links aren't lost."""
    base = (text or "").strip()
    if not entities:
        return base

    extra_urls: list[str] = []
    for ent in entities:
        url = getattr(ent, "url", None)
        if not url and isinstance(ent, dict):
            url = ent.get("url")
        if url and str(url) not in base and str(url) not in extra_urls:
            extra_urls.append(str(url))

    if not extra_urls:
        return base
    return f"{base}\n" + "\n".join(extra_urls) if base else "\n".join(extra_urls)


def build_ingest_payload(
    *,
    raw_text: str,
    raw_html: str | None = None,
    chat_id: int | str,
    chat_title: str,
    message_id: int | str,
    posted_at: datetime | None = None,
) -> dict[str, Any]:
    """Build exact JSON payload for Main Engine POST /api/v1/ingest/deals."""
    cid = str(chat_id)
    ts = posted_at or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    payload: dict[str, Any] = {
        "raw_text": raw_text,
        "source_type": "telegram_userbot",
        "source_identifier": cid,
        "source_name": chat_title or cid,
        "source_chat_id": cid,
        "source_message_id": str(message_id),
        "posted_at": ts.isoformat(),
    }
    if raw_html:
        payload["raw_html"] = raw_html
    return payload


def is_expired_edit(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in _EXPIRED_KEYWORDS)


def _normalize_telethon_channel_id(chat_id: int) -> str:
    """Ensure channel ID matches standard Bot API -100... format."""
    cid = str(chat_id)
    if cid.startswith("-100") or cid.startswith("-"):
        return cid
    return f"-100{cid}"


def _load_env_config() -> dict[str, Any]:
    api_id_raw = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    if not api_id_raw or not api_hash:
        raise SystemExit(
            "Missing TG_API_ID or TG_API_HASH in .env. "
            "Get them from https://my.telegram.org using a dedicated secondary Telegram account."
        )
    seed_raw = os.getenv("USERBOT_CHANNELS", "")
    seed_channels = [x.strip() for x in seed_raw.split(",") if x.strip()]
    return {
        "api_id": int(api_id_raw),
        "api_hash": api_hash,
        "session_path": os.getenv("TG_SESSION_PATH", "./sessions/deal_worker").strip(),
        "session_string": os.getenv("TG_SESSION_STRING", "").strip(),
        "engine_base_url": os.getenv("ENGINE_BASE_URL", "http://127.0.0.1:8000").rstrip("/"),
        "ingest_api_key": os.getenv("ENGINE_INGEST_API_KEY", "").strip(),
        "seed_channels": seed_channels,
        "sync_interval": max(15, int(os.getenv("USERBOT_SYNC_INTERVAL_SECONDS", "60"))),
        "join_delay": max(5, int(os.getenv("USERBOT_JOIN_DELAY_SECONDS", "12"))),
    }


async def _run_login(cfg: dict[str, Any]) -> None:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    session_file = Path(cfg["session_path"])
    session_file.parent.mkdir(parents=True, exist_ok=True)

    async with TelegramClient(str(session_file), cfg["api_id"], cfg["api_hash"]) as client:
        me = await client.get_me()
        session_str = StringSession.save(client.session)
        print(f"\nLogged in successfully as: {me.first_name} (@{me.username or 'no_username'}, id={me.id})")
        print(f"Session file saved to: {session_file}.session")
        print("\nFor cloud deployments (no local disk), put this in TG_SESSION_STRING (keep SECRET!):")
        print(session_str)


async def _join_addlist_safe(client: Any, ref: ChannelRef) -> tuple[str | None, list[tuple[str, str, str]]]:
    """
    Inspect & join a Telegram shared folder (https://t.me/addlist/<slug>).
    Returns (folder_title, list of (normalized_chat_id, title, identifier)).
    """
    from telethon.errors import FloodWaitError
    from telethon.tl.functions.chatlists import CheckChatlistInviteRequest, JoinChatlistInviteRequest

    joined_channels: list[tuple[str, str, str]] = []
    folder_title: str | None = None

    try:
        invite = await client(CheckChatlistInviteRequest(slug=ref.value))
        raw_title = getattr(invite, "title", None)
        folder_title = getattr(raw_title, "text", None) or (str(raw_title) if raw_title else None)

        chats = list(getattr(invite, "chats", None) or [])
        already_peers = list(getattr(invite, "already_peers", None) or [])
        missing_peers = list(getattr(invite, "missing_peers", None) or [])
        all_peers = missing_peers or already_peers

        if missing_peers:
            try:
                await client(JoinChatlistInviteRequest(slug=ref.value, peers=missing_peers))
                logger.info("Joined addlist folder '%s' (%d new channel(s)).", folder_title or ref.value, len(missing_peers))
            except FloodWaitError as exc:
                wait_s = int(exc.seconds) + 2
                logger.warning("FloodWaitError joining addlist %s: sleeping %ss", ref.value, wait_s)
                await asyncio.sleep(wait_s)
            except Exception as exc:
                logger.warning("JoinChatlistInviteRequest note for %s: %s", ref.value, exc)

        for chat in chats:
            chat_id_raw = getattr(chat, "id", None)
            if chat_id_raw is None:
                continue
            cid = _normalize_telethon_channel_id(chat_id_raw)
            title = getattr(chat, "title", None) or getattr(chat, "username", None) or cid
            # Always use canonical numeric Telegram ID (-100...) so no duplicate URL/ID rows are created
            joined_channels.append((cid, str(title), cid))

        logger.info("Addlist '%s' resolved %d channel(s).", folder_title or ref.value, len(joined_channels))
    except FloodWaitError as exc:
        wait_s = int(exc.seconds) + 2
        logger.warning("FloodWaitError checking addlist %s: sleeping %ss", ref.value, wait_s)
        await asyncio.sleep(wait_s)
    except Exception as exc:
        logger.warning("Failed to process addlist %s: %s: %s", ref.raw, type(exc).__name__, exc)

    return folder_title, joined_channels


async def _join_channel_safe(client: Any, ref: ChannelRef) -> tuple[str | None, str | None]:
    """Join a public or private channel safely. Returns (normalized_chat_id, title)."""
    from telethon.errors import (
        FloodWaitError,
        InviteHashExpiredError,
        InviteHashInvalidError,
        UserAlreadyParticipantError,
    )
    from telethon.tl.functions.channels import JoinChannelRequest
    from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest

    try:
        if ref.kind == "invite":
            try:
                invite_info = await client(CheckChatInviteRequest(ref.value))
                chat_obj = getattr(invite_info, "chat", None)
                if chat_obj is not None:
                    cid = _normalize_telethon_channel_id(chat_obj.id)
                    return cid, getattr(chat_obj, "title", cid)
            except (InviteHashExpiredError, InviteHashInvalidError) as exc:
                logger.warning("Invalid/expired invite link %s: %s", ref.raw, type(exc).__name__)
                return None, None

            try:
                updates = await client(ImportChatInviteRequest(ref.value))
                chats = getattr(updates, "chats", None) or []
                if chats:
                    chat = chats[0]
                    cid = _normalize_telethon_channel_id(chat.id)
                    logger.info("Joined private channel: %s (%s)", getattr(chat, "title", cid), cid)
                    return cid, getattr(chat, "title", cid)
            except UserAlreadyParticipantError:
                logger.info("Already a member of invite %s", ref.raw)
                return None, None

        elif ref.kind == "username":
            entity = await client.get_entity(ref.value)
            try:
                await client(JoinChannelRequest(entity))
                logger.info("Joined public channel: @%s", ref.value)
            except UserAlreadyParticipantError:
                pass
            cid = _normalize_telethon_channel_id(entity.id)
            return cid, getattr(entity, "title", f"@{ref.value}")

        elif ref.kind == "numeric_id":
            entity = await client.get_entity(int(ref.value))
            cid = _normalize_telethon_channel_id(entity.id)
            return cid, getattr(entity, "title", cid)

    except FloodWaitError as exc:
        wait_s = int(exc.seconds) + 2
        logger.warning("Telegram FloodWaitError: sleeping %ss before next join.", wait_s)
        await asyncio.sleep(wait_s)
    except Exception as exc:
        logger.warning("Failed to join %s: %s: %s", ref.raw, type(exc).__name__, exc)

    return None, None


async def _run_forwarder(cfg: dict[str, Any]) -> None:
    if not cfg["ingest_api_key"]:
        raise SystemExit(
            "Missing ENGINE_INGEST_API_KEY in .env (use your 'listener' key from API_KEYS)."
        )

    from telethon import TelegramClient, events
    from telethon.sessions import StringSession

    session_obj: Any
    if cfg["session_string"]:
        session_obj = StringSession(cfg["session_string"])
    else:
        session_file = Path(cfg["session_path"])
        session_file.parent.mkdir(parents=True, exist_ok=True)
        session_obj = str(session_file)

    engine_url = cfg["engine_base_url"]
    headers = {"X-API-Key": cfg["ingest_api_key"]}

    # Track ONLY explicitly enabled chat IDs (never forward random chats the account belongs to!)
    active_chat_ids: dict[str, str] = {}
    paused_chat_ids: set[str] = set()
    joined_refs: set[str] = set()
    client = TelegramClient(session_obj, cfg["api_id"], cfg["api_hash"])
    http_client = httpx.AsyncClient(timeout=20.0)

    async def _catch_up_channel(chat_id_str: str, chat_title: str, last_msg_id: str | None) -> None:
        """Replay missed channel posts since last_message_id after a restart/deploy."""
        if not last_msg_id or not str(last_msg_id).isdigit():
            return
        min_id = int(last_msg_id)
        try:
            entity = await client.get_entity(int(chat_id_str))
            missed: list[Any] = []
            async for msg in client.iter_messages(entity, min_id=min_id, limit=25, reverse=True):
                missed.append(msg)
            if not missed:
                return
            logger.info("Catch-up replaying %d missed message(s) from %s (after #%d)", len(missed), chat_title, min_id)
            for msg in missed:
                plain_raw = msg.raw_text or ""
                full_text = extract_full_message_text(plain_raw, msg.entities)
                if not full_text:
                    continue
                from app.services.tg_format import append_missing_urls_html, entities_to_html

                raw_html = entities_to_html(plain_raw, msg.entities)
                if raw_html:
                    raw_html = append_missing_urls_html(raw_html, full_text)
                payload = build_ingest_payload(
                    raw_text=full_text,
                    raw_html=raw_html,
                    chat_id=chat_id_str,
                    chat_title=chat_title,
                    message_id=msg.id,
                    posted_at=msg.date,
                )
                if getattr(msg, "photo", None):
                    try:
                        import base64

                        photo_bytes = await client.download_media(msg, file=bytes)
                        if photo_bytes and len(photo_bytes) <= 5 * 1024 * 1024:
                            payload["image_base64"] = base64.b64encode(photo_bytes).decode("ascii")
                            payload["media_type"] = "photo"
                    except Exception:
                        pass
                await http_client.post(f"{engine_url}/api/v1/ingest/deals", headers=headers, json=payload)
        except Exception as exc:
            logger.warning("Catch-up error for %s: %s", chat_title, exc)

    async def _sync_channels() -> None:
        raw_refs: list[tuple[int | None, str, str | None, str | None]] = [(None, c, None, None) for c in cfg["seed_channels"]]
        new_paused: set[str] = set()
        try:
            resp = await http_client.get(
                f"{engine_url}/api/v1/sources",
                params={"source_type": "telegram_userbot"},
                headers=headers,
            )
            if resp.status_code == 200:
                for src in resp.json():
                    ident = str(src.get("identifier") or "").strip()
                    last_mid = src.get("last_message_id")
                    cur_name = str(src.get("name") or "").strip()
                    if not ident:
                        continue
                    if not src.get("is_active", True):
                        new_paused.add(ident)
                        active_chat_ids.pop(ident, None)
                        continue
                    raw_refs.append((src.get("id"), ident, str(last_mid) if last_mid else None, cur_name))
            else:
                logger.warning("Could not fetch sources (HTTP %s): %s", resp.status_code, resp.text[:120])
        except Exception as exc:
            logger.warning("Source sync error: %s", exc)
        paused_chat_ids.clear()
        paused_chat_ids.update(new_paused)

        # Keep track of active refs; join only newly discovered ones with anti-ban delay
        desired_chat_ids: set[str] = set()
        for src_id, raw, last_mid, cur_name in raw_refs:
            ref = parse_channel_ref(raw)
            if ref is None:
                continue
            if ref.kind == "numeric_id":
                desired_chat_ids.add(ref.value)
            if raw in joined_refs:
                continue

            if ref.kind == "addlist":
                folder_title, folder_channels = await _join_addlist_safe(client, ref)
                joined_refs.add(raw)
                for ch_id, ch_title, ch_ident in folder_channels:
                    active_chat_ids[ch_id] = ch_title
                    desired_chat_ids.add(ch_id)
                    joined_refs.add(ch_ident)
                    try:
                        await http_client.post(
                            f"{engine_url}/api/v1/sources",
                            headers=headers,
                            json={
                                "name": ch_title[:150],
                                "source_type": "telegram_userbot",
                                "identifier": ch_ident,
                            },
                        )
                    except Exception:
                        pass
                if src_id and folder_channels:
                    label = f"Folder: {folder_title or ref.value[:8]} ({len(folder_channels)} ch)"
                    try:
                        await http_client.patch(
                            f"{engine_url}/api/v1/sources/{src_id}",
                            headers=headers,
                            json={"name": label[:150]},
                        )
                    except Exception:
                        pass
                await asyncio.sleep(cfg["join_delay"])
                continue

            cid, title = await _join_channel_safe(client, ref)
            joined_refs.add(raw)
            if cid:
                active_chat_ids[cid] = title or raw
                desired_chat_ids.add(cid)
                # Upgrade link-only rows to canonical numeric Telegram ID + real title in-place
                if src_id:
                    patch_body: dict[str, str] = {}
                    if title and (
                        not cur_name
                        or cur_name.startswith("@")
                        or cur_name.startswith("Private (")
                        or cur_name.startswith("Channel ")
                    ):
                        patch_body["name"] = title[:150]
                    if raw.startswith("https://t.me/") and not raw.startswith("https://t.me/addlist/"):
                        patch_body["identifier"] = cid
                    if patch_body:
                        try:
                            await http_client.patch(
                                f"{engine_url}/api/v1/sources/{src_id}",
                                headers=headers,
                                json=patch_body,
                            )
                        except Exception:
                            pass
                await _catch_up_channel(cid, title or raw, last_mid)
            await asyncio.sleep(cfg["join_delay"])

        if desired_chat_ids:
            logger.info("Monitoring %d active channel(s).", len(active_chat_ids))

        # Report live worker heartbeat so the Admin Dashboard displays real-time Online/Offline status
        try:
            await http_client.post(
                f"{engine_url}/api/v1/worker/heartbeat",
                headers=headers,
                json={
                    "worker": "userbot_forwarder",
                    "channels_monitored": len(active_chat_ids),
                    "meta": {"mode": "read_only"},
                },
            )
        except Exception:
            pass

    async def _forward_message(event: Any, *, is_edit: bool) -> None:
        msg = event.message
        if msg is None:
            return
        chat_id = _normalize_telethon_channel_id(event.chat_id)
        # Strict allowlist: NEVER forward from paused chats or unapproved random groups!
        if chat_id in paused_chat_ids or chat_id not in active_chat_ids:
            return

        full_text = extract_full_message_text(msg.raw_text or "", msg.entities)
        if not full_text:
            return

        if is_edit:
            if not is_expired_edit(full_text):
                return
            try:
                resp = await http_client.post(
                    f"{engine_url}/api/v1/deals/expire",
                    headers=headers,
                    json={"source_chat_id": chat_id, "source_message_id": str(msg.id)},
                )
                logger.info("Marked edit expired chat=%s msg=%s -> HTTP %s", chat_id, msg.id, resp.status_code)
            except Exception as exc:
                logger.warning("Failed marking expired chat=%s msg=%s: %s", chat_id, msg.id, exc)
            return

        chat = await event.get_chat()
        chat_title = getattr(chat, "title", None) or getattr(chat, "username", None) or active_chat_ids.get(chat_id, chat_id)
        from app.services.tg_format import append_missing_urls_html, entities_to_html

        raw_html = entities_to_html(msg.raw_text or "", msg.entities)
        if raw_html:
            raw_html = append_missing_urls_html(raw_html, full_text)
        payload = build_ingest_payload(
            raw_text=full_text,
            raw_html=raw_html,
            chat_id=chat_id,
            chat_title=str(chat_title),
            message_id=msg.id,
            posted_at=msg.date,
        )
        # Preserve original deal photo so matched users receive the deal as-is with image
        if getattr(msg, "photo", None):
            try:
                import base64

                photo_bytes = await client.download_media(msg, file=bytes)
                if photo_bytes and len(photo_bytes) <= 5 * 1024 * 1024:
                    payload["image_base64"] = base64.b64encode(photo_bytes).decode("ascii")
                    payload["media_type"] = "photo"
            except Exception as exc:
                logger.warning("Could not download photo for msg=%s: %s", msg.id, exc)
        try:
            resp = await http_client.post(
                f"{engine_url}/api/v1/ingest/deals",
                headers=headers,
                json=payload,
            )
            if resp.status_code == 200:
                body = resp.json()
                logger.info(
                    "chat=%s msg=%s status=%s matches=%s provider=%s",
                    chat_title,
                    msg.id,
                    body.get("status"),
                    body.get("matched_count"),
                    body.get("affiliate_provider"),
                )
            else:
                logger.warning("Ingest HTTP %s for msg=%s: %s", resp.status_code, msg.id, resp.text[:160])
        except Exception as exc:
            logger.error("Failed submitting msg=%s: %s", msg.id, exc)

    @client.on(events.NewMessage())
    async def _on_new_message(event: Any) -> None:
        if not event.is_channel:
            return
        await _forward_message(event, is_edit=False)

    @client.on(events.MessageEdited())
    async def _on_edited_message(event: Any) -> None:
        if not event.is_channel:
            return
        await _forward_message(event, is_edit=True)

    import inspect

    started: Any = client.start()
    if inspect.isawaitable(started):
        await started
    me = await client.get_me()
    logger.info("Userbot started (read-only) as %s (@%s)", me.first_name, me.username or "no_username")

    # Initial sync + periodic background sync for dynamically added invite links/channels
    await _sync_channels()

    async def _sync_loop() -> None:
        while True:
            await asyncio.sleep(cfg["sync_interval"])
            await _sync_channels()

    sync_task = asyncio.create_task(_sync_loop())
    try:
        await client.run_until_disconnected()
    finally:
        sync_task.cancel()
        await http_client.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Sankmo-style MTProto Userbot Forwarder")
    parser.add_argument(
        "--login",
        action="store_true",
        help="Run one-time interactive login to create session file & print TG_SESSION_STRING",
    )
    args = parser.parse_args()
    cfg = _load_env_config()
    if args.login:
        asyncio.run(_run_login(cfg))
    else:
        asyncio.run(_run_forwarder(cfg))


if __name__ == "__main__":
    main()
