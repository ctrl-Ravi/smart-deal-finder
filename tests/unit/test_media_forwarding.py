from __future__ import annotations

import base64
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.db.models import User
from app.services.notifier import ClaimedNotification, dispatch_pending_telegram_notifications, format_deal_alert
from decimal import Decimal


def test_format_deal_alert_preserves_original_text_and_swaps_affiliate_link():
    item = ClaimedNotification(
        id=1,
        user_id=1,
        deal_id=10,
        wishlist_id=5,
        channel_type="telegram",
        recipient_external_id="999",
        raw_text="🛍️ Tata Grand Coffee 200g at ₹317.\n\n🔗 Buy:- https://amzn.to/4DD71ho\n\n🔥 Loot Deals!",
        affiliate_text=None,
        product_name="Tata Grand Coffee 200g",
        wishlist_name="coffee",
        price=Decimal("317.00"),
        original_price=None,
        discount_percent=None,
        merchant_platform="amazon",
        raw_url="https://amzn.to/4DD71ho",
        url="https://www.amazon.in/dp/B0COFFEE?tag=topdeal035-21",
        affiliate_provider="earnkaro",
        image_path=None,
        wishlist_photo_file_id=None,
        is_price_drop=False,
        max_price=None,
        match_score=Decimal("91.00"),
        match_reason="tokens=['coffee']",
    )
    rendered = format_deal_alert(item, max_length=1024)
    assert rendered.startswith("🛍️ Tata Grand Coffee 200g")
    assert rendered.endswith(
        "🎯 <i>You are receiving this post because you saved <b>coffee</b> in your wishlist.</i>"
    )
    assert "Tata Grand Coffee 200g at ₹317." in rendered
    assert "Loot Deals!" in rendered
    assert "https://www.amazon.in/dp/B0COFFEE?tag=topdeal035-21" in rendered
    assert "https://amzn.to/4DD71ho" not in rendered
    # No duplicate "View Deal" link in body (inline button handles it)
    assert "View Deal" not in rendered


@respx.mock
def test_photo_saved_only_when_matched_and_sent_via_sendphoto(
    client: TestClient,
    test_settings: Settings,
    tmp_path: Path,
):
    test_settings.media_dir = str(tmp_path)
    test_settings.auto_dispatch_notifications = True
    test_settings.affiliate_priority_amazon = "affiliaters,earnkaro"

    respx.post(test_settings.affiliaters_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "https://amazn.ltd/share/COFFEE1"})
    )
    photo_route = respx.post(f"https://api.telegram.org/bot{test_settings.wishlist_bot_token}/sendPhoto").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    msg_route = respx.post(f"https://api.telegram.org/bot{test_settings.wishlist_bot_token}/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )

    fake_jpeg = b"\xff\xd8\xff\xe0" + b"0" * 32
    fake_b64 = base64.b64encode(fake_jpeg).decode("ascii")

    u = client.post(
        "/api/v1/users",
        json={"display_name": "K", "channel_type": "telegram", "external_id": "12345"},
        headers={"X-API-Key": "test-bot-key"},
    ).json()
    client.post(
        "/api/v1/wishlists",
        json={"user_id": u["id"], "product_name": "coffee"},
        headers={"X-API-Key": "test-bot-key"},
    )

    # 1. Unmatched deal with photo MUST NOT save photo to disk
    unmatched = client.post(
        "/api/v1/ingest/deals",
        headers={"X-API-Key": "test-ingest-key"},
        json={
            "raw_text": "Soap Pack of 4 ₹199\nhttps://www.amazon.in/dp/B0SOAP1234",
            "image_base64": fake_b64,
        },
    ).json()
    assert unmatched["status"] == "no_match"
    assert unmatched["deal"]["image_path"] is None
    assert list(tmp_path.glob("*.jpg")) == []

    # 2. Matched deal with photo dispatches directly from RAM via sendPhoto (zero disk bloat!)
    matched = client.post(
        "/api/v1/ingest/deals",
        headers={"X-API-Key": "test-ingest-key"},
        json={
            "raw_text": "Tata Grand Coffee 200g at ₹317.\nBuy: https://www.amazon.in/dp/B0COFFEE12",
            "image_base64": fake_b64,
        },
    ).json()
    assert matched["status"] == "matched"
    assert list(tmp_path.glob("*.jpg")) == []
    assert photo_route.call_count == 1
    assert msg_route.call_count == 0
    sent_body = photo_route.calls[0].request.content.decode("latin1")
    assert "Tata Grand Coffee 200g at" in sent_body


@respx.mock
def test_duplicate_with_photo_upgrades_text_only_original_once_and_reuses_affiliate(
    client: TestClient,
    test_settings: Settings,
    tmp_path: Path,
):
    test_settings.media_dir = str(tmp_path)
    test_settings.auto_dispatch_notifications = True
    test_settings.enable_shortlink_resolver = False

    ek_route = respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "https://www.amazon.in/dp/B0UPG1?tag=me-21"})
    )
    msg_route = respx.post(f"https://api.telegram.org/bot{test_settings.wishlist_bot_token}/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    photo_route = respx.post(f"https://api.telegram.org/bot{test_settings.wishlist_bot_token}/sendPhoto").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"photo": [{"file_id": "PHOTO_UPG_ID"}]}})
    )

    u = client.post(
        "/api/v1/users",
        headers={"X-API-Key": "test-bot-key"},
        json={"display_name": "P", "channel_type": "telegram", "external_id": "7788"},
    ).json()
    client.post(
        "/api/v1/wishlists",
        headers={"X-API-Key": "test-bot-key"},
        json={"user_id": u["id"], "product_name": "puma sneaker"},
    )
    fake_b64 = base64.b64encode(b"\xff\xd8\xff\xe0" + b"P" * 32).decode("ascii")

    # 1. Text-only deal arrives first -> sendMessage, affiliate called once
    r1 = client.post(
        "/api/v1/ingest/deals",
        headers={"X-API-Key": "test-ingest-key"},
        json={
            "raw_text": "PUMA Men Melanite Sneaker ₹1,259\nhttps://www.amazon.in/dp/B0UPG1",
            "source_chat_id": "-1001",
            "source_message_id": "1",
        },
    ).json()
    assert r1["status"] == "matched"
    assert msg_route.call_count == 1
    assert photo_route.call_count == 0
    assert ek_route.call_count == 1

    # 2. Same deal WITH photo from another channel -> upgraded via sendPhoto, 0 extra affiliate calls!
    r2 = client.post(
        "/api/v1/ingest/deals",
        headers={"X-API-Key": "test-ingest-key"},
        json={
            "raw_text": "PUMA Men Melanite Sneaker @ ₹1,259\nhttps://www.amazon.in/dp/B0UPG1?tag=other-21",
            "source_chat_id": "-1002",
            "source_message_id": "2",
            "image_base64": fake_b64,
        },
    ).json()
    assert r2["status"] == "matched"
    assert photo_route.call_count == 1
    assert ek_route.call_count == 1  # reused cached affiliate link!

    # 3. Third copy WITH photo -> blocked as duplicate!
    r3 = client.post(
        "/api/v1/ingest/deals",
        headers={"X-API-Key": "test-ingest-key"},
        json={
            "raw_text": "Deal: PUMA Men Melanite Sneaker ₹1,259\nhttps://www.amazon.in/dp/B0UPG1?tag=third-21",
            "source_chat_id": "-1003",
            "source_message_id": "3",
            "image_base64": fake_b64,
        },
    ).json()
    assert r3["status"] == "duplicate"
    assert photo_route.call_count == 1
    assert ek_route.call_count == 1
