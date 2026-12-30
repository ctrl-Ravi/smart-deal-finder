from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.base import utcnow
from app.db.models import Deal, ForwardLog, ForwardRule, User, UserIdentity
from app.services.admin_alerts import clear_admin_alert_cooldowns, send_admin_alert
from app.services.affiliate import AffiliateConverter, is_cross_store_mismatch, verify_links_converted
from app.services.forwarder import cleanup_old_records, clear_channel_dedup_cache, is_forwardable_real_deal, sweep_pending_forward_logs
from app.services.parser import parse_deal_message
from app.services.telegram import clear_bot_state, handle_wishlist_bot_message, handle_wishlist_callback

ADMIN_HEADERS = {"X-API-Key": "test-admin-key"}
INGEST_HEADERS = {"X-API-Key": "test-ingest-key"}


def test_parser_recognizes_percent_discount_and_starts_at():
    p1 = parse_deal_message("Prestige Faucets Upto 84% Discount\nhttps://www.amazon.in/dp/B0PRESTIGE")
    assert p1.discount_percent == Decimal("84.00")

    p2 = parse_deal_message("Boat Earbuds Starts @₹799\nhttps://www.flipkart.com/boat/p/itm123")
    assert p2.price == Decimal("799.00")


def test_cross_store_mismatch_and_noise_filter():
    assert is_cross_store_mismatch(
        "https://www.flipkart.com/item/p/itm1?pid=ABC123",
        "https://www.amazon.in/dp/B0XYZ12345?tag=t-21",
        platform="flipkart",
    ) is True
    assert is_cross_store_mismatch(
        "https://fkrt.site/abc",
        "https://fktr.in/xyz",
        platform="flipkart",
    ) is False

    ok, reason = verify_links_converted(
        "Deal https://www.flipkart.com/x/p/y?pid=P1",
        "Deal https://www.amazon.in/dp/B0WRONG123?tag=t-21",
        provider="earnkaro",
        converted=True,
        platform="flipkart",
    )
    assert (ok, reason) == (False, "cross_store_mismatch")

    yt_deal = Deal(
        raw_text="Airtel Xmas winner announced https://youtu.be/RCc4wIVvV9I",
        raw_hash="yt1",
        product_name="Airtel",
        normalized_title="airtel",
        raw_url="https://youtu.be/RCc4wIVvV9I",
        merchant_platform="amazon",
        dedup_key="yt:1",
    )
    assert is_forwardable_real_deal(yt_deal) is False


