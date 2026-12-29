from __future__ import annotations

from decimal import Decimal

from sqlalchemy.orm import Session

from app.db.models import Deal
from app.services.matcher import evaluate_wishlist_match, match_deal_against_wishlists
from app.services.parser import parse_deal_message
from app.services.telegram import create_wishlist_record, get_or_create_telegram_user


def _to_deal(raw_text: str) -> Deal:
    p = parse_deal_message(raw_text)
    return Deal(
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
    )


def test_samsung_ssd_spec_table(db_session: Session):
    ravi = get_or_create_telegram_user(db_session, telegram_user_id="101", username="ravi")
    user_b = get_or_create_telegram_user(db_session, telegram_user_id="102", username="userb")
    user_c = get_or_create_telegram_user(db_session, telegram_user_id="103", username="userc")

    create_wishlist_record(db_session, user_id=ravi.id, product_name="Samsung SSD 1TB", max_price=Decimal("5000"))
    create_wishlist_record(db_session, user_id=user_b.id, product_name="Samsung SSD", max_price=Decimal("4000"))
    create_wishlist_record(db_session, user_id=user_c.id, product_name="WD SSD 1TB", max_price=Decimal("5000"))

    deal = _to_deal("Samsung 990 EVO SSD 1TB\nPrice: ₹4,299\nMRP: ₹8,999\nhttps://www.amazon.in/dp/B0CR7Z1234")
    matches = match_deal_against_wishlists(db_session, deal)
    assert [m.user_id for m in matches] == [ravi.id]
    assert "price=4299.00<=5000.00" in matches[0].match_reason


def test_accessory_guardrail_blocks_iphone_back_cover(db_session: Session):
    u = get_or_create_telegram_user(db_session, telegram_user_id="201", username="buyer")
    w = create_wishlist_record(db_session, user_id=u.id, product_name="iPhone 16", max_price=Decimal("45000"))

    cover_deal = _to_deal("iPhone 16 Back Cover Silicone Case\nPrice: ₹299\nhttps://www.amazon.in/dp/B0CASE1234")
    ev = evaluate_wishlist_match(w, cover_deal)
    assert ev.matched is False
    assert ev.reject_reason and ev.reject_reason.startswith("accessory_blocked")


def test_variant_conflict_blocks_pro_and_990_pro(db_session: Session):
    u = get_or_create_telegram_user(db_session, telegram_user_id="202", username="strict")
    w_iphone = create_wishlist_record(db_session, user_id=u.id, product_name="iPhone 16", max_price=Decimal("90000"))
    w_ssd = create_wishlist_record(db_session, user_id=u.id, product_name="Samsung 990 EVO SSD 1TB", max_price=Decimal("10000"))

    iphone_pro = _to_deal("Apple iPhone 16 Pro 128GB\nPrice: ₹79,999\nhttps://www.amazon.in/dp/B0PRO12345")
    ev1 = evaluate_wishlist_match(w_iphone, iphone_pro)
    assert ev1.matched is False
    assert "variant_conflict_extra" in (ev1.reject_reason or "")

    ssd_pro = _to_deal("Samsung 990 PRO SSD 1TB\nPrice: ₹7,999\nhttps://www.amazon.in/dp/B0990PRO11")
    ev2 = evaluate_wishlist_match(w_ssd, ssd_pro)
    assert ev2.matched is False
    assert "variant_conflict" in (ev2.reject_reason or "")


def test_fuzzy_handles_reworded_titles(db_session: Session):
    u = get_or_create_telegram_user(db_session, telegram_user_id="203", username="fuzzy")
    w = create_wishlist_record(db_session, user_id=u.id, product_name="Logitech G304", max_price=Decimal("3000"))
    deal = _to_deal("Logitech Wireless Gaming Mouse G304\nPrice: ₹2,499\nhttps://www.amazon.in/dp/B0G3041234")
    ev = evaluate_wishlist_match(w, deal)
    assert ev.matched is True
    assert ev.score >= Decimal("70")


def test_storage_and_color_attribute_conflict_vs_unspecified(db_session: Session):
    u = get_or_create_telegram_user(db_session, telegram_user_id="204", username="attrs")
    w_perm = create_wishlist_record(
        db_session,
        user_id=u.id,
        product_name="iPhone 16",
        max_price=Decimal("60000"),
        attributes={"storage": "128gb", "color": "black"},
        strict_attributes=False,
    )
    w_strict = create_wishlist_record(
        db_session,
        user_id=u.id,
        product_name="iPhone 16",
        max_price=Decimal("60000"),
        attributes={"storage": "128gb", "color": "black"},
        strict_attributes=True,
    )

    wrong_storage = _to_deal("Apple iPhone 16 Black 256GB\nPrice: ₹52,999\nhttps://www.amazon.in/dp/B0256GB123")
    assert evaluate_wishlist_match(w_perm, wrong_storage).matched is False
    assert "attribute_mismatch:storage" in (evaluate_wishlist_match(w_perm, wrong_storage).reject_reason or "")

    missing_color = _to_deal("Apple iPhone 16 128GB\nPrice: ₹52,999\nhttps://www.amazon.in/dp/B0128GB123")
    assert evaluate_wishlist_match(w_perm, missing_color).matched is True
    assert evaluate_wishlist_match(w_strict, missing_color).matched is False


def test_discount_only_wishlist_matches_royal_enfield_accessories(db_session: Session):
    u = get_or_create_telegram_user(db_session, telegram_user_id="205", username="rider")
    create_wishlist_record(
        db_session,
        user_id=u.id,
        product_name="Royal Enfield Gloves",
        min_discount_percent=Decimal("30"),
        allow_accessories=True,
    )
    deal = _to_deal("Royal Enfield Riding Gloves\nFlat 40% Off!\nhttps://www.myntra.com/re-gloves/99")
    matches = match_deal_against_wishlists(db_session, deal)
    assert len(matches) == 1


def test_overlapping_wishlists_collapse_to_one_match_per_user(db_session: Session):
    u = get_or_create_telegram_user(db_session, telegram_user_id="206", username="overlap")
    create_wishlist_record(db_session, user_id=u.id, product_name="Samsung SSD 1TB", max_price=Decimal("5000"))
    create_wishlist_record(db_session, user_id=u.id, product_name="Samsung 990 EVO SSD 1TB", max_price=Decimal("5000"))

    deal = _to_deal("Samsung 990 EVO SSD 1TB\nPrice: ₹4,299\nhttps://www.amazon.in/dp/B0CR7Z1234")
    matches = match_deal_against_wishlists(db_session, deal)
    assert len(matches) == 1
