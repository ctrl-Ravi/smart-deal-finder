from __future__ import annotations

from decimal import Decimal

from app.services.normalizer import canonicalize_url, extract_external_product_id
from app.services.parser import parse_deal_message


def test_parse_effective_price_beats_mrp_and_coupon():
    msg = """
🔥 Samsung 990 EVO SSD 1TB

Apply ₹500 Coupon
MRP: ₹8,999
Effective Price: ₹4,299

Amazon Link: https://www.amazon.in/Samsung-990-EVO-PCIe-SSD/dp/B0CR7Z1234/?tag=otherguy-21&ref=sr_1_1
"""
    parsed = parse_deal_message(msg)
    assert parsed.product_name == "Samsung 990 EVO SSD 1TB"
    assert parsed.brand == "samsung"
    assert parsed.price == Decimal("4299.00")
    assert parsed.original_price == Decimal("8999.00")
    assert parsed.discount_percent is not None and parsed.discount_percent > Decimal("50")
    assert parsed.merchant_platform == "amazon"
    assert parsed.external_product_id == "B0CR7Z1234"
    assert parsed.dedup_key == "amazon:B0CR7Z1234"
    assert parsed.attributes["storage"] == "1tb"
    assert "tag=otherguy-21" in (parsed.raw_url or "")
    assert "tag=" not in (parsed.canonical_url or "")


def test_parse_indian_comma_price_and_flipkart_pid():
    msg = """
Apple iPhone 16 (Black, 128 GB)
Deal Price: ₹1,04,999
Original Price: ₹1,29,900
https://www.flipkart.com/apple-iphone-16/p/itmabc123?pid=MOBH123456&affid=xyz&otracker=search
"""
    parsed = parse_deal_message(msg)
    assert parsed.brand == "apple"
    assert parsed.price == Decimal("104999.00")
    assert parsed.original_price == Decimal("129900.00")
    assert parsed.attributes["storage"] == "128gb"
    assert parsed.attributes["color"] == "black"
    assert parsed.merchant_platform == "flipkart"
    assert parsed.external_product_id == "MOBH123456"
    assert parsed.dedup_key == "flipkart:MOBH123456"


def test_parse_discount_only_post():
    msg = """
Royal Enfield Riding Gloves & Accessories
Flat 40% Off Today!
https://www.myntra.com/royal-enfield-gloves/123456/buy?utm_source=tg
"""
    parsed = parse_deal_message(msg)
    assert parsed.brand == "royal enfield"
    assert parsed.merchant_platform == "myntra"
    assert parsed.discount_percent == Decimal("40.00")
    assert parsed.price is None
    assert parsed.parse_status == "no_price"


def test_parse_mechanical_keyboard_switch_not_color():
    msg = "Keychron K2 Mechanical Keyboard Red Switches – ₹6,499\nhttps://www.amazon.in/dp/B0KEY12345"
    parsed = parse_deal_message(msg)
    assert parsed.price == Decimal("6499.00")
    assert parsed.attributes.get("switch_type") == "red"
    assert "color" not in parsed.attributes


def test_parse_expired_marker():
    msg = "EXPIRED!! Samsung 990 EVO 1TB ₹4,299\nhttps://www.amazon.in/dp/B0CR7Z1234"
    parsed = parse_deal_message(msg)
    assert parsed.is_expired is True
    assert parsed.parse_status == "expired"


def test_canonical_url_collapses_amazon_seo_slug():
    u1 = "https://www.amazon.in/Some-Long-Name/dp/B0CR7Z1234/?tag=chanA-21"
    u2 = "https://amazon.in/Other-Slug/dp/B0CR7Z1234?ref=abc&psc=1"
    assert canonicalize_url(u1) == canonicalize_url(u2)
    assert extract_external_product_id(u1, "amazon") == "B0CR7Z1234"