@pytest.mark.asyncio
@respx.mock
async def test_durable_forward_outbox_transient_draft_retry_and_retention(db_session, test_settings: Settings):
    clear_channel_dedup_cache()
    rule = ForwardRule(name="Main", source_ids=[], destination_chat_id="@ch", apply_affiliate=True, is_active=True)
    db_session.add(rule)
    db_session.flush()

    deal = Deal(
        raw_text="Samsung SSD 1TB ₹4,999\nhttps://www.amazon.in/dp/B0RETRY123",
        raw_hash="h_ret_1",
        product_name="Samsung SSD 1TB",
        normalized_title="samsung ssd 1tb",
        merchant_platform="amazon",
        raw_url="https://www.amazon.in/dp/B0RETRY123",
        dedup_key="amazon:B0RETRY123",
        price=Decimal("4999.00"),
    )
    db_session.add(deal)
    db_session.flush()

    # Transient draft eligible for 1 auto-retry
    draft = ForwardLog(
        rule_id=rule.id,
        deal_id=deal.id,
        dedup_key=deal.dedup_key,
        normalized_title=deal.normalized_title,
        status="draft",
        reason="affiliate_conversion_failed",
        retry_count=0,
        next_retry_at=utcnow() - timedelta(seconds=10),
        raw_text=deal.raw_text,
        rendered_text=deal.raw_text,
    )
    db_session.add(draft)

    # Old expired duplicate deal (>60 days) for retention cleanup
    old_deal = Deal(
        raw_text="Old deal",
        raw_hash="h_old_1",
        product_name="Old deal",
        normalized_title="old deal",
        dedup_key="title:old1",
        is_duplicate=True,
        created_at=utcnow() - timedelta(days=90),
    )
    db_session.add(old_deal)
    db_session.commit()

    respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "https://ekaro.in/RETRYOK"})
    )
    ch_send = respx.post(f"https://api.telegram.org/bot{test_settings.listener_bot_token}/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )

    conv = AffiliateConverter(test_settings)
    stats = await sweep_pending_forward_logs(db_session, test_settings, conv)
    assert stats["drafts_retried"] == 1
    assert stats["drafts_published"] == 1
    assert ch_send.call_count == 1

    pruned = cleanup_old_records(db_session, retention_days=60)
    assert pruned["deals_deleted"] == 1


def test_per_platform_all_deals_store_nudge_and_persistent_prompts(db_session, client: TestClient):
    clear_bot_state()
    # User types "Flipkart" -> smart store nudge instead of blind keyword
    r1 = handle_wishlist_bot_message(
        db_session, telegram_user_id="3001", username="arun", display_name="Arun", text="Flipkart"
    )
    assert "All Unique Deals" in r1.text
    assert "All Flipkart Deals" in r1.reply_markup["inline_keyboard"][0][0]["text"]

    # Tapping plat_on:flipkart turns ON receive_all_deals filtered to flipkart only
    handle_wishlist_callback(
        db_session, telegram_user_id="3001", username="arun", display_name="Arun", data="plat_on:flipkart"
    )
    # Amazon deal should NOT match Arun; Flipkart deal SHOULD match Arun!
    d_amz = client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "Sony Headphones ₹2,999\nhttps://www.amazon.in/dp/B0ONLYAMZ1"},
    ).json()
    assert d_amz["matched_count"] == 0

    d_fk = client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "Realme Buds ₹1,499\nhttps://www.flipkart.com/realme/p/itm999?pid=ACCRB999"},
    ).json()
    assert d_fk["matched_count"] == 1

    # Persistent prompt survives RAM clear!
    p_reply = handle_wishlist_bot_message(
        db_session, telegram_user_id="3001", username="arun", display_name="Arun", text="Logitech Mouse"
    )
    cb_yes = p_reply.reply_markup["inline_keyboard"][0][0]["callback_data"]
    clear_bot_state()  # simulate Render restart wiping RAM!
    after_restart = handle_wishlist_callback(
        db_session, telegram_user_id="3001", username="arun", display_name="Arun", data=cb_yes
    )
    assert "Wishlist Added Successfully!" in after_restart.text

    # Export JSON & CSV backup endpoints
    ej = client.get("/api/v1/admin/export?format=json", headers=ADMIN_HEADERS)
    assert ej.status_code == 200 and len(ej.json()["users"]) >= 1
    ec = client.get("/api/v1/admin/export?format=csv", headers=ADMIN_HEADERS)
    assert ec.status_code == 200 and "user_id,display_name" in ec.text


@pytest.mark.asyncio
@respx.mock
async def test_lowest_30d_badge_and_admin_alert_cooldown(db_session, test_settings: Settings):
    clear_admin_alert_cooldowns()
    test_settings.admin_telegram_chat_id = "999999"
    adm_send = respx.post(f"https://api.telegram.org/bot{test_settings.listener_bot_token}/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    assert await send_admin_alert(test_settings, "k1", "Provider down") is True
    assert await send_admin_alert(test_settings, "k1", "Provider down again") is False
    assert adm_send.call_count == 1

    # 30-day lowest price badge on ClaimedNotification
    from app.db.models import Notification
    from app.services.notifier import claim_notifications, format_deal_alert

    u = User(display_name="Low")
    db_session.add(u)
    db_session.flush()
    db_session.add(UserIdentity(user_id=u.id, channel_type="telegram", external_id="7711", is_reachable=True))
    d_old = Deal(
        raw_text="SSD ₹5,000 https://www.amazon.in/dp/B0LOW30D",
        raw_hash="h_low_old",
        product_name="SSD",
        normalized_title="ssd",
        dedup_key="amazon:B0LOW30D",
        price=Decimal("5000.00"),
        created_at=utcnow() - timedelta(days=5),
    )
    d_new = Deal(
        raw_text="SSD ₹3,999 https://www.amazon.in/dp/B0LOW30D",
        raw_hash="h_low_new",
        product_name="SSD",
        normalized_title="ssd",
        dedup_key="amazon:B0LOW30D",
        price=Decimal("3999.00"),
        is_price_drop=True,
    )
    db_session.add_all([d_old, d_new])
    db_session.flush()
    db_session.add(Notification(user_id=u.id, deal_id=d_new.id, channel_type="telegram", dedup_key=d_new.dedup_key, status="pending"))
    db_session.commit()

    claimed = claim_notifications(db_session)
    assert len(claimed) == 1
    assert claimed[0].is_lowest_30d is True
    rendered = format_deal_alert(claimed[0])
    assert "Lowest price seen in 30 days!" in rendered
