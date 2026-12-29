from __future__ import annotations

import html
import logging
import re
import secrets
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from threading import Lock
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models import User, UserIdentity, Wishlist
from app.services.normalizer import extract_attributes, extract_brand, infer_category, normalize_text, unique_tokens
from app.services.notifier import summarize_user_wishlists
from app.services.referrals import (
    activate_referral_if_pending,
    build_referral_links,
    compute_effective_all_deals_cap,
    ensure_referral_code,
    extract_referral_code_from_start,
    get_referral_stats_map,
    load_cap_settings,
    register_pending_referral,
)

logger = logging.getLogger(__name__)

# Lightweight in-memory conversation state for confirm-add / set-max-price flows
_STATE_LOCK = Lock()
_PENDING_CONFIRMS: dict[str, dict[str, Any]] = {}  # token -> {user_id, product_name, max_price}
_USER_MODE: dict[int, dict[str, Any]] = {}  # user_id -> {mode: "await_product"|"await_price", ...}

_NATURAL_PRICE_RE = re.compile(
    r"\b(?:under|below|max|upto|up\s+to|less\s+than|<=?)\s*(?:₹|rs\.?|inr)?\s*([\d,]+(?:\.\d{1,2})?)\b",
    re.IGNORECASE,
)

WISHLIST_BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "menu", "description": "Open main menu"},
    {"command": "add", "description": "Add a product to wishlist"},
    {"command": "list", "description": "View your saved wishlists"},
    {"command": "alldeals", "description": "Toggle ALL unique deals mode"},
    {"command": "refer", "description": "Refer friends for daily boost"},
    {"command": "remove", "description": "Remove a wishlist item"},
    {"command": "pause", "description": "Pause all deal alerts"},
    {"command": "resume", "description": "Resume deal alerts"},
    {"command": "help", "description": "Show how to use this bot"},
]


@dataclass(frozen=True)
class BotReply:
    text: str
    reply_markup: dict[str, Any] | None = None
    edit_message: bool = False
    toast: str | None = None
    side_notifications: tuple[tuple[str, str], ...] = ()


def clear_bot_state() -> None:
    """Helper for tests."""
    with _STATE_LOCK:
        _PENDING_CONFIRMS.clear()
        _USER_MODE.clear()


def _save_pending(user_id: int, product_name: str, max_price: Decimal | None = None) -> str:
    token = secrets.token_hex(4)  # 8 chars -> fits easily inside Telegram 64-byte callback_data
    with _STATE_LOCK:
        # Keep memory bounded
        if len(_PENDING_CONFIRMS) > 2000:
            oldest = next(iter(_PENDING_CONFIRMS))
            _PENDING_CONFIRMS.pop(oldest, None)
        _PENDING_CONFIRMS[token] = {
            "user_id": user_id,
            "product_name": product_name.strip()[:255],
            "max_price": max_price,
        }
    return token


def _pop_pending(token: str, user_id: int) -> dict[str, Any] | None:
    with _STATE_LOCK:
        data = _PENDING_CONFIRMS.get(token)
        if data is None or data.get("user_id") != user_id:
            return None
        return _PENDING_CONFIRMS.pop(token, None)


def _get_pending(token: str, user_id: int) -> dict[str, Any] | None:
    with _STATE_LOCK:
        data = _PENDING_CONFIRMS.get(token)
        if data is None or data.get("user_id") != user_id:
            return None
        return dict(data)


def _get_or_create_telegram_user_with_flag(
    db: Session,
    *,
    telegram_user_id: str,
    username: str | None = None,
    display_name: str | None = None,
    referral_code_from_start: str | None = None,
) -> tuple[User, bool]:
    ident = db.execute(
        select(UserIdentity).where(
            UserIdentity.channel_type == "telegram",
            UserIdentity.external_id == str(telegram_user_id),
        )
    ).scalar_one_or_none()
    if ident is not None:
        ident.is_reachable = True
        if username and ident.username != username:
            ident.username = username
        user = db.get(User, ident.user_id)
        if user is not None:
            db.commit()
            return user, False

    user = User(display_name=display_name or username or f"User {telegram_user_id}")
    db.add(user)
    db.flush()

    db.add(
        UserIdentity(
            user_id=user.id,
            channel_type="telegram",
            external_id=str(telegram_user_id),
            username=username,
            is_reachable=True,
        )
    )
    db.commit()
    db.refresh(user)
    if referral_code_from_start:
        register_pending_referral(db, referrer_code=referral_code_from_start, new_user=user)
    return user, True


