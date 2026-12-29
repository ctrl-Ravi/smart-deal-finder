from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import AppSetting, Referral, User, UserIdentity

CAP_SETTINGS_KEY = "cap_settings"
DEFAULT_CAP_SETTINGS: dict[str, int | None] = {
    "global_daily_cap": None,
    "referral_bonus_per_day": 100,
    "referral_bonus_days": 30,
}


def load_cap_settings(db: Session) -> dict[str, int | None]:
    """Load global All Unique Deals daily cap and referral boost settings."""
    setting = db.get(AppSetting, CAP_SETTINGS_KEY)
    raw = setting.value if (setting is not None and isinstance(setting.value, dict)) else {}
    raw_cap = raw.get("global_daily_cap")
    global_cap = int(raw_cap) if (raw_cap is not None and int(raw_cap) > 0) else None
    bonus_per_day = int(raw.get("referral_bonus_per_day") or 100)
    bonus_days = int(raw.get("referral_bonus_days") or 30)
    return {
        "global_daily_cap": global_cap,
        "referral_bonus_per_day": max(1, bonus_per_day),
        "referral_bonus_days": max(1, bonus_days),
    }


def save_cap_settings(
    db: Session,
    *,
    global_daily_cap: int | None,
    referral_bonus_per_day: int,
    referral_bonus_days: int,
    reset_user_overrides: bool = False,
) -> dict[str, Any]:
    """Persist global cap & referral settings. Never clears earned Referral rows."""
    payload: dict[str, int | None] = {
        "global_daily_cap": int(global_daily_cap) if global_daily_cap is not None else None,
        "referral_bonus_per_day": max(1, int(referral_bonus_per_day)),
        "referral_bonus_days": max(1, int(referral_bonus_days)),
    }
    setting = db.get(AppSetting, CAP_SETTINGS_KEY)
    if setting is None:
        db.add(AppSetting(key=CAP_SETTINGS_KEY, value=payload))
    else:
        setting.value = payload

    overrides_reset = 0
    if reset_user_overrides:
        res = db.execute(
            update(User)
            .where(
                (User.daily_alert_limit.is_not(None)) | (User.cap_unlimited_override.is_(True))
            )
            .values(daily_alert_limit=None, cap_unlimited_override=False)
        )
        overrides_reset = int(res.rowcount or 0)

    db.commit()
    return {**payload, "overrides_reset_count": overrides_reset}


def ensure_referral_code(db: Session, user: User) -> str:
    """Ensure user has a unique uppercase referral code persisted in DB."""
    if user.referral_code:
        return user.referral_code
    for _ in range(8):
        candidate = secrets.token_hex(4).upper()
        exists = db.execute(
            select(User.id).where(User.referral_code == candidate)
        ).scalar_one_or_none()
        if exists is None:
            user.referral_code = candidate
            db.commit()
            db.refresh(user)
            return candidate
    fallback = f"U{user.id}{secrets.token_hex(2).upper()}"
    user.referral_code = fallback
    db.commit()
    db.refresh(user)
    return fallback


def build_referral_links(bot_username: str, code: str) -> tuple[str, str]:
    """Return (direct_deep_link, telegram_share_url)."""
    uname = (bot_username or "tdfwishlistbot").lstrip("@")
    deep_link = f"https://t.me/{uname}?start=ref_{code}"
    share_msg = (
        "Track Amazon, Flipkart & Myntra loot deals automatically on Smart Deal Finder! "
        "Join with my link and activate your wishlist or All Unique Deals:"
    )
    share_url = f"https://t.me/share/url?url={quote(deep_link, safe='')}&text={quote(share_msg, safe='')}"
    return deep_link, share_url


def extract_referral_code_from_start(args: str) -> str | None:
    cleaned = (args or "").strip()
    if cleaned.lower().startswith("ref_"):
        code = cleaned[4:].strip().upper()
        if 4 <= len(code) <= 24 and code.isalnum():
            return code
    return None


def register_pending_referral(
    db: Session,
    *,
    referrer_code: str,
    new_user: User,
) -> Referral | None:
    """Link a brand-new user to a referrer in pending status (rewarded only after activation)."""
    code = referrer_code.strip().upper()
    if not code:
        return None
    referrer = db.execute(
        select(User).where(User.referral_code == code)
    ).scalar_one_or_none()
    if referrer is None or referrer.id == new_user.id:
        return None

    already = db.execute(
        select(Referral.id).where(Referral.referred_user_id == new_user.id)
    ).scalar_one_or_none()
    if already is not None:
        return None

    cap_cfg = load_cap_settings(db)
    ref = Referral(
        referrer_id=referrer.id,
        referred_user_id=new_user.id,
        status="pending",
        bonus_amount=int(cap_cfg["referral_bonus_per_day"] or 100),
        duration_days=int(cap_cfg["referral_bonus_days"] or 30),
    )
    db.add(ref)
    db.commit()
    db.refresh(ref)
    return ref


