from __future__ import annotations

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.core.config import Settings

INGEST_HEADERS = {"X-API-Key": "test-ingest-key"}
BOT_HEADERS = {"X-API-Key": "test-bot-key"}
ADMIN_HEADERS = {"X-API-Key": "test-admin-key"}


def test_api_key_auth_and_scope_enforcement(client: TestClient):
    assert client.get("/health").status_code == 200
    assert client.get("/api/v1/wishlists").status_code == 401
    assert client.get("/api/v1/wishlists", headers=INGEST_HEADERS).status_code == 403
    assert client.get("/api/v1/wishlists", headers=BOT_HEADERS).status_code == 200


@respx.mock
def test_end_to_end_dedup_price_drop_and_single_affiliate_conversion(
    client: TestClient,
    test_settings: Settings,
):
    test_settings.affiliate_priority_amazon = "affiliaters,earnkaro"
    aff_route = respx.post(test_settings.affiliaters_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "https://amzn.to/SINGLE1"})
    )

    # Register 2 matching users
    u1 = client.post(
        "/api/v1/users",
        json={"display_name": "Ravi", "channel_type": "telegram", "external_id": "1001"},
        headers=BOT_HEADERS,
    ).json()
    u2 = client.post(
        "/api/v1/users",
        json={"display_name": "Priya", "channel_type": "telegram", "external_id": "1002"},
        headers=BOT_HEADERS,
    ).json()
    u3 = client.post(
        "/api/v1/users",
        json={"display_name": "StrictBuyer", "channel_type": "telegram", "external_id": "1003"},
        headers=BOT_HEADERS,
    ).json()

    client.post("/api/v1/wishlists", json={"user_id": u1["id"], "product_name": "Samsung 990 EVO SSD 1TB", "max_price": 5000}, headers=BOT_HEADERS)
    client.post("/api/v1/wishlists", json={"user_id": u2["id"], "product_name": "Samsung SSD 1TB", "max_price": 4800}, headers=BOT_HEADERS)
    client.post("/api/v1/wishlists", json={"user_id": u3["id"], "product_name": "Samsung 990 EVO SSD 1TB", "max_price": 4000}, headers=BOT_HEADERS)

    # 1. Unmatched deal MUST NOT call EarnKaro or Affiliaters!
    unmatched = client.post(
        "/api/v1/ingest/deals",
        json={
            "raw_text": "Prestige Mixer Grinder 750W\nPrice: ₹2,199\nhttps://www.amazon.in/dp/B0MIXER123",
            "source_chat_id": "-1001",
            "source_message_id": "1",
        },
        headers=INGEST_HEADERS,
    ).json()
    assert unmatched["status"] == "no_match"
    assert aff_route.call_count == 0

    # 2. Matched deal for 2 users MUST convert affiliate URL ONCE (not twice!)
    first = client.post(
        "/api/v1/ingest/deals",
        json={
            "raw_text": "Samsung 990 EVO SSD 1TB\nPrice: ₹4,299\nMRP: ₹8,999\nhttps://www.amazon.in/dp/B0CR7Z1234?tag=chan1-21",
            "source_chat_id": "-1001",
            "source_message_id": "2",
        },
        headers=INGEST_HEADERS,
    ).json()
    assert first["status"] == "matched"
    assert first["matched_count"] == 2
    assert first["notifications_enqueued"] == 2
    assert first["affiliate_converted"] is True
    assert first["deal"]["affiliate_url"] == "https://amzn.to/SINGLE1"
    assert aff_route.call_count == 1

    # 3. Layer 1: exact Telegram retry ignored
    retry = client.post(
        "/api/v1/ingest/deals",
        json={
            "raw_text": "Samsung 990 EVO SSD 1TB\nPrice: ₹4,299\nhttps://www.amazon.in/dp/B0CR7Z1234?tag=chan1-21",
            "source_chat_id": "-1001",
            "source_message_id": "2",
        },
        headers=INGEST_HEADERS,
    ).json()
    assert retry["status"] == "idempotent_retry"
    assert aff_route.call_count == 1

    # 4. Layer 3: same ASIN posted on ANOTHER channel with different affiliate tag at same price -> blocked!
    cross_dupe = client.post(
        "/api/v1/ingest/deals",
        json={
            "raw_text": "LOOT! Samsung 990 EVO 1TB SSD @ ₹4,299\nhttps://amazon.in/Other/dp/B0CR7Z1234?tag=chan2-21",
            "source_chat_id": "-1002",
            "source_message_id": "99",
        },
        headers=INGEST_HEADERS,
    ).json()
    assert cross_dupe["status"] == "duplicate"
    assert cross_dupe["notifications_enqueued"] == 0
    assert aff_route.call_count == 1

    # 5. Price-drop bypass: strictly cheaper deal notifies all 3 users!
    price_drop = client.post(
        "/api/v1/ingest/deals",
        json={
            "raw_text": "MEGA DROP! Samsung 990 EVO SSD 1TB @ ₹3,899\nhttps://www.amazon.in/dp/B0CR7Z1234?tag=chan3-21",
            "source_chat_id": "-1003",
            "source_message_id": "50",
        },
        headers=INGEST_HEADERS,
    ).json()
    assert price_drop["status"] == "matched"
    assert price_drop["deal"]["is_price_drop"] is True
    assert price_drop["matched_count"] == 3
    assert price_drop["notifications_enqueued"] == 3
    assert aff_route.call_count == 2  # converted once for the new drop deal

    # 6. Outbox claim + ack flow (including 403 user blocked disabling future alerts)
    claimed = client.post("/api/v1/notifications/claim", json={"limit": 10}, headers=BOT_HEADERS).json()
    assert len(claimed) == 5
    assert all(item["url"] == "https://amzn.to/SINGLE1" for item in claimed)

    # Mark first as sent, second as blocked
    ack1 = client.post(f"/api/v1/notifications/{claimed[0]['id']}/ack", json={"status": "sent"}, headers=BOT_HEADERS).json()
    assert ack1["status"] == "sent"
    ack2 = client.post(
        f"/api/v1/notifications/{claimed[1]['id']}/ack",
        json={"status": "failed", "user_blocked": True, "error_message": "403 Forbidden"},
        headers=BOT_HEADERS,
    ).json()
    assert ack2["status"] == "failed"