def get_or_create_telegram_user(
    db: Session,
    *,
    telegram_user_id: str,
    username: str | None = None,
    display_name: str | None = None,
    referral_code_from_start: str | None = None,
) -> User:
    user, _created = _get_or_create_telegram_user_with_flag(
        db,
        telegram_user_id=telegram_user_id,
        username=username,
        display_name=display_name,
        referral_code_from_start=referral_code_from_start,
    )
    return user


def create_wishlist_record(
    db: Session,
    *,
    user_id: int,
    product_name: str,
    max_price: Decimal | None = None,
    min_price: Decimal | None = None,
    min_discount_percent: Decimal | None = None,
    brand: str | None = None,
    category: str | None = None,
    exclude_tokens: list[str] | None = None,
    preferred_platforms: list[str] | None = None,
    attributes: dict[str, str] | None = None,
    strict_attributes: bool = False,
    allow_accessories: bool = False,
    fuzzy_threshold: int = 78,
) -> Wishlist:
    norm = normalize_text(product_name)
    req_tokens = unique_tokens(norm, remove_stopwords=True) or unique_tokens(norm, remove_stopwords=False)
    inferred_attrs = extract_attributes(product_name)
    if attributes:
        for k, v in attributes.items():
            if v is not None and str(v).strip():
                inferred_attrs[k.lower().strip()] = str(v).lower().strip()

    wishlist = Wishlist(
        user_id=user_id,
        product_name=product_name.strip()[:255],
        normalized_name=norm[:255],
        required_tokens=req_tokens,
        exclude_tokens=[normalize_text(t) for t in (exclude_tokens or []) if t.strip()],
        allow_accessories=allow_accessories,
        brand=(brand.lower().strip() if brand else extract_brand(norm)),
        category=(category.lower().strip() if category else infer_category(norm)),
        attributes=inferred_attrs,
        strict_attributes=strict_attributes,
        min_price=min_price.quantize(Decimal("0.01")) if min_price is not None else None,
        max_price=max_price.quantize(Decimal("0.01")) if max_price is not None else None,
        min_discount_percent=(
            min_discount_percent.quantize(Decimal("0.01")) if min_discount_percent is not None else None
        ),
        preferred_platforms=[p.lower().strip() for p in (preferred_platforms or []) if p.strip()],
        currency="INR",
        fuzzy_threshold=fuzzy_threshold,
        is_active=True,
    )
    db.add(wishlist)
    db.commit()
    db.refresh(wishlist)
    return wishlist


def parse_add_command(args_text: str) -> dict[str, object]:
    segments = [s.strip() for s in args_text.split("|") if s.strip()]
    if not segments:
        raise ValueError("Missing product name.")

    result: dict[str, object] = {
        "product_name": segments[0],
        "max_price": None,
        "min_discount_percent": None,
        "exclude_tokens": [],
        "preferred_platforms": [],
    }

    for seg in segments[1:]:
        low = seg.lower()
        if ":" in seg:
            key, val = seg.split(":", 1)
            key = key.strip().lower()
            val = val.strip()
            if key in ("max", "price", "max_price"):
                result["max_price"] = _parse_amount(val)
            elif key in ("discount", "min_discount", "off"):
                result["min_discount_percent"] = _parse_amount(val.replace("%", ""))
            elif key in ("exclude", "excludes", "not"):
                result["exclude_tokens"] = [x.strip() for x in val.split(",") if x.strip()]
            elif key in ("platform", "platforms", "store", "stores"):
                result["preferred_platforms"] = [x.strip().lower() for x in val.split(",") if x.strip()]
            elif key == "brand":
                result["brand"] = val.lower()
        else:
            if re.search(r"%", low):
                result["min_discount_percent"] = _parse_amount(low.replace("%", "").replace("off", ""))
            else:
                result["max_price"] = _parse_amount(seg)

    return result