def activate_referral_if_pending(
    db: Session,
    *,
    referred_user_id: int,
    reason: str,
) -> tuple[Referral, str | None] | None:
    """
    Atomically award a pending referral when the referred friend adds a wishlist
    or enables All Unique Deals. Returns (rewarded_referral, referrer_telegram_chat_id).
    """
    ref = db.execute(
        select(Referral).where(
            Referral.referred_user_id == referred_user_id,
            Referral.status == "pending",
        )
    ).scalar_one_or_none()
    if ref is None:
        return None

    cap_cfg = load_cap_settings(db)
    now = utcnow()
    bonus = int(cap_cfg["referral_bonus_per_day"] or 100)
    days = int(cap_cfg["referral_bonus_days"] or 30)
    expires_at = now + timedelta(days=days)

    res = db.execute(
        update(Referral)
        .where(Referral.id == ref.id, Referral.status == "pending")
        .values(
            status="rewarded",
            bonus_amount=bonus,
            duration_days=days,
            activation_reason=reason,
            awarded_at=now,
            expires_at=expires_at,
        )
    )
    if (res.rowcount or 0) == 0:
        return None

    db.commit()
    db.refresh(ref)

    ident = db.execute(
        select(UserIdentity).where(
            UserIdentity.user_id == ref.referrer_id,
            UserIdentity.channel_type == "telegram",
            UserIdentity.is_reachable.is_(True),
        )
    ).scalar_one_or_none()
    return ref, (ident.external_id if ident else None)


def get_active_referral_boost_map(
    db: Session,
    user_ids: list[int],
    now: datetime | None = None,
) -> dict[int, int]:
    """Return {user_id: total_active_bonus_per_day} via one grouped query."""
    if not user_ids:
        return {}
    ts = now or utcnow()
    rows = db.execute(
        select(Referral.referrer_id, func.coalesce(func.sum(Referral.bonus_amount), 0))
        .where(
            Referral.referrer_id.in_(user_ids),
            Referral.status == "rewarded",
            Referral.expires_at.is_not(None),
            Referral.expires_at > ts,
        )
        .group_by(Referral.referrer_id)
    ).all()
    return {int(uid): int(total) for uid, total in rows}


def get_referral_stats_map(
    db: Session,
    user_ids: list[int],
    now: datetime | None = None,
) -> dict[int, dict[str, Any]]:
    """Return grouped referral stats for admin / bot views without N+1 queries."""
    if not user_ids:
        return {}
    ts = now or utcnow()
    rows = db.execute(
        select(Referral).where(Referral.referrer_id.in_(user_ids))
    ).scalars().all()
    out: dict[int, dict[str, Any]] = {}
    for uid in user_ids:
        out[uid] = {
            "active_boost": 0,
            "active_boost_count": 0,
            "rewarded_count": 0,
            "pending_count": 0,
            "nearest_expiry": None,
        }
    for r in rows:
        bucket = out.setdefault(
            r.referrer_id,
            {
                "active_boost": 0,
                "active_boost_count": 0,
                "rewarded_count": 0,
                "pending_count": 0,
                "nearest_expiry": None,
            },
        )
        if r.status == "pending":
            bucket["pending_count"] += 1
        elif r.status == "rewarded":
            bucket["rewarded_count"] += 1
            if r.expires_at is not None:
                exp = r.expires_at
                # SQLite may return naive datetimes in tests
                ts_cmp = ts.replace(tzinfo=None) if exp.tzinfo is None and ts.tzinfo is not None else ts
                if exp > ts_cmp:
                    bucket["active_boost"] += int(r.bonus_amount)
                    bucket["active_boost_count"] += 1
                    cur_min = bucket["nearest_expiry"]
                    if cur_min is None or exp < cur_min:
                        bucket["nearest_expiry"] = exp
    return out


def compute_effective_all_deals_cap(
    user: User,
    global_daily_cap: int | None,
    active_boost: int,
) -> tuple[int | None, int | None, str]:
    """
    Returns (base_cap, effective_cap, source) for All Unique Deals only.
    source is one of: 'unlimited_override' | 'custom' | 'global' | 'global_unlimited'.
    """
    if user.cap_unlimited_override:
        return None, None, "unlimited_override"
    if user.daily_alert_limit is not None:
        base = int(user.daily_alert_limit)
        return base, base + max(0, active_boost), "custom"
    if global_daily_cap is None:
        return None, None, "global_unlimited"
    base = int(global_daily_cap)
    return base, base + max(0, active_boost), "global"
