from __future__ import annotations

import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.services.affiliate import AffiliateConverter, verify_links_converted
from app.services.forwarder import clear_channel_dedup_cache

ADMIN_HEADERS = {"X-API-Key": "test-admin-key"}
INGEST_HEADERS = {"X-API-Key": "test-ingest-key"}


@pytest.mark.asyncio
async def test_flipkart_pid_never_becomes_amazon_link(test_settings: Settings):
    # Even if direct Amazon tagging is enabled, a Flipkart URL/PID MUST NEVER turn into amazon.in/dp/...
    test_settings.enable_global_amazon_direct = True
    test_settings.amazon_associate_tag = "topdealrank-21"
    test_settings.earnkaro_api_key = ""
    test_settings.affiliaters_api_key = ""
    conv = AffiliateConverter(test_settings)

    fk_url = "https://www.flipkart.com/samsung-akg/p/itmfaf2667?pid=ACCGKZHFJAZZTXHY"
    res = await conv.convert_deal(
        raw_text=f"Samsung AKG Earphones ₹999\n{fk_url}",
        raw_url=fk_url,
        platform="flipkart",
        canonical_url=fk_url,
        external_product_id="B0FAKEASIN",
    )
    assert res.provider != "amazon_direct"
    assert "amazon" not in (res.url or "").lower()
    assert "amazon" not in (res.converted_text or "").lower()


@pytest.mark.asyncio
@respx.mock
async def test_global_amazon_link_goes_through_earnkaro_not_direct_tag(test_settings: Settings):
    # Default enable_global_amazon_direct is False -> EarnKaro/Affiliaters converts Amazon even if tag is set!
    assert test_settings.enable_global_amazon_direct is False
    test_settings.amazon_associate_tag = "topdealrank-21"
    ek_route = respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "https://ekaro.in/enkr123"})
    )
    conv = AffiliateConverter(test_settings)
    res = await conv.convert_deal(
        raw_text="Sony Headphones ₹2,999\nhttps://www.amazon.in/dp/B0SONY1234",
        raw_url="https://www.amazon.in/dp/B0SONY1234",
        platform="amazon",
    )
    assert ek_route.call_count == 1
    assert res.provider == "earnkaro"
    assert res.url == "https://ekaro.in/enkr123"


def test_verify_links_converted_rejects_unchanged_and_missing():
    ok, reason = verify_links_converted("Free gift card no link", "Free gift card no link", provider="earnkaro", converted=True)
    assert (ok, reason) == (False, "no_url_in_post")

    ok, reason = verify_links_converted("Deal https://ddime.in/ictQ", "Deal https://ddime.in/ictQ", provider="earnkaro", converted=True)
    assert (ok, reason) == (False, "link_not_changed")

    ok, reason = verify_links_converted("Deal https://ddime.in/ictQ", "Deal https://ekaro.in/abc", provider="none", converted=False)
    assert (ok, reason) == (False, "affiliate_conversion_failed")

    ok, reason = verify_links_converted("Deal https://amzn.to/abc", "Deal https://ekaro.in/xyz", provider="earnkaro", converted=True)
    assert (ok, reason) == (True, None)


@respx.mock
def test_unconverted_held_in_draft_custom_rule_keys_masked_and_channel_dedup(
    client: TestClient,
    test_settings: Settings,
):
    clear_channel_dedup_cache()
    test_settings.enable_shortlink_resolver = False

    # Create a rule with custom EarnKaro key + draft gate ON
    rule = client.post(
        "/api/v1/forward-rules",
        headers=ADMIN_HEADERS,
        json={
            "name": "Partner Channel",
            "source_ids": [],
            "destination_chat_id": "-100555666",
            "apply_affiliate": True,
            "require_converted_link": True,
            "custom_earnkaro_api_key": "SUPER-SECRET-PARTNER-EK-KEY",
            "custom_priority": "earnkaro,affiliaters",
            "skip_duplicates": True,
        },
    ).json()
    # Raw secret key must NEVER be exposed in response
    assert "custom_earnkaro_api_key" not in rule
    assert "SUPER-SECRET-PARTNER-EK-KEY" not in json.dumps(rule)
    assert rule["has_custom_earnkaro_key"] is True
    assert rule["require_converted_link"] is True

    # Global EK returns unchanged link for unsupported deal -> held in Draft!
    ek_calls: list[httpx.Request] = []

    def _ek_handler(request: httpx.Request) -> httpx.Response:
        ek_calls.append(request)
        body = json.loads(request.content)
        if "ddime.in" in body["deal"]:
            return httpx.Response(400, json={"error": 1, "message": "not available"})
        return httpx.Response(200, json={"success": 1, "data": body["deal"].replace("https://amzn.to/OK1", "https://ekaro.in/PARTNER1")})

    respx.post(test_settings.earnkaro_endpoint).mock(side_effect=_ek_handler)
    respx.post(test_settings.affiliaters_endpoint).mock(
        return_value=httpx.Response(400, json={"error": 1, "message": "not available"})
    )
    listener_send = respx.post(f"https://api.telegram.org/bot{test_settings.listener_bot_token}/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )

    # 1. Unconverted deal -> NOT published, held as draft!
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "OAKTER BLDC Fan ₹1919\nhttps://ddime.in/ictQ"},
    )
    assert listener_send.call_count == 0
    drafts = client.get("/api/v1/forward-drafts", headers=ADMIN_HEADERS).json()
    assert len(drafts) == 1
    assert drafts[0]["reason"] == "affiliate_conversion_failed"

    # Manually edit link & publish draft!
    pub = client.post(
        f"/api/v1/forward-drafts/{drafts[0]['id']}/publish",
        headers=ADMIN_HEADERS,
        json={"rendered_text": "OAKTER BLDC Fan ₹1919\nhttps://ekaro.in/MANUAL1"},
    )
    assert pub.status_code == 200
    assert listener_send.call_count == 1
    assert "https://ekaro.in/MANUAL1" in listener_send.calls[0].request.content.decode("utf-8")

    # 2. Converted deal -> uses Partner's custom EK bearer token & posts once!
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "Sony WH-CH520 Headphones ₹3,999\nhttps://amzn.to/OK1"},
    )
    assert listener_send.call_count == 2
    partner_auth_calls = [r for r in ek_calls if r.headers.get("authorization") == "Bearer SUPER-SECRET-PARTNER-EK-KEY"]
    assert len(partner_auth_calls) >= 1
    assert "https://ekaro.in/PARTNER1" in listener_send.calls[1].request.content.decode("utf-8")

    # 3. Fuzzy reworded duplicate on same platform & price -> blocked by dedup!
    client.post(
        "/api/v1/ingest/deals",
        headers=INGEST_HEADERS,
        json={"raw_text": "Sony WH-CH520 Wireless Headphones at ₹3,999!\nhttps://amzn.to/DUP999"},
    )
    assert listener_send.call_count == 2
