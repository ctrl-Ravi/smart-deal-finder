from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.services.affiliate import AffiliateConverter


@pytest.mark.asyncio
async def test_amazon_direct_tag_skips_external_apis(test_settings: Settings):
    test_settings.amazon_associate_tag = "topdeal035-21"
    conv = AffiliateConverter(test_settings)

    res = await conv.convert_url(
        "https://www.amazon.in/Samsung-SSD/dp/B0CR7Z1234?tag=someoneelse-21",
        platform="amazon",
    )
    assert res.converted is True
    assert res.provider == "amazon_direct"
    assert res.url == "https://www.amazon.in/dp/B0CR7Z1234?tag=topdeal035-21"
    assert conv.provider_status()["amazon_direct"]["configured"] is True


def test_worker_heartbeat_surfaces_in_admin_overview(client: TestClient):
    hb = client.post(
        "/api/v1/worker/heartbeat",
        headers={"X-API-Key": "test-ingest-key"},
        json={"worker": "userbot_forwarder", "channels_monitored": 5, "meta": {"mode": "read_only"}},
    )
    assert hb.status_code == 200
    assert hb.json()["ok"] is True

    ov = client.get("/api/v1/admin/overview", headers={"X-API-Key": "test-admin-key"}).json()
    tel = ov["telemetry"]
    assert "avg_match_ms" in tel
    assert "avg_affiliate_ms" in tel
    workers = {w["worker"]: w for w in tel["workers"]}
    assert "userbot_forwarder" in workers
    assert workers["userbot_forwarder"]["online"] is True
    assert workers["userbot_forwarder"]["channels_monitored"] == 5
