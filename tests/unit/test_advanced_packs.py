from __future__ import annotations

import base64
import os
import time
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.services.forwarder import apply_promo_filters
from app.services.notifier import cleanup_old_media
from app.services.url_resolver import is_safe_public_url, resolve_shortlink_cached


def test_apply_promo_filters_strips_lines_and_replaces():
    raw = (
        "Tata Grand Coffee 200g at ₹317\n"
        "Buy: https://amzn.to/4DD71ho\n"
        "Loot Deals sirf @Apnabudgetdeals par!\n"
        "Shared by @Apnabudgetdeals"
    )
    cleaned = apply_promo_filters(
        raw,
        blacklist_phrases=["loot deals sirf"],
        replace_rules={"@Apnabudgetdeals": "@TopDealsFinders"},
    )
    assert "Loot Deals sirf" not in cleaned
    assert "@TopDealsFinders" in cleaned
    assert "@Apnabudgetdeals" not in cleaned
    assert "Tata Grand Coffee 200g" in cleaned


def test_ssrf_guard_blocks_private_and_loopback():
    assert is_safe_public_url("http://127.0.0.1:8000/admin") is False
    assert is_safe_public_url("http://localhost/secret") is False
    assert is_safe_public_url("http://169.254.169.254/latest/meta-data/") is False
    assert is_safe_public_url("http://10.0.0.1/") is False
    assert is_safe_public_url("file:///etc/passwd") is False


@pytest.mark.asyncio
@respx.mock
async def test_shortlink_resolver_caches_in_db(db_session: Session, test_settings: Settings, monkeypatch):
    # Stub DNS safety check so test runs offline deterministically
    monkeypatch.setattr("app.services.url_resolver.is_safe_public_url", lambda _u: True)
    head_route = respx.head("https://amzn.to/4DD71ho").mock(
        return_value=httpx.Response(
            301,
            headers={"location": "https://www.amazon.in/Tata-Grand/dp/B0COFFEE99?tag=other-21"},
        )
    )
    respx.head("https://www.amazon.in/Tata-Grand/dp/B0COFFEE99?tag=other-21").mock(
        return_value=httpx.Response(200)
    )

    first = await resolve_shortlink_cached(db_session, "https://amzn.to/4DD71ho", test_settings)
    assert first is not None
    assert first.from_cache is False
    assert first.merchant_platform == "amazon"
    assert first.external_product_id == "B0COFFEE99"
    assert head_route.call_count == 1

    # Second lookup hits DB cache — ZERO HTTP requests!
    second = await resolve_shortlink_cached(db_session, "https://amzn.to/4DD71ho", test_settings)
    assert second is not None
    assert second.from_cache is True
    assert second.external_product_id == "B0COFFEE99"
    assert head_route.call_count == 1


@respx.mock
def test_upload_once_file_id_reused_across_multiple_users_with_zero_disk(
    client: TestClient,
    test_settings: Settings,
    tmp_path: Path,
):
    test_settings.media_dir = str(tmp_path)
    test_settings.auto_dispatch_notifications = True
    test_settings.enable_shortlink_resolver = False

    respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "https://www.amazon.in/dp/B0FANOUT?tag=t-21"})
    )
    photo_route = respx.post(f"https://api.telegram.org/bot{test_settings.wishlist_bot_token}/sendPhoto").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"photo": [{"file_id": "AgACAg_CACHED_ID"}]}})
    )

    # Register 2 matching users
    for ext in ("901", "902"):
        u = client.post(
            "/api/v1/users",
            headers={"X-API-Key": "test-bot-key"},
            json={"display_name": f"U{ext}", "channel_type": "telegram", "external_id": ext},
        ).json()
        client.post(
            "/api/v1/wishlists",
            headers={"X-API-Key": "test-bot-key"},
            json={"user_id": u["id"], "product_name": "coffee"},
        )

    fake_b64 = base64.b64encode(b"\xff\xd8\xff\xe0" + b"Z" * 32).decode("ascii")
    resp = client.post(
        "/api/v1/ingest/deals",
        headers={"X-API-Key": "test-ingest-key"},
        json={
            "raw_text": "Bru Gold Coffee 200g ₹399\nhttps://www.amazon.in/dp/B0FANOUT",
            "image_base64": fake_b64,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["dispatched"]["sent"] == 2
    assert photo_route.call_count == 2
    # ZERO local disk files created!
    assert list(tmp_path.glob("*.jpg")) == []
    # First call was multipart upload; second call reused Telegram's file_id JSON!
    content_types = [c.request.headers.get("content-type", "") for c in photo_route.calls]
    assert any("multipart/form-data" in ct for ct in content_types)
    assert any("application/json" in ct for ct in content_types)


def test_cleanup_old_media_and_retry_endpoint(client: TestClient, tmp_path: Path):
    old_file = tmp_path / "deal_1.jpg"
    fresh_file = tmp_path / "deal_2.jpg"
    old_file.write_bytes(b"old")
    fresh_file.write_bytes(b"fresh")
    old_ts = time.time() - (48 * 3600)
    os.utime(old_file, (old_ts, old_ts))

    removed = cleanup_old_media(str(tmp_path), max_age_hours=24)
    assert removed == 1
    assert not old_file.exists()
    assert fresh_file.exists()

    # Create a failed notification via claim + ack, then retry via admin endpoint
    u = client.post(
        "/api/v1/users",
        headers={"X-API-Key": "test-bot-key"},
        json={"display_name": "RetryUser", "channel_type": "telegram", "external_id": "9991"},
    ).json()
    client.post(
        "/api/v1/wishlists",
        headers={"X-API-Key": "test-bot-key"},
        json={"user_id": u["id"], "product_name": "toaster"},
    )
    client.post(
        "/api/v1/ingest/deals",
        headers={"X-API-Key": "test-ingest-key"},
        json={"raw_text": "Bajaj Toaster ₹1,299\nhttps://www.amazon.in/dp/B0TOAST1"},
    )
    claimed = client.post("/api/v1/notifications/claim", headers={"X-API-Key": "test-bot-key"}, json={"limit": 5}).json()
    nid = claimed[0]["id"]
    client.post(
        f"/api/v1/notifications/{nid}/ack",
        headers={"X-API-Key": "test-bot-key"},
        json={"status": "failed", "error_message": "boom"},
    )
    retry = client.post(f"/api/v1/notifications/{nid}/retry", headers={"X-API-Key": "test-admin-key"})
    assert retry.status_code == 200
    assert retry.json()["status"] == "pending"
