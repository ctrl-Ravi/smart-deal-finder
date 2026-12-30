from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

from app.db.models import Deal, ForwardRule
from app.services.forwarder import format_forwarded_text
from app.services.notifier import ClaimedNotification, format_deal_alert
from app.services.tg_format import (
    append_missing_urls_html,
    apply_promo_filters_html,
    entities_to_html,
    swap_urls_in_html,
    truncate_html,
)


class MessageEntityBold(SimpleNamespace):
    pass


class MessageEntityStrike(SimpleNamespace):
    pass


class MessageEntityTextUrl(SimpleNamespace):
    pass


def test_entities_to_html_preserves_bold_and_strikethrough_bot_api() -> None:
    text = "Halonix Astron Plus B22 7-Watt LED\n\nDeal Price: ₹117 ₹636\n\nhttps://amzn.to/4C0gJsq"
    off_117 = len(text[: text.index("₹117")].encode("utf-16-le")) // 2
    len_117 = len("₹117".encode("utf-16-le")) // 2
    off_636 = len(text[: text.index("₹636")].encode("utf-16-le")) // 2
    len_636 = len("₹636".encode("utf-16-le")) // 2

    entities = [
        {"type": "bold", "offset": off_117, "length": len_117},
        {"type": "strikethrough", "offset": off_636, "length": len_636},
    ]
    result = entities_to_html(text, entities)
    assert result is not None
    assert "Deal Price: <b>₹117</b> <s>₹636</s>" in result


def test_entities_to_html_handles_utf16_emojis_and_telethon_entities() -> None:
    text = "🔥🛍️ Deal Price: ₹117 ₹636\nBuy Now"
    off_117 = len(text[: text.index("₹117")].encode("utf-16-le")) // 2
    off_636 = len(text[: text.index("₹636")].encode("utf-16-le")) // 2
    off_buy = len(text[: text.index("Buy Now")].encode("utf-16-le")) // 2

    entities = [
        MessageEntityBold(offset=off_117, length=4),
        MessageEntityStrike(offset=off_636, length=4),
        MessageEntityTextUrl(offset=off_buy, length=7, url="https://amzn.to/4C0gJsq"),
    ]
    result = entities_to_html(text, entities)
    assert result is not None
    assert "🔥🛍️ Deal Price: <b>₹117</b> <s>₹636</s>" in result
    assert '<a href="https://amzn.to/4C0gJsq">Buy Now</a>' in result


def test_entities_to_html_overlapping_nested_tags_are_valid() -> None:
    text = "ABCDEF"
    entities = [
        {"type": "bold", "offset": 0, "length": 4},     # ABCD
        {"type": "italic", "offset": 2, "length": 4},   # CDEF
    ]
    result = entities_to_html(text, entities)
    assert result == "<b>AB<i>CD</i></b><i>EF</i>"


def test_swap_urls_in_html_updates_visible_and_href_and_falls_back_on_count_mismatch() -> None:
    raw = "Check https://amzn.to/orig1 and Buy"
    html_text = 'Check https://amzn.to/orig1 and <a href="https://amzn.to/orig1">Buy</a>'
    swapped = swap_urls_in_html(
        html_text,
        raw_text=raw,
        converted_text="Check https://amzn.to/aff1 and Buy",
        raw_url="https://amzn.to/orig1",
        affiliate_url="https://amzn.to/aff1",
    )
    assert swapped == 'Check https://amzn.to/aff1 and <a href="https://amzn.to/aff1">Buy</a>'

    # Multi-URL count mismatch should return None so callers fall back safely
    mismatch = swap_urls_in_html(
        "<b>A</b> https://amzn.to/one https://amzn.to/two",
        raw_text="A https://amzn.to/one https://amzn.to/two",
        converted_text="A https://ekaro.in/onlyone",
        raw_url="https://amzn.to/one",
        affiliate_url="https://ekaro.in/onlyone",
    )
    assert mismatch is None


