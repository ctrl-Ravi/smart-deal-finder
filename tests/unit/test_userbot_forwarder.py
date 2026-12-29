from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient

from bots.userbot_forwarder import (
    _normalize_telethon_channel_id,
    build_ingest_payload,
    extract_full_message_text,
    is_expired_edit,
    parse_channel_ref,
)


def test_parse_channel_ref_public_private_and_numeric():
    a = parse_channel_ref("@LootDealsIndia")
    b = parse_channel_ref("https://t.me/LootDealsIndia")
    assert a is not None and b is not None
    assert (a.kind, a.value) == (b.kind, b.value) == ("username", "lootdealsindia")
    pub = parse_channel_ref("https://t.me/s/AmazonDeals24x7")
    assert pub is not None and pub.kind == "username" and pub.value == "amazondeals24x7"

    inv1 = parse_channel_ref("https://t.me/+AbCdEf_123-xyz")
    assert inv1 is not None and inv1.kind == "invite" and inv1.value == "AbCdEf_123-xyz"

    inv2 = parse_channel_ref("https://t.me/joinchat/LegacyHash99")
    assert inv2 is not None and inv2.kind == "invite" and inv2.value == "LegacyHash99"

    folder = parse_channel_ref("https://t.me/addlist/DlnylnqlnYBjYWM1")
    assert folder is not None and folder.kind == "addlist" and folder.value == "DlnylnqlnYBjYWM1"

    num = parse_channel_ref("-1001987654321")
    assert num is not None and num.kind == "numeric_id" and num.value == "-1001987654321"

    assert parse_channel_ref("https://t.me/share/url?url=x") is None
    assert parse_channel_ref("") is None


def test_extract_full_message_text_appends_hidden_links():
    entities = [
        SimpleNamespace(url="https://www.flipkart.com/p/itm1?pid=ABC"),
        SimpleNamespace(url="https://www.flipkart.com/p/itm1?pid=ABC"),  # duplicate ignored
        SimpleNamespace(url="https://www.amazon.in/dp/B0ALREADY1"),
    ]
    out = extract_full_message_text("Buy now https://www.amazon.in/dp/B0ALREADY1", entities)
    assert out.count("https://www.flipkart.com/p/itm1?pid=ABC") == 1
    assert out.count("https://www.amazon.in/dp/B0ALREADY1") == 1


def test_build_ingest_payload_and_expire_detection():
    ts = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
    payload = build_ingest_payload(
        raw_text="Samsung SSD ₹4,299",
        chat_id=_normalize_telethon_channel_id(123456789),
        chat_title="Loot Deals",
        message_id=42,
        posted_at=ts,
    )
    assert payload["source_type"] == "telegram_userbot"
    assert payload["source_chat_id"] == "-100123456789"
    assert payload["source_message_id"] == "42"
    assert payload["source_name"] == "Loot Deals"

    assert is_expired_edit("EXPIRED! Deal over now") is True
    assert is_expired_edit("Price dropped to ₹3,999") is False


def test_source_crud_and_deal_expire_api(client: TestClient):
    headers = {"X-API-Key": "test-ingest-key"}
    created = client.post(
        "/api/v1/sources",
        headers=headers,
        json={
            "name": "Private Loot Channel",
            "source_type": "telegram_userbot",
            "identifier": "https://t.me/+SecretInvite123",
        },
    )
    assert created.status_code == 201
    sid = created.json()["id"]

    active = client.get(
        "/api/v1/sources",
        params={"source_type": "telegram_userbot", "active_only": True},
        headers=headers,
    ).json()
    assert len(active) == 1

    # Pause source
    patched = client.patch(f"/api/v1/sources/{sid}", json={"is_active": False}, headers=headers)
    assert patched.status_code == 200
    assert patched.json()["is_active"] is False

    # Re-enable then soft-delete
    client.patch(f"/api/v1/sources/{sid}", json={"is_active": True}, headers=headers)
    assert client.delete(f"/api/v1/sources/{sid}", headers=headers).status_code == 204
    assert (
        client.get("/api/v1/sources", params={"active_only": True}, headers=headers).json() == []
    )

    # Ingest a deal then mark it expired via /deals/expire
    client.post(
        "/api/v1/ingest/deals",
        headers=headers,
        json={
            "raw_text": "Sony WH-1000XM5 ₹19,999 https://www.amazon.in/dp/B0XM512345",
            "source_chat_id": "-100999888",
            "source_message_id": "77",
        },
    )
    exp = client.post(
        "/api/v1/deals/expire",
        headers=headers,
        json={"source_chat_id": "-100999888", "source_message_id": "77"},
    ).json()
    assert exp["found"] is True
    assert exp["is_expired"] is True


def test_bulk_source_import_auto_names_and_deduplicates(client: TestClient):
    headers = {"X-API-Key": "test-admin-key"}
    res = client.post(
        "/api/v1/sources/bulk",
        headers=headers,
        json={
            "identifiers": "@ExtraPe, https://t.me/extrape\nhttps://t.me/+MyPrivateHash99\nnot-a-valid-link",
            "source_type": "telegram_userbot",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["added_count"] == 2
    names = {item["name"] for item in body["added"]}
    assert "@extrape" in names
    assert "Private (MyPrivat)" in names
    assert "https://t.me/extrape" in body["skipped_existing"]
    assert body["invalid"] == ["not-a-valid-link"]
