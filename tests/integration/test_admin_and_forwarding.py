from __future__ import annotations

import base64
from pathlib import Path

import httpx
import respx
from fastapi.testclient import TestClient

from app.core.config import Settings

ADMIN_HEADERS = {"X-API-Key": "test-admin-key"}
INGEST_HEADERS = {"X-API-Key": "test-ingest-key"}
BOT_HEADERS = {"X-API-Key": "test-bot-key"}


def test_admin_dashboard_html_and_overview_auth(client: TestClient):
    page = client.get("/admin")
    assert page.status_code == 200
    assert "Smart Deal Finder — Command Center" in page.text

    # Overview and users require admin scope
    assert client.get("/api/v1/admin/overview").status_code == 401
    assert client.get("/api/v1/admin/overview", headers=BOT_HEADERS).status_code == 403
    ov = client.get("/api/v1/admin/overview", headers=ADMIN_HEADERS)
    assert ov.status_code == 200
    assert "sources_active" in ov.json()

    u = client.post(
        "/api/v1/users",
        headers=BOT_HEADERS,
        json={"display_name": "Kiran", "channel_type": "telegram", "external_id": "888", "username": "kiran"},
    ).json()
    client.post("/api/v1/wishlists", headers=BOT_HEADERS, json={"user_id": u["id"], "product_name": "Sony XM5", "max_price": 22000})

    users_resp = client.get("/api/v1/admin/users", headers=ADMIN_HEADERS)
    assert users_resp.status_code == 200
    data = users_resp.json()
    assert len(data) == 1
    assert data[0]["identities"][0]["username"] == "kiran"
    assert data[0]["wishlists"][0]["product_name"] == "Sony XM5"


@respx.mock
def test_forward_rule_routes_multiple_sources_with_optional_affiliate_and_photo(
    client: TestClient,
    test_settings: Settings,
    tmp_path: Path,
):
    test_settings.media_dir = str(tmp_path)
    test_settings.affiliate_priority_amazon = "affiliaters,earnkaro"

    src1 = client.post(
        "/api/v1/sources",
        headers=INGEST_HEADERS,
        json={"name": "Source 1", "source_type": "telegram_userbot", "identifier": "@src1"},
    ).json()
    src2 = client.post(
        "/api/v1/sources",
        headers=INGEST_HEADERS,
        json={"name": "Source 2", "source_type": "telegram_userbot", "identifier": "@src2"},
    ).json()

    # Rule with affiliate ON + image ON -> destination channel
    rule_aff = client.post(
        "/api/v1/forward-rules",
        headers=ADMIN_HEADERS,
        json={
            "name": "Affiliate Mirror",
            "source_ids": [src1["id"]],
            "destination_chat_id": "-100777777",
            "apply_affiliate": True,
            "include_image": True,
            "header_text": "HOT DEAL",
            "footer_text": "Join @MyChannel",
        },
    ).json()
    assert rule_aff["is_active"] is True

    # Rule with affiliate OFF for src2 -> destination channel
    client.post(
        "/api/v1/forward-rules",
        headers=ADMIN_HEADERS,
        json={
            "name": "Raw Mirror",
            "source_ids": [src2["id"]],
            "destination_chat_id": "-100888888",
            "apply_affiliate": False,
            "include_image": False,
        },
    )

    aff_route = respx.post(test_settings.affiliaters_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "https://amazn.ltd/share/FWD1"})
    )
    listener_photo = respx.post(f"https://api.telegram.org/bot{test_settings.listener_bot_token}/sendPhoto").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    listener_msg = respx.post(f"https://api.telegram.org/bot{test_settings.listener_bot_token}/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )

    fake_b64 = base64.b64encode(b"\xff\xd8\xff\xe0" + b"1" * 24).decode("ascii")

    # 1. Deal from src1 -> affiliate converted ONCE & sent via Listener Bot sendPhoto
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={
            "raw_text": "Sony Headphones ₹14,999\nhttps://www.amazon.in/dp/B0SRC11111",
            "source_id": src1["id"],
            "image_base64": fake_b64,
        },
    )
    assert aff_route.call_count == 1
    assert listener_photo.call_count == 1
    photo_body = listener_photo.calls[0].request.content.decode("utf-8", errors="replace")
    assert "https://amazn.ltd/share/FWD1" in photo_body
    assert "HOT DEAL" in photo_body
    assert "Join @MyChannel" in photo_body

    # 2. Deal from src2 -> apply_affiliate=False => ZERO extra affiliate calls, raw URL preserved!
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={
            "raw_text": "Dell Monitor ₹12,999\nhttps://www.amazon.in/dp/B0SRC22222",
            "source_id": src2["id"],
        },
    )
    assert aff_route.call_count == 1
    assert listener_msg.call_count == 1
    assert "https://www.amazon.in/dp/B0SRC22222" in listener_msg.calls[0].request.content.decode("utf-8")

    # Verify forwarded_count incremented
    rules = client.get("/api/v1/forward-rules", headers=ADMIN_HEADERS).json()
    by_name = {r["name"]: r for r in rules}
    assert by_name["Affiliate Mirror"]["forwarded_count"] == 1
    assert by_name["Raw Mirror"]["forwarded_count"] == 1


