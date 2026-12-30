from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Lock

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.base import utcnow
from app.db.models import Deal
from app.services.parser import ParsedDeal


class MemoryDedupCache:
    """
    Bounded LRU cache for microsecond burst duplicate & same-second race rejection
    (zero Redis needed!). Tracks raw hashes, recent dedup_keys, and photo-claimed keys.
    """

    def __init__(self, max_size: int = 500) -> None:
        self._max_size = max(50, max_size)
        self._raw_hashes: OrderedDict[str, datetime] = OrderedDict()
        self._dedup_keys: OrderedDict[str, tuple[datetime, Decimal | None, bool]] = OrderedDict()
        self._photo_keys: OrderedDict[str, datetime] = OrderedDict()
        self._lock = Lock()

    def _evict(self, od: OrderedDict) -> None:
        while len(od) > self._max_size:
            od.popitem(last=False)

    def seen_raw_hash(self, raw_hash: str, ttl_minutes: int) -> bool:
        cutoff = utcnow() - timedelta(minutes=ttl_minutes)
        with self._lock:
            ts = self._raw_hashes.get(raw_hash)
            if ts is not None and ts >= cutoff:
                self._raw_hashes.move_to_end(raw_hash)
                return True
            return False

    def remember_raw_hash(self, raw_hash: str) -> None:
        with self._lock:
            self._raw_hashes[raw_hash] = utcnow()
            self._raw_hashes.move_to_end(raw_hash)
            self._evict(self._raw_hashes)

    def try_claim_photo(self, key: str, ttl_hours: int) -> bool:
        """Atomically claim photo delivery rights for a dedup_key (prevents 2 simultaneous photo alerts)."""
        now = utcnow()
        cutoff = now - timedelta(hours=ttl_hours)
        with self._lock:
            ts = self._photo_keys.get(key)
            if ts is not None and ts >= cutoff:
                return False
            self._photo_keys[key] = now
            self._photo_keys.move_to_end(key)
            self._evict(self._photo_keys)
            return True

    def clear(self) -> None:
        with self._lock:
            self._raw_hashes.clear()
            self._dedup_keys.clear()
            self._photo_keys.clear()


@dataclass(frozen=True)
class DedupResult:
    is_duplicate: bool
    is_price_drop: bool
    duplicate_of_id: int | None
    reason: str


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def check_raw_message_idempotency(
    db: Session,
    source_chat_id: str | None,
    source_message_id: str | None,
) -> Deal | None:
    """Layer 1: exact Telegram (chat_id, message_id) retry idempotency."""
    if not source_chat_id or not source_message_id:
        return None
    stmt = select(Deal).where(
        Deal.source_chat_id == source_chat_id,
        Deal.source_message_id == source_message_id,
    )
    return db.execute(stmt).scalar_one_or_none()


