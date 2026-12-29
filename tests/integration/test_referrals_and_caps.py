from __future__ import annotations

import httpx
import respx
from fastapi.testclient import TestClient

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.services.telegram import clear_bot_state, handle_wishlist_bot_message

ADMIN_HEADERS = {"X-API-Key": "test-admin-key"}
INGEST_HEADERS = {"X-API-Key": "test-ingest-key"}
BOT_HEADERS = {"X-API-Key": "test-bot-key"}


@respx.mock
def test_referral_boost_activation_global_cap_and_wishlist_exempt(
    client: TestClient,
    db_session: Session,
    test_settings: Settings,
):
    clear_bot_state()
    test_settings.auto_dispatch_notifications = True
    db = db_session

    # Configure global cap = 1/day for All Unique Deals, referral boost = +2/day for 30 days
    res = client.put(
        "/api/v1/admin/cap-settings",
        headers=ADMIN_HEADERS,
        json={
            "global_daily_cap": 1,
            "referral_bonus_per_day": 2,
            "referral_bonus_days": 30,
            "reset_user_overrides": True,
        },
    )
    assert res.status_code == 200
    assert res.json()["global_daily_cap"] == 1

    # Mock Telegram sendMessage for cap notice & replies + affiliate converter
    respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "https://ekaro.in/test"})
    )
    tg_send = respx.post(f"https://api.telegram.org/bot{test_settings.wishlist_bot_token}/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )

    # User A opens /refer to get referral code
    refer_reply = handle_wishlist_bot_message(
        db,
        telegram_user_id="1001",
        username="alice",
        display_name="Alice",
        text="/refer",
        bot_username="tdfwishlistbot",
    )
    assert "start=ref_" in refer_reply.text
    assert "1/day" in refer_reply.text

    # Grab Alice's referral code from DB
    users_now = client.get("/api/v1/admin/users", headers=ADMIN_HEADERS).json()
    alice = next(u for u in users_now if u["display_name"] == "Alice")
    alice_code = alice["referral_code"]
    assert alice_code

    # Friend Bob joins via Alice's referral link -> still PENDING (no boost yet!)
    handle_wishlist_bot_message(
        db,
        telegram_user_id="2002",
        username="bob",
        display_name="Bob",
        text=f"/start ref_{alice_code}",
        bot_username="tdfwishlistbot",
    )
    users_mid = client.get("/api/v1/admin/users", headers=ADMIN_HEADERS).json()
    alice_mid = next(u for u in users_mid if u["id"] == alice["id"])
    assert alice_mid["pending_referral_count"] == 1
    assert alice_mid["active_referral_boost"] == 0
    assert alice_mid["effective_cap"] == 1

    # Bob turns ON All Unique Deals -> referral activates! Alice gets +2/day for 30 days -> effective 3/day!
    bob_toggle = handle_wishlist_bot_message(
        db,
        telegram_user_id="2002",
        username="bob",
        display_name="Bob",
        text="/alldeals",
        bot_username="tdfwishlistbot",
    )
    assert len(bob_toggle.side_notifications) == 1
    assert bob_toggle.side_notifications[0][0] == "1001"
    assert "+2/day" in bob_toggle.side_notifications[0][1]

    # Re-applying global cap (with reset_user_overrides=True) KEEPS Alice's referral boost!
    client.patch(
        f"/api/v1/users/{alice['id']}/preferences",
        headers=ADMIN_HEADERS,
        json={"receive_all_deals": True, "daily_alert_limit": 10},
    )
    cap_apply = client.put(
        "/api/v1/admin/cap-settings",
        headers=ADMIN_HEADERS,
        json={
            "global_daily_cap": 1,
            "referral_bonus_per_day": 2,
            "referral_bonus_days": 30,
            "reset_user_overrides": True,
        },
    )
    assert cap_apply.json()["overrides_reset_count"] == 1

    users_boosted = client.get("/api/v1/admin/users", headers=ADMIN_HEADERS).json()
    alice_boosted = next(u for u in users_boosted if u["id"] == alice["id"])
    assert alice_boosted["base_cap"] == 1
    assert alice_boosted["active_referral_boost"] == 2
    assert alice_boosted["effective_cap"] == 3

    # Add a personal wishlist for Alice ("Sony XM5") — must NOT be blocked or eat All Unique Deals cap!
    client.post(
        "/api/v1/wishlists",
        headers=BOT_HEADERS,
        json={"user_id": alice["id"], "product_name": "Sony XM5", "max_price": 30000},
    )

    # Send 1 wishlist match + 4 All Unique Deals to Alice:
    # - Deal 1 (Sony XM5) -> wishlist match (exempt from cap!)
    # - Deals 2,3,4 -> All Unique Deals (allowed: 3/3 using 1 base + 2 boost!)
    # - Deal 5 -> All Unique Deals (skipped: daily_alert_limit_reached + ONCE-per-day cap notice sent!)
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "Sony XM5 Headphones ₹19,999\nhttps://www.amazon.in/dp/B0REF00001"},
    )
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "Samsung SSD 500GB ₹2,499\nhttps://www.amazon.in/dp/B0REF00002"},
    )
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "boAt Airdopes 141 ₹999\nhttps://www.amazon.in/dp/B0REF00003"},
    )
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "Logitech Mouse M186 ₹499\nhttps://www.amazon.in/dp/B0REF00004"},
    )
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "Fire-Boltt Watch ₹1,299\nhttps://www.amazon.in/dp/B0REF00005"},
    )
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "Noise Earbuds ₹1,199\nhttps://www.amazon.in/dp/B0REF00006"},
    )

    all_notifs = client.get("/api/v1/notifications", headers=ADMIN_HEADERS).json()
    alice_notifs = [n for n in all_notifs if n["user_id"] == alice["id"]]
    assert len(alice_notifs) == 6
    sent_count = sum(1 for n in alice_notifs if n["status"] == "sent")
    skipped_count = sum(1 for n in alice_notifs if n["status"] == "skipped")
    assert sent_count == 4  # 1 wishlist match + 3 All Unique Deals (1 base + 2 referral boost)
    assert skipped_count == 2  # 5th and 6th All Unique Deals skipped!

    # Cap notice sent to Alice (1001) ONLY ONCE despite 2 skipped deals!
    cap_notices = [
        c for c in tg_send.calls
        if "1001" in c.request.content.decode("utf-8") and "Limit Reached" in c.request.content.decode("utf-8")
    ]
    assert len(cap_notices) == 1
    assert "start=ref_" in cap_notices[0].request.content.decode("utf-8")
