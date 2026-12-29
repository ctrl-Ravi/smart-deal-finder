from __future__ import annotations

import json

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.affiliate import AffiliateConverter


@pytest.mark.asyncio
@respx.mock
async def test_amazon_routes_to_affiliaters_first_with_convert_only(test_settings: Settings):
    test_settings.affiliate_priority_amazon = "affiliaters,earnkaro"
    route = respx.post(test_settings.affiliaters_endpoint).mock(
        return_value=httpx.Response(
            200,
            json={"success": 1, "data": "https://amzn.to/3xYzAbC", "randomPostID": "abc123"},
        )
    )
    ek_route = respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "https://ekaro.in/enkr123"})
    )

    conv = AffiliateConverter(test_settings)
    res = await conv.convert_url("https://www.amazon.in/dp/B0CR7Z1234", platform="amazon")

    assert res.converted is True
    assert res.provider == "affiliaters"
    assert res.url == "https://amzn.to/3xYzAbC"
    assert route.call_count == 1
    assert ek_route.call_count == 0
    sent_body = json.loads(route.calls[0].request.content)
    assert sent_body["convert_option"] == "convert_only"
    assert route.calls[0].request.headers["authorization"] == "Bearer aff-test-key"


@pytest.mark.asyncio
@respx.mock
async def test_flipkart_routes_to_earnkaro_first_and_falls_back_on_unsupported(test_settings: Settings):
    ek_route = respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(
            400,
            json={"error": 1, "message": "We could not locate an affiliate URL to send. Please verify if the seller is available on the EarnKaro website."},
        )
    )
    aff_route = respx.post(test_settings.affiliaters_endpoint).mock(
        return_value=httpx.Response(200, json={"success": 1, "data": "Check https://fktr.in/fallback123"})
    )

    conv = AffiliateConverter(test_settings)
    res = await conv.convert_url("https://www.flipkart.com/p/itm123?pid=MOB1", platform="flipkart")

    assert res.converted is True
    assert res.provider == "affiliaters"
    assert res.url == "https://fktr.in/fallback123"
    assert ek_route.call_count == 1
    assert aff_route.call_count == 1
    # Unsupported-store 400 should NOT trip EarnKaro's circuit breaker
    assert conv.provider_status()["earnkaro"]["circuit_open"] is False


@pytest.mark.asyncio
@respx.mock
async def test_429_opens_circuit_breaker_and_gracefully_falls_back(test_settings: Settings):
    test_settings.affiliate_priority_amazon = "affiliaters,earnkaro"
    aff_route = respx.post(test_settings.affiliaters_endpoint).mock(
        return_value=httpx.Response(429, json={"error": 1, "message": "Too many requests from this API key"})
    )
    ek_route = respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(400, json={"error": 1, "message": "Url not found in post!"})
    )

    conv = AffiliateConverter(test_settings)
    res1 = await conv.convert_url("https://www.amazon.in/dp/B011111111", platform="amazon")
    assert res1.converted is False
    assert res1.provider == "none"
    assert res1.url == "https://www.amazon.in/dp/B011111111"
    assert conv.provider_status()["affiliaters"]["circuit_open"] is True
    assert aff_route.call_count == 1

    # Second call should skip Affiliaters while circuit is open
    await conv.convert_url("https://www.amazon.in/dp/B022222222", platform="amazon")
    assert aff_route.call_count == 1
    assert ek_route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_inactive_plan_400_and_401_open_circuit_breaker(test_settings: Settings):
    test_settings.affiliate_priority_amazon = "affiliaters,earnkaro"
    respx.post(test_settings.affiliaters_endpoint).mock(
        return_value=httpx.Response(400, json={"error": 1, "message": "You don't have any active plan"})
    )
    respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(401, json={"error": 1, "message": "Please authenticate"})
    )

    conv = AffiliateConverter(test_settings)
    res = await conv.convert_url("https://www.amazon.in/dp/B033333333", platform="amazon")
    assert res.converted is False
    assert conv.provider_status()["affiliaters"]["circuit_open"] is True
    assert conv.provider_status()["earnkaro"]["circuit_open"] is True


@pytest.mark.asyncio
@respx.mock
async def test_multi_link_deal_converts_all_links_in_one_call(test_settings: Settings):
    ek_route = respx.post(test_settings.earnkaro_endpoint).mock(
        return_value=httpx.Response(
            200,
            json={
                "success": 1,
                "data": (
                    "Myntra | Sweatshirts under 599- https://myntr.it/EK1\n"
                    "Jeans under 649- https://myntr.it/EK2"
                ),
            },
        )
    )
    raw = (
        "Myntra | Sweatshirts under 599- https://myntr.in/RAW1\n"
        "Jeans under 649- https://myntr.in/RAW2"
    )
    conv = AffiliateConverter(test_settings)
    res = await conv.convert_deal(raw_text=raw, raw_url="https://myntr.in/RAW1", platform="myntra")
    assert res.converted is True
    assert res.provider == "earnkaro"
    assert ek_route.call_count == 1
    assert "https://myntr.it/EK1" in (res.converted_text or "")
    assert "https://myntr.it/EK2" in (res.converted_text or "")
    assert "RAW1" not in (res.converted_text or "")
    assert "RAW2" not in (res.converted_text or "")