def extract_natural_wishlist(text: str) -> tuple[str, Decimal | None]:
    """Parse free-text product input like 'iPhone 16 under 45000' -> ('iPhone 16', 45000)."""
    cleaned = text.strip()
    max_price: Decimal | None = None
    m = _NATURAL_PRICE_RE.search(cleaned)
    if m:
        try:
            max_price = _parse_amount(m.group(1))
            cleaned = (cleaned[: m.start()] + " " + cleaned[m.end() :]).strip(" -–—,:|")
        except ValueError:
            pass
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:255], max_price


def _parse_amount(raw: str) -> Decimal:
    cleaned = re.sub(r"[₹,\s]|rs\.?|inr", "", raw, flags=re.IGNORECASE)
    try:
        val = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid number: {raw}") from exc
    if val <= 0:
        raise ValueError("Amount must be greater than 0.")
    return val


def build_main_menu_markup(user: User) -> dict[str, Any]:
    all_label = "🔥 All Unique Deals: ON" if user.receive_all_deals else "🔥 All Unique Deals: OFF"
    pause_label = "▶ Resume Alerts" if user.notifications_paused else "⏸ Pause Alerts"
    return {
        "inline_keyboard": [
            [
                {"text": "➕ Add Wishlist", "callback_data": "menu:add"},
                {"text": "📋 My Wishlists", "callback_data": "menu:list"},
            ],
            [
                {"text": all_label, "callback_data": "menu:toggle_all"},
            ],
            [
                {"text": "🎁 Refer & Earn", "callback_data": "menu:refer"},
                {"text": "🗑 Remove Item", "callback_data": "menu:remove"},
            ],
            [
                {"text": pause_label, "callback_data": "menu:toggle_pause"},
                {"text": "❓ Help", "callback_data": "menu:help"},
            ],
        ]
    }


def _build_referrer_reward_notification(
    db: Session,
    *,
    referred_user_id: int,
    reason: str,
) -> tuple[tuple[str, str], ...]:
    rewarded = activate_referral_if_pending(db, referred_user_id=referred_user_id, reason=reason)
    if not rewarded:
        return ()
    ref, referrer_chat_id = rewarded
    if not referrer_chat_id:
        return ()
    reason_label = "added a wishlist item" if reason == "wishlist" else "enabled All Unique Deals"
    msg = (
        f"<b>Referral Boost Unlocked! 🎉</b>\n\n"
        f"Your friend joined and {reason_label}.\n"
        f"You earned <b>+{ref.bonus_amount}/day</b> extra All Unique Deals for <b>{ref.duration_days} days</b>!"
    )
    return ((referrer_chat_id, msg),)


def _refer_reply(
    db: Session,
    user: User,
    *,
    bot_username: str = "tdfwishlistbot",
    edit_message: bool = False,
) -> BotReply:
    code = ensure_referral_code(db, user)
    deep_link, share_url = build_referral_links(bot_username, code)
    cap_cfg = load_cap_settings(db)
    stats = get_referral_stats_map(db, [user.id]).get(
        user.id,
        {"active_boost": 0, "active_boost_count": 0, "rewarded_count": 0, "pending_count": 0, "nearest_expiry": None},
    )
    base_cap, eff_cap, _src = compute_effective_all_deals_cap(
        user, cap_cfg["global_daily_cap"], int(stats["active_boost"])
    )
    bonus = int(cap_cfg["referral_bonus_per_day"] or 100)
    days = int(cap_cfg["referral_bonus_days"] or 30)

    if eff_cap is None:
        cap_line = "Unlimited"
    elif stats["active_boost"] > 0:
        cap_line = f"{eff_cap}/day ({base_cap} base + {stats['active_boost']} referral boost)"
    else:
        cap_line = f"{eff_cap}/day"

    expiry_line = ""
    if stats["nearest_expiry"] is not None:
        expiry_line = f"\n• Nearest boost expires: <b>{stats['nearest_expiry'].strftime('%d %b %Y')}</b>"

    text = (
        f"<b>🎁 Refer &amp; Earn Extra Deals</b>\n\n"
        f"Share your personal link! When a friend joins and adds a wishlist "
        f"or turns on All Unique Deals, you get <b>+{bonus}/day extra All Unique Deals for {days} days</b>.\n\n"
        f"• All Unique Deals limit: <b>{cap_line}</b>\n"
        f"• Rewarded referrals: <b>{stats['rewarded_count']}</b> ({stats['active_boost_count']} active)\n"
        f"• Pending (not yet activated): <b>{stats['pending_count']}</b>"
        f"{expiry_line}\n\n"
        f"<i>Note: Your personal wishlist matches are never capped!</i>\n\n"
        f"🔗 <code>{html.escape(deep_link)}</code>"
    )
    markup = {
        "inline_keyboard": [
            [{"text": "🚀 Share Referral Link", "url": share_url}],
            [{"text": "⬅ Back to Menu", "callback_data": "menu:home"}],
        ]
    }
    return BotReply(text=text, reply_markup=markup, edit_message=edit_message)