@respx.mock
def test_user_daily_alert_limit_unlimited_default_and_cap_toggle(client: TestClient, test_settings: Settings):
    respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "https://ekaro.in/CAPTEST"})
    )
    user = client.post(
        "/api/v1/users",
        headers=BOT_HEADERS,
        json={"display_name": "Unlimited User", "channel_type": "telegram", "external_id": "999001"},
    ).json()
    assert user["daily_alert_limit"] is None

    # Set a custom cap above old 500 ceiling
    capped = client.patch(
        f"/api/v1/users/{user['id']}/preferences",
        headers=ADMIN_HEADERS,
        json={"daily_alert_limit": 750},
    )
    assert capped.status_code == 200
    assert capped.json()["daily_alert_limit"] == 750

    # Enable receive_all_deals with a strict cap of 1 and verify 2nd alert is skipped
    client.patch(
        f"/api/v1/users/{user['id']}/preferences",
        headers=ADMIN_HEADERS,
        json={"receive_all_deals": True, "daily_alert_limit": 1},
    )
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "OnePlus Nord Buds ₹1,499\nhttps://www.amazon.in/dp/B0CAP00001"},
    )
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "boAt Airdopes 141 ₹999\nhttps://www.amazon.in/dp/B0CAP00002"},
    )
    notifs = client.get("/api/v1/notifications", headers=ADMIN_HEADERS).json()
    user_notifs = [n for n in notifs if n["user_id"] == user["id"]]
    assert len(user_notifs) == 2
    assert any(n["status"] == "skipped" and n["error_message"] == "daily_alert_limit_reached" for n in user_notifs)

    # Clear back to unlimited and verify 3rd alert is NOT skipped for daily cap
    unlimited = client.patch(
        f"/api/v1/users/{user['id']}/preferences",
        headers=ADMIN_HEADERS,
        json={"daily_alert_limit": None},
    )
    assert unlimited.status_code == 200
    assert unlimited.json()["daily_alert_limit"] is None

    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "Logitech Mouse M186 ₹499\nhttps://www.amazon.in/dp/B0CAP00003"},
    )
    notifs_after = client.get("/api/v1/notifications", headers=ADMIN_HEADERS).json()
    user_notifs_after = [n for n in notifs_after if n["user_id"] == user["id"]]
    assert len(user_notifs_after) == 3
    skipped_after = [n for n in user_notifs_after if n["status"] == "skipped"]
    assert len(skipped_after) == 1

    # Admin users endpoint exposes daily_alert_limit and alerts_today
    admin_users = client.get("/api/v1/admin/users", headers=ADMIN_HEADERS).json()
    found = next(u for u in admin_users if u["id"] == user["id"])
    assert found["daily_alert_limit"] is None
    assert found["alerts_today"] == 2