def test_apply_promo_filters_html_preserves_tags_and_balances_multiline() -> None:
    html_text = "<b>Halonix Bulb\nJoin @otherchannel</b>\nPrice: <b>₹117</b> @spam"
    filtered = apply_promo_filters_html(
        html_text,
        blacklist_phrases=["@otherchannel"],
        replace_rules={"@spam": "@topdealsfinders"},
    )
    assert "<b>Halonix Bulb</b>" in filtered
    assert "@otherchannel" not in filtered
    assert "Price: <b>₹117</b> @topdealsfinders" in filtered
    assert not filtered.endswith("</b>")

    # Dropping a line in the middle keeps the surrounding multiline tag intact
    mid = apply_promo_filters_html(
        "<b>Line 1\nJoin @otherchannel\nLine 3</b>",
        blacklist_phrases=["@otherchannel"],
        replace_rules=None,
    )
    assert mid == "<b>Line 1\nLine 3</b>"

    # Dropping the opening line transfers its tag to the next kept line
    top = apply_promo_filters_html(
        "<b>Join @otherchannel\nLine 2</b>",
        blacklist_phrases=["@otherchannel"],
        replace_rules=None,
    )
    assert top == "<b>Line 2</b>"


def test_truncate_html_never_splits_tags_or_entities() -> None:
    sample = "Deal: <b>₹117 &amp; Free Shipping</b> <s>₹636</s>"
    truncated = truncate_html(sample, 24)
    assert len(truncated) <= 24
    assert truncated.count("<b>") == truncated.count("</b>")
    assert truncated.endswith("</b>")


def test_append_missing_urls_html_appends_hidden_link_only_once() -> None:
    h = "<b>Deal</b>"
    res = append_missing_urls_html(h, "Deal\nhttps://amzn.to/abc")
    assert res == "<b>Deal</b>\nhttps://amzn.to/abc"
    assert append_missing_urls_html(res, "Deal\nhttps://amzn.to/abc") == res


def test_forwarder_and_notifier_preserve_formatting_with_affiliate_swap() -> None:
    rule = ForwardRule(
        name="Channel Rule",
        destination_chat_id="@topdealsfinders",
        apply_affiliate=True,
        replace_rules={"@apnabudgetdeals": "@topdealsfinders"},
        blacklist_phrases=["join fast"],
    )
    deal = Deal(
        raw_text="Halonix Bulb\nDeal Price: ₹117 ₹636\nhttps://amzn.to/orig\nJoin fast @apnabudgetdeals",
        raw_html="Halonix Bulb\nDeal Price: <b>₹117</b> <s>₹636</s>\nhttps://amzn.to/orig\nJoin fast @apnabudgetdeals",
        raw_hash="h",
        product_name="Halonix Bulb",
        normalized_title="halonix bulb",
        raw_url="https://amzn.to/orig",
        affiliate_url="https://ekaro.in/aff",
        affiliate_text="Halonix Bulb\nDeal Price: ₹117 ₹636\nhttps://ekaro.in/aff\nJoin fast @apnabudgetdeals",
        dedup_key="dk1",
    )
    fwd_html = format_forwarded_text(rule, deal)
    assert "Deal Price: <b>₹117</b> <s>₹636</s>" in fwd_html
    assert "https://ekaro.in/aff" in fwd_html
    assert "https://amzn.to/orig" not in fwd_html
    assert "Join fast" not in fwd_html

    item = ClaimedNotification(
        id=1,
        user_id=1,
        deal_id=1,
        wishlist_id=1,
        channel_type="telegram",
        recipient_external_id="12345",
        raw_text=deal.raw_text,
        raw_html=deal.raw_html,
        affiliate_text=deal.affiliate_text,
        product_name=deal.product_name,
        wishlist_name="Bulb",
        price=Decimal("117.00"),
        original_price=Decimal("636.00"),
        discount_percent=Decimal("82.00"),
        merchant_platform="amazon",
        raw_url=deal.raw_url,
        url=deal.affiliate_url,
        affiliate_provider="earnkaro",
        image_path=None,
        wishlist_photo_file_id=None,
        is_price_drop=False,
        max_price=None,
        match_score=Decimal("95"),
        match_reason="wishlist_match",
    )
    alert_html = format_deal_alert(
        item,
        replace_rules={"@apnabudgetdeals": "@topdealsfinders"},
        blacklist_phrases=["join fast"],
    )
    assert "Deal Price: <b>₹117</b> <s>₹636</s>" in alert_html
    assert "https://ekaro.in/aff" in alert_html
    assert "https://amzn.to/orig" not in alert_html
    assert "Join fast" not in alert_html
    assert "saved <b>Bulb</b> in your wishlist" in alert_html