def _welcome_text(user: User, display_name: str | None = None) -> str:
    raw_name = (display_name or user.display_name or "there").strip()
    first_name = html.escape(raw_name.split()[0])
    return (
        f"<b>Welcome to TopDealsFinder Wishlist Bot, {first_name}! 👋</b>\n\n"
        "Stop scrolling dozens of deal channels — tell me what you want and I'll alert you "
        "the moment a matching deal drops from Amazon, Flipkart, Myntra &amp; more!\n\n"
        "<b>How to get started:</b>\n"
        "• Type any product directly (e.g. <code>iPhone 16 under 45000</code> or <code>Samsung SSD 1TB</code>)\n"
        "• Tap <b>➕ Add Wishlist</b> or use <code>/add Product | MaxPrice</code>\n"
        "• Turn on <b>🔥 All Unique Deals</b> to receive every fresh loot deal\n"
        "• Share your link in <b>🎁 Refer &amp; Earn</b> to unlock extra daily deal boosts\n\n"
        "Tap a button below to start! 🎯"
    )


def _menu_text(user: User) -> str:
    all_status = "<b>ON</b> (receiving every unique deal)" if user.receive_all_deals else "<b>OFF</b>"
    alert_status = "<b>Paused</b>" if user.notifications_paused else "<b>Active</b>"
    return (
        "<b>Smart Deal Finder Menu 🎯</b>\n\n"
        f"• Alerts: {alert_status}\n"
        f"• All Unique Deals: {all_status}\n\n"
        "<i>Tip: Just type any product name (e.g. <code>Samsung SSD under 5000</code>) and I'll offer to add it!</i>"
    )


def _format_wishlist_saved(w: Wishlist) -> str:
    lines = [
        "<b>Wishlist Added Successfully! ✅</b>",
        f"ID: <b>#{w.id}</b>",
        f"Product: <b>{html.escape(w.product_name)}</b>",
    ]
    if w.max_price is not None:
        lines.append(f"Max Price: ₹{w.max_price:,.0f}")
    if w.min_discount_percent is not None:
        lines.append(f"Min Discount: {w.min_discount_percent:.0f}%")
    if w.preferred_platforms:
        lines.append(f"Platforms: {', '.join(w.preferred_platforms)}")
    if w.exclude_tokens:
        lines.append(f"Excludes: {', '.join(w.exclude_tokens)}")
    lines.append("\nWe'll notify you as soon as a matching deal drops!")
    return "\n".join(lines)


def _confirm_prompt_reply(user_id: int, product_name: str, max_price: Decimal | None) -> BotReply:
    token = _save_pending(user_id, product_name, max_price)
    price_line = f"\nMax Price: <b>₹{max_price:,.0f}</b>" if max_price is not None else ""
    text = (
        f"Do you want to add <b>{html.escape(product_name)}</b> to your wishlist?{price_line}"
    )
    markup = {
        "inline_keyboard": [
            [
                {"text": "✅ Yes, Add It", "callback_data": f"cf:yes:{token}"},
                {"text": "💰 Set Max Price", "callback_data": f"cf:price:{token}"},
            ],
            [{"text": "❌ Cancel", "callback_data": f"cf:no:{token}"}],
        ]
    }
    return BotReply(text=text, reply_markup=markup)