def evaluate_deal_dedup(
    db: Session,
    parsed: ParsedDeal,
    settings: Settings,
    memory_cache: MemoryDedupCache | None = None,
) -> DedupResult:
    """
    Layer 2: raw content hash within short window (catches identical forwards).
    Layer 3: semantic dedup_key within TTL window with price-drop bypass.
    """
    now = utcnow()

    # Layer 2 — identical raw text forwarded twice within short window
    raw_cutoff = now - timedelta(minutes=settings.raw_hash_window_minutes)
    recent_raw = db.execute(
        select(Deal)
        .where(Deal.raw_hash == parsed.raw_hash, Deal.created_at >= raw_cutoff)
        .order_by(Deal.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()

    if recent_raw is not None:
        if memory_cache is not None:
            memory_cache.remember_raw_hash(parsed.raw_hash)
        return DedupResult(
            is_duplicate=True,
            is_price_drop=False,
            duplicate_of_id=recent_raw.id,
            reason=f"raw_hash_duplicate_of:{recent_raw.id}",
        )

    # Layer 3 — cross-channel semantic dedup with price-drop allowance
    dedup_cutoff = now - timedelta(hours=settings.dedup_window_hours)
    recent_same_product = db.execute(
        select(Deal)
        .where(Deal.dedup_key == parsed.dedup_key, Deal.created_at >= dedup_cutoff)
        .order_by(Deal.created_at.desc())
    ).scalars().all()

    # Layer 3b — fallback exact normalized_title match (catches identical posts wrapped in
    # different affiliate shorteners like myntr.in vs pwap.in!)
    clean_norm = (parsed.normalized_title or "").strip(" .,:;!?-–—|")
    if not recent_same_product and clean_norm and len(clean_norm) >= 8:
        recent_same_product = db.execute(
            select(Deal)
            .where(
                Deal.normalized_title.in_([parsed.normalized_title, clean_norm]),
                Deal.created_at >= dedup_cutoff,
            )
            .order_by(Deal.created_at.desc())
        ).scalars().all()

    # Layer 3c — fuzzy cross-channel duplicate check (catches slight wording differences
    # on the same platform/price while protecting numeric variants like 75" vs 40"!)
    if not recent_same_product and clean_norm and len(clean_norm) >= 12:
        import re as _re
        from rapidfuzz import fuzz as _fuzz

        plat_filter = (
            Deal.merchant_platform == parsed.merchant_platform
            if parsed.merchant_platform
            else Deal.merchant_platform.is_(None)
        )
        candidates = db.execute(
            select(Deal)
            .where(plat_filter, Deal.created_at >= dedup_cutoff)
            .order_by(Deal.created_at.desc())
            .limit(120)
        ).scalars().all()
        cur_nums = set(_re.findall(r"\d+", clean_norm))
        for cand in candidates:
            cand_norm = (cand.normalized_title or "").strip(" .,:;!?-–—|")
            if not cand_norm or len(cand_norm) < 12:
                continue
            cand_nums = set(_re.findall(r"\d+", cand_norm))
            # Never merge products with different key numbers (e.g. 75" vs 40", 128gb vs 256gb, 2kg vs 5kg)
            if cur_nums != cand_nums:
                continue
            # Also require compatible price if both have prices (within 2%)
            if parsed.price is not None and cand.price is not None and cand.price > 0:
                if abs(parsed.price - cand.price) / cand.price > Decimal("0.02"):
                    continue
            if _fuzz.token_set_ratio(clean_norm, cand_norm) >= 92:
                recent_same_product = [cand]
                break

    if not recent_same_product:
        return DedupResult(
            is_duplicate=False,
            is_price_drop=False,
            duplicate_of_id=None,
            reason="unique",
        )

    # Determine lowest previously seen price for this product within the window
    priced_prev = [d for d in recent_same_product if d.price is not None]
    latest_prev = recent_same_product[0]

    if parsed.price is not None and priced_prev:
        lowest_prev = min(priced_prev, key=lambda d: d.price)  # type: ignore[arg-type,return-value]
        assert lowest_prev.price is not None
        delta = lowest_prev.price - parsed.price
        pct_drop = (delta / lowest_prev.price) * Decimal("100") if lowest_prev.price > 0 else Decimal("0")

        min_delta = Decimal(str(settings.price_drop_min_delta))
        min_pct = Decimal(str(settings.price_drop_min_percent))

        if delta > 0 and (delta >= min_delta or pct_drop >= min_pct):
            return DedupResult(
                is_duplicate=False,
                is_price_drop=True,
                duplicate_of_id=lowest_prev.id,
                reason=f"price_drop_from:{lowest_prev.price}_to:{parsed.price}",
            )

        return DedupResult(
            is_duplicate=True,
            is_price_drop=False,
            duplicate_of_id=lowest_prev.id,
            reason=f"semantic_duplicate_of:{lowest_prev.id}_price:{parsed.price}>={lowest_prev.price}",
        )

    # Neither or only one has price: treat same dedup_key inside window as duplicate
    return DedupResult(
        is_duplicate=True,
        is_price_drop=False,
        duplicate_of_id=latest_prev.id,
        reason=f"semantic_duplicate_of:{latest_prev.id}",
    )