@respx.mock
def test_telegram_webhooks_wishlist_and_listener(client: TestClient, test_settings: Settings):
    # Reject bad secret
    bad = client.post(
        "/webhooks/wishlist",
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        json={"message": {"chat": {"id": 99}, "from": {"id": 99}, "text": "/start"}},
    )
    assert bad.status_code == 401

    respx.post(f"https://api.telegram.org/bot{test_settings.wishlist_bot_token}/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "https://ekaro.in/enkrFLIPKART"})
    )

    # User adds wishlist via Wishlist Bot webhook
    add_resp = client.post(
        "/webhooks/wishlist",
        headers={"X-Telegram-Bot-Api-Secret-Token": "wishlist-secret"},
        json={
            "message": {
                "chat": {"id": 777},
                "from": {"id": 777, "username": "kiran", "first_name": "Kiran"},
                "text": "/add Sony WH-1000XM5 Headphones | 22000",
            }
        },
    )
    assert add_resp.status_code == 200
    assert "Wishlist Added Successfully" in add_resp.json()["reply"]

    # Forwarded deal arrives at Listener Bot webhook (using hidden text_link entity!)
    listener_resp = client.post(
        "/webhooks/listener",
        headers={"X-Telegram-Bot-Api-Secret-Token": "listener-secret"},
        json={
            "message": {
                "message_id": 555,
                "chat": {"id": -100999, "title": "Listener Inbox"},
                "forward_origin": {"type": "channel", "chat": {"id": -100555, "title": "Flipkart Loot"}},
                "text": "Sony WH-1000XM5 Bluetooth Headphones\nOffer Price: ₹19,999\nBuy Now",
                "entities": [{"type": "text_link", "offset": 0, "length": 7, "url": "https://www.flipkart.com/sony-xm5/p/itm99?pid=ACCSXM5"}],
            }
        },
    )
    assert listener_resp.status_code == 200
    body = listener_resp.json()
    assert body["status"] == "matched"
    assert body["matched_count"] == 1
    assert body["affiliate_provider"] == "earnkaro"

    # Edited message marking deal expired
    edit_resp = client.post(
        "/webhooks/listener",
        headers={"X-Telegram-Bot-Api-Secret-Token": "listener-secret"},
        json={
            "edited_message": {
                "message_id": 555,
                "chat": {"id": -100999},
                "text": "EXPIRED! Sony WH-1000XM5",
            }
        },
    )
    assert edit_resp.json()["action"] == "marked_expired"


def test_dry_run_endpoint_explains_rejections_without_saving(client: TestClient):
    u = client.post(
        "/api/v1/users",
        json={"display_name": "Test", "channel_type": "telegram", "external_id": "5001"},
        headers=BOT_HEADERS,
    ).json()
    client.post(
        "/api/v1/wishlists",
        json={"user_id": u["id"], "product_name": "iPhone 16", "max_price": 45000},
        headers=BOT_HEADERS,
    )
    resp = client.post(
        "/api/v1/deals/dry-run",
        json={"raw_text": "iPhone 16 Back Cover ₹299\nhttps://www.amazon.in/dp/B0COV12345"},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["evaluations"][0]["matched"] is False
    assert "accessory_blocked" in data["evaluations"][0]["reject_reason"]
    assert client.get("/api/v1/deals", headers=ADMIN_HEADERS).json() == []