def _remove_menu_reply(db: Session, user: User) -> BotReply:
    wishlists = list(
        db.execute(
            select(Wishlist)
            .where(Wishlist.user_id == user.id, Wishlist.is_active.is_(True))
            .order_by(Wishlist.id.asc())
            .limit(15)
        )
        .scalars()
        .all()
    )
    if not wishlists:
        return BotReply(
            text="Your wishlist is empty — nothing to remove.",
            reply_markup=build_main_menu_markup(user),
            edit_message=True,
        )
    rows = [
        [{"text": f"🗑 #{w.id} {w.product_name[:32]}", "callback_data": f"rm:{w.id}"}]
        for w in wishlists
    ]
    rows.append([{"text": "⬅ Back to Menu", "callback_data": "menu:home"}])
    return BotReply(
        text="Tap an item below to remove it from your wishlist:",
        reply_markup={"inline_keyboard": rows},
        edit_message=True,
    )


def handle_wishlist_bot_message(
    db: Session,
    *,
    telegram_user_id: str,
    username: str | None,
    display_name: str | None,
    text: str,
    bot_username: str = "tdfwishlistbot",
) -> BotReply:
    """Process slash commands, follow-up prompts, OR smart free-text wishlist inputs."""
    stripped = (text or "").strip()
    start_ref_code: str | None = None
    if stripped.startswith("/"):
        p0 = stripped.split(maxsplit=1)
        if p0[0].split("@")[0].lower() == "/start" and len(p0) > 1:
            start_ref_code = extract_referral_code_from_start(p0[1])

    user, is_new_user = _get_or_create_telegram_user_with_flag(
        db,
        telegram_user_id=telegram_user_id,
        username=username,
        display_name=display_name,
        referral_code_from_start=start_ref_code,
    )

    if not stripped:
        return BotReply(text=_menu_text(user), reply_markup=build_main_menu_markup(user))

    # Handle slash commands (always clear any pending conversational mode)
    if stripped.startswith("/"):
        with _STATE_LOCK:
            _USER_MODE.pop(user.id, None)
        parts = stripped.split(maxsplit=1)
        cmd = parts[0].split("@")[0].lower()
        args = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/start" and is_new_user:
            return BotReply(
                text=_welcome_text(user, display_name),
                reply_markup=build_main_menu_markup(user),
            )

        if cmd in ("/start", "/menu"):
            return BotReply(text=_menu_text(user), reply_markup=build_main_menu_markup(user))

        if cmd in ("/refer", "/referral", "/invite"):
            return _refer_reply(db, user, bot_username=bot_username)

        if cmd == "/help":
            return BotReply(text=_help_text(), reply_markup=build_main_menu_markup(user))

        if cmd == "/alldeals":
            user.receive_all_deals = not user.receive_all_deals
            db.commit()
            side: tuple[tuple[str, str], ...] = ()
            if user.receive_all_deals:
                side = _build_referrer_reward_notification(
                    db, referred_user_id=user.id, reason="all_unique_deals"
                )
            state_txt = "ON 🔥 — you'll receive every unique deal!" if user.receive_all_deals else "OFF — you'll only receive wishlist matches."
            return BotReply(
                text=f"<b>All Unique Deals Mode is now {state_txt}</b>",
                reply_markup=build_main_menu_markup(user),
                side_notifications=side,
            )

        if cmd == "/add":
            if not args:
                with _STATE_LOCK:
                    _USER_MODE[user.id] = {"mode": "await_product"}
                return BotReply(
                    text=(
                        "Send the product name you want to track:\n"
                        "• <code>Samsung SSD 1TB</code>\n"
                        "• <code>iPhone 16 under 45000</code>\n"
                        "• <code>Royal Enfield gloves | discount: 30</code>"
                    )
                )
            try:
                parsed = parse_add_command(args)
            except ValueError as exc:
                return BotReply(
                    text=f"Could not parse wishlist: {exc}\nExample: <code>/add Samsung SSD 1TB | 5000</code>",
                    reply_markup=build_main_menu_markup(user),
                )
            w = create_wishlist_record(
                db,
                user_id=user.id,
                product_name=str(parsed["product_name"]),
                max_price=parsed.get("max_price"),  # type: ignore[arg-type]
                min_discount_percent=parsed.get("min_discount_percent"),  # type: ignore[arg-type]
                brand=parsed.get("brand"),  # type: ignore[arg-type]
                exclude_tokens=parsed.get("exclude_tokens"),  # type: ignore[arg-type]
                preferred_platforms=parsed.get("preferred_platforms"),  # type: ignore[arg-type]
            )
            side = _build_referrer_reward_notification(db, referred_user_id=user.id, reason="wishlist")
            return BotReply(
                text=_format_wishlist_saved(w),
                reply_markup=build_main_menu_markup(user),
                side_notifications=side,
            )

        if cmd in ("/list", "/mywishlist"):
            wishlists = db.execute(
                select(Wishlist)
                .where(Wishlist.user_id == user.id, Wishlist.is_active.is_(True))
                .order_by(Wishlist.id.asc())
            ).scalars().all()
            return BotReply(text=summarize_user_wishlists(wishlists), reply_markup=build_main_menu_markup(user))

        if cmd in ("/remove", "/delete"):
            if not args:
                return _remove_menu_reply(db, user)
            if not args.isdigit():
                return BotReply(text="Usage: <code>/remove &lt;wishlist_id&gt;</code>", reply_markup=build_main_menu_markup(user))
            wid = int(args)
            w = db.execute(select(Wishlist).where(Wishlist.id == wid, Wishlist.user_id == user.id)).scalar_one_or_none()
            if w is None:
                return BotReply(text=f"Wishlist #{wid} not found.", reply_markup=build_main_menu_markup(user))
            w.is_active = False
            db.commit()
            return BotReply(
                text=f"Removed wishlist <b>#{wid}</b> ({html.escape(w.product_name)}).",
                reply_markup=build_main_menu_markup(user),
            )

        if cmd == "/pause":
            user.notifications_paused = True
            db.commit()
            return BotReply(text="Notifications paused. Tap Resume or send /resume anytime.", reply_markup=build_main_menu_markup(user))

        if cmd == "/resume":
            user.notifications_paused = False
            db.commit()
            return BotReply(text="Notifications resumed! You'll get matched deals again.", reply_markup=build_main_menu_markup(user))

        return BotReply(text=_menu_text(user), reply_markup=build_main_menu_markup(user))

    # Conversational follow-up state (e.g. user tapped "Set Max Price" or "Add Wishlist")
    with _STATE_LOCK:
        mode_info = _USER_MODE.get(user.id)

    if mode_info and mode_info.get("mode") == "await_price":
        try:
            max_price = _parse_amount(stripped)
        except ValueError:
            return BotReply(text="Please enter a valid price number (e.g. <code>5000</code>), or tap Cancel.")
        with _STATE_LOCK:
            _USER_MODE.pop(user.id, None)
        w = create_wishlist_record(
            db,
            user_id=user.id,
            product_name=str(mode_info["product_name"]),
            max_price=max_price,
        )
        side = _build_referrer_reward_notification(db, referred_user_id=user.id, reason="wishlist")
        return BotReply(
            text=_format_wishlist_saved(w),
            reply_markup=build_main_menu_markup(user),
            side_notifications=side,
        )

    if mode_info and mode_info.get("mode") == "await_product":
        with _STATE_LOCK:
            _USER_MODE.pop(user.id, None)
        prod, inferred_price = extract_natural_wishlist(stripped)
        if len(prod) < 2:
            return BotReply(text="Please enter a valid product name (at least 2 characters).")
        return _confirm_prompt_reply(user.id, prod, inferred_price)

    # Smart default: user typed a product without any command -> ASK before adding!
    if "|" in stripped:
        try:
            parsed = parse_add_command(stripped)
            prod = str(parsed["product_name"])
            price = parsed.get("max_price")  # type: ignore[assignment]
            return _confirm_prompt_reply(user.id, prod, price if isinstance(price, Decimal) else None)
        except ValueError:
            pass

    prod, inferred_price = extract_natural_wishlist(stripped)
    if len(prod) >= 2:
        return _confirm_prompt_reply(user.id, prod, inferred_price)

    return BotReply(text=_menu_text(user), reply_markup=build_main_menu_markup(user))


