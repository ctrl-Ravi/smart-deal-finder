from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.base import utcnow
from app.db.models import Deal
from app.services.dedup import MemoryDedupCache, evaluate_deal_dedup
from app.services.parser import parse_deal_message


def _persist_parsed(db: Session, text: str, **overrides) -> Deal:
    p = parse_deal_message(text)
    d = Deal(
        raw_text=p.raw_text,
        raw_hash=p.raw_hash,
        product_name=p.product_name,
        normalized_title=p.normalized_title,
        brand=p.brand,
        model_key=p.model_key,
        category=p.category,
        attributes=p.attributes,
        price=p.price,
        original_price=p.original_price,
        discount_percent=p.discount_percent,
        merchant_platform=p.merchant_platform,
        raw_url=p.raw_url,
        canonical_url=p.canonical_url,
        external_product_id=p.external_product_id,
        dedup_key=p.dedup_key,
        is_expired=p.is_expired,
        created_at=overrides.get("created_at", utcnow()),
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


def test_memory_cache_bounded_lru():
    cache = MemoryDedupCache(max_size=50)
    for i in range(60):
        cache.remember_raw_hash(f"h{i}")
    assert cache.seen_raw_hash("h0", ttl_minutes=60) is False
    assert cache.seen_raw_hash("h59", ttl_minutes=60) is True


def test_tiny_price_difference_still_treated_as_duplicate(db_session: Session, test_settings: Settings):
    _persist_parsed(
        db_session,
        "Samsung 990 EVO SSD 1TB ₹4,299\nhttps://www.amazon.in/dp/B0CR7Z1234?tag=a-21",
    )
    # Only ₹10 cheaper (< ₹50 delta and < 2%) -> duplicate!
    parsed = parse_deal_message("Samsung 990 EVO 1TB SSD ₹4,289\nhttps://www.amazon.in/dp/B0CR7Z1234?tag=b-21")
    res = evaluate_deal_dedup(db_session, parsed, test_settings)
    assert res.is_duplicate is True
    assert res.is_price_drop is False


def test_same_product_allowed_after_dedup_window_expires(db_session: Session, test_settings: Settings):
    old_time = utcnow() - timedelta(hours=test_settings.dedup_window_hours + 2)
    _persist_parsed(
        db_session,
        "Samsung 990 EVO SSD 1TB ₹4,299\nhttps://www.amazon.in/dp/B0CR7Z1234",
        created_at=old_time,
    )
    parsed = parse_deal_message("Samsung 990 EVO SSD 1TB ₹4,299\nhttps://www.amazon.in/dp/B0CR7Z1234")
    res = evaluate_deal_dedup(db_session, parsed, test_settings)
    assert res.is_duplicate is False
    assert res.is_price_drop is False


def test_myntra_myntr_in_and_pwap_in_wrappers_deduplicate(db_session: Session, test_settings: Settings):
    msg1 = (
        "Myntra | Sweatshirts under 599- https://myntr.it/59Rla2O\n"
        "Winter wear under 799- https://myntr.in/aqKQRl\n"
        "Shirts under 349- https://myntr.in/CzJmuB"
    )
    msg2 = (
        "Myntra | Sweatshirts under 599- https://pwap.in/CTFOl6\n"
        "Winter wear under 799- https://pwap.in/riDPlO\n"
        "Shirts under 349- https://pwap.in/odbTja\n"
        "+ Flat 3% PW Cashback"
    )
    _persist_parsed(db_session, msg1)
    p2 = parse_deal_message(msg2)
    res = evaluate_deal_dedup(db_session, p2, test_settings)
    assert res.is_duplicate is True