def handle_wishlist_callback(
    db: Session,
    *,
    telegram_user_id: str,
    username: str | None,
    display_name: str | None,
    data: str,
    bot_username: str = "tdfwishlistbot",
) -> BotReply:
    """Handle inline keyboard button clicks from the Wishlist Bot menu and confirm prompts."""
    user = get_or_create_telegram_user(
        db,
        telegram_user_id=telegram_user_id,
        username=username,
        display_name=display_name,
    )

    if data == "menu:home":
        return BotReply(text=_menu_text(user), reply_markup=build_main_menu_markup(user), edit_message=True)

    if data == "menu:add":
        with _STATE_LOCK:
            _USER_MODE[user.id] = {"mode": "await_product"}
        return BotReply(
            text=(
                "<b>Send the product name you want to track:</b>\n"
                "Examples:\n"
                "• <code>Samsung SSD 1TB</code>\n"
                "• <code>iPhone 16 under 45000</code>\n"
                "• <code>coffee</code>"
            ),
            reply_markup={"inline_keyboard": [[{"text": "⬅ Back to Menu", "callback_data": "menu:home"}]]},
            toast="Type product name",
        )

    if data == "menu:list":
        wishlists = db.execute(
            select(Wishlist)
            .where(Wishlist.user_id == user.id, Wishlist.is_active.is_(True))
            .order_by(Wishlist.id.asc())
        ).scalars().all()
        return BotReply(
            text=summarize_user_wishlists(wishlists),
            reply_markup=build_main_menu_markup(user),
            edit_message=True,
        )

    if data == "menu:refer":
        return _refer_reply(db, user, bot_username=bot_username, edit_message=True)

    if data == "menu:toggle_all":
        user.receive_all_deals = not user.receive_all_deals
        db.commit()
        side: tuple[tuple[str, str], ...] = ()
        if user.receive_all_deals:
            side = _build_referrer_reward_notification(
                db, referred_user_id=user.id, reason="all_unique_deals"
            )
        toast = "All Unique Deals ON 🔥" if user.receive_all_deals else "All Unique Deals OFF"
        return BotReply(
            text=_menu_text(user),
            reply_markup=build_main_menu_markup(user),
            edit_message=True,
            toast=toast,
            side_notifications=side,
        )

    if data == "menu:toggle_pause":
        user.notifications_paused = not user.notifications_paused
        db.commit()
        toast = "Alerts paused" if user.notifications_paused else "Alerts resumed"
        return BotReply(
            text=_menu_text(user),
            reply_markup=build_main_menu_markup(user),
            edit_message=True,
            toast=toast,
        )

    if data == "menu:remove":
        return _remove_menu_reply(db, user)

    if data == "menu:help":
        return BotReply(
            text=_help_text(),
            reply_markup=build_main_menu_markup(user),
            edit_message=True,
        )

    if data.startswith("rm:"):
        wid_str = data.split(":", 1)[1]
        if wid_str.isdigit():
            w = db.execute(
                select(Wishlist).where(Wishlist.id == int(wid_str), Wishlist.user_id == user.id)
            ).scalar_one_or_none()
            if w is not None:
                w.is_active = False
                db.commit()
                return BotReply(
                    text=f"Removed <b>#{w.id} {html.escape(w.product_name)}</b>.\n\n" + _menu_text(user),
                    reply_markup=build_main_menu_markup(user),
                    edit_message=True,
                    toast="Wishlist removed",
                )
        return BotReply(text="Item not found.", reply_markup=build_main_menu_markup(user), edit_message=True)

    if data.startswith("cf:yes:"):
        token = data.split(":", 2)[2]
        pending = _pop_pending(token, user.id)
        if pending is None:
            return BotReply(text="This prompt expired — send the product name again.", edit_message=True, toast="Expired")
        w = create_wishlist_record(
            db,
            user_id=user.id,
            product_name=str(pending["product_name"]),
            max_price=pending.get("max_price"),
        )
        side = _build_referrer_reward_notification(db, referred_user_id=user.id, reason="wishlist")
        return BotReply(
            text=_format_wishlist_saved(w),
            reply_markup=build_main_menu_markup(user),
            edit_message=True,
            toast="Added to wishlist ✅",
            side_notifications=side,
        )

    if data.startswith("cf:price:"):
        token = data.split(":", 2)[2]
        pending = _get_pending(token, user.id)
        if pending is None:
            return BotReply(text="This prompt expired — send the product name again.", edit_message=True, toast="Expired")
        with _STATE_LOCK:
            _USER_MODE[user.id] = {"mode": "await_price", "product_name": pending["product_name"]}
        return BotReply(
            text=f"Enter maximum price (in ₹) for <b>{html.escape(str(pending['product_name']))}</b>:\n(e.g. <code>5000</code>)",
            reply_markup={"inline_keyboard": [[{"text": "Skip (Any Price)", "callback_data": f"cf:yes:{token}"}], [{"text": "❌ Cancel", "callback_data": f"cf:no:{token}"}]]},
            toast="Enter max price",
        )

    if data.startswith("cf:no:"):
        token = data.split(":", 2)[2]
        _pop_pending(token, user.id)
        with _STATE_LOCK:
            _USER_MODE.pop(user.id, None)
        return BotReply(text="Cancelled. Tap a button or send any product name anytime.", reply_markup=build_main_menu_markup(user), edit_message=True, toast="Cancelled")

    return BotReply(text=_menu_text(user), reply_markup=build_main_menu_markup(user))


# Backwards-compatible wrapper used by existing callers
def handle_wishlist_bot_command(
    db: Session,
    *,
    telegram_user_id: str,
    username: str | None,
    display_name: str | None,
    text: str,
) -> str:
    return handle_wishlist_bot_message(
        db,
        telegram_user_id=telegram_user_id,
        username=username,
        display_name=display_name,
        text=text,
    ).text


def _help_text() -> str:
    return (
        "<b>How to use Smart Deal Finder 🎯</b>\n\n"
        "• <b>Smart Add:</b> Just type any product name like <code>Samsung SSD 1TB</code> or <code>iPhone 16 under 45000</code> — I'll ask to confirm!\n"
        "• <b>Power Add:</b> <code>/add Product | 5000 | platform: amazon, flipkart | exclude: case</code>\n"
        "• <b>All Unique Deals:</b> Turn ON from <code>/menu</code> or send <code>/alldeals</code> to receive every unique deal.\n"
        "• <b>Manage:</b> <code>/menu</code>, <code>/list</code>, <code>/remove</code>, <code>/pause</code>, <code>/resume</code>"
    )


async def send_wishlist_reply(
    settings: Settings,
    chat_id: str,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
    message_id_to_edit: int | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> bool:
    if not settings.wishlist_bot_token:
        return False

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=10.0)
    base = f"https://api.telegram.org/bot{settings.wishlist_bot_token}"
    try:
        if message_id_to_edit is not None:
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "message_id": message_id_to_edit,
                "text": text,
                "parse_mode": "HTML",
            }
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup
            resp = await client.post(f"{base}/editMessageText", json=payload)
            if resp.status_code == 200:
                return True
        payload_send: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if reply_markup is not None:
            payload_send["reply_markup"] = reply_markup
        resp = await client.post(f"{base}/sendMessage", json=payload_send)
        return resp.status_code == 200
    except httpx.HTTPError as exc:
        logger.warning("Failed to send Wishlist Bot reply: %s", exc)
        return False
    finally:
        if owns_client:
            await client.aclose()


async def answer_callback_query(
    settings: Settings,
    callback_query_id: str,
    text: str | None = None,
) -> None:
    if not settings.wishlist_bot_token or not callback_query_id:
        return
    url = f"https://api.telegram.org/bot{settings.wishlist_bot_token}/answerCallbackQuery"
    payload: dict[str, Any] = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text[:180]
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(url, json=payload)
    except httpx.HTTPError:
        pass


async def register_wishlist_bot_commands(settings: Settings) -> bool:
    """Register Telegram native '/' menu button commands for @tdfwishlistbot."""
    if not settings.wishlist_bot_token:
        return False
    url = f"https://api.telegram.org/bot{settings.wishlist_bot_token}/setMyCommands"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json={"commands": WISHLIST_BOT_COMMANDS})
            return resp.status_code == 200
    except httpx.HTTPError:
        return False
