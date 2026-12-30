from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.services.affiliate import AffiliateConverter


@pytest.mark.asyncio
async def test_amazon_direct_tag_skips_external_apis(test_settings: Settings):
    test_settings.enable_global_amazon_direct = True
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


@pytest.mark.asyncio
async def test_amazon_direct_tag_works_for_resolved_shortlink(test_settings: Settings):
    test_settings.enable_global_amazon_direct = True
    test_settings.amazon_associate_tag = "topdeal035-21"
    conv = AffiliateConverter(test_settings)

    res = await conv.convert_deal(
        raw_text="Tata Grand Coffee 200g ₹317\nBuy: https://amzn.to/4DD71ho",
        raw_url="https://amzn.to/4DD71ho",
        platform="amazon",
        canonical_url="https://www.amazon.in/dp/B0COFFEE99",
        external_product_id="B0COFFEE99",
    )
    assert res.converted is True
    assert res.provider == "amazon_direct"
    assert res.url == "https://www.amazon.in/dp/B0COFFEE99?tag=topdeal035-21"
    assert res.converted_text is not None
    assert "https://www.amazon.in/dp/B0COFFEE99?tag=topdeal035-21" in res.converted_text
    assert "https://amzn.to/4DD71ho" not in res.converted_text


def test_link_amazon_recognized_as_amazon_shortener():
    from app.services.normalizer import detect_platform, is_shortener_url

    assert detect_platform("https://link.amazon/B0761Tzwj") == "amazon"
    assert is_shortener_url("https://link.amazon/B0761Tzwj") is True
    assert is_shortener_url("https://amzn.asia/d/abc123") is True
    assert is_shortener_url("https://myntra.bitIy.in/uk4Zg8i") is True
    assert is_shortener_url("https://amzlinks.in/B06VAujWC") is True
    assert is_shortener_url("https://ddime.in/ictQ") is True
    assert is_shortener_url("https://any-unknown-shortener.xyz/abc") is True
    assert is_shortener_url("https://www.amazon.in/dp/B0GY8W3MKL") is False


@pytest.mark.asyncio
async def test_resolver_falls_back_to_get_and_stops_on_asin(db_session, test_settings: Settings, monkeypatch):
    import httpx
    import respx
    from app.services.url_resolver import resolve_shortlink_cached

    monkeypatch.setattr("app.services.url_resolver.is_safe_public_url", lambda _u: True)
    with respx.mock:
        respx.head("https://link.amazon/B06VAujWC").mock(return_value=httpx.Response(404))
        respx.get("https://link.amazon/B06VAujWC").mock(
            return_value=httpx.Response(302, headers={"location": "https://amzlinks.in/B06VAujWC"})
        )
        respx.head("https://amzlinks.in/B06VAujWC").mock(
            return_value=httpx.Response(
                302,
                headers={"location": "https://www.amazon.in/dp/B0GY8W3MKL?tag=dbee-21"},
            )
        )
        resolved = await resolve_shortlink_cached(db_session, "https://link.amazon/B06VAujWC", test_settings)
        assert resolved is not None
        assert resolved.merchant_platform == "amazon"
        assert resolved.external_product_id == "B0GY8W3MKL"


@pytest.mark.asyncio
async def test_amazon_direct_multi_link_post_tags_all_links(test_settings: Settings):
    test_settings.enable_global_amazon_direct = True
    test_settings.amazon_associate_tag = "topdealrank-21"
    conv = AffiliateConverter(test_settings)

    raw = (
        "iFFALCON 75\" TV @53,374\nhttps://amzn.to/4AK2fM7\n\n"
        "iFFALCON 40\" TV @17,990\nhttps://amzn.to/4B5Cirp"
    )
    res = await conv.convert_deal(
        raw_text=raw,
        raw_url="https://amzn.to/4AK2fM7",
        platform="amazon",
        resolved_asins={
            "https://amzn.to/4AK2fM7": "B0TV75AAAA",
            "https://amzn.to/4B5Cirp": "B0TV40BBBB",
        },
    )
    assert res.converted is True
    assert res.provider == "amazon_direct"
    assert res.url == "https://www.amazon.in/dp/B0TV75AAAA?tag=topdealrank-21"
    assert res.converted_text is not None
    assert "https://www.amazon.in/dp/B0TV75AAAA?tag=topdealrank-21" in res.converted_text
    assert "https://www.amazon.in/dp/B0TV40BBBB?tag=topdealrank-21" in res.converted_text
    assert "amzn.to" not in res.converted_text


@pytest.mark.asyncio
async def test_amazon_direct_tags_non_product_claim_page_and_strips_competitor_tag(test_settings: Settings):
    test_settings.enable_global_amazon_direct = True
    test_settings.amazon_associate_tag = "topdealrank-21"
    conv = AffiliateConverter(test_settings)

    claim_url = "https://www.amazon.in/ax/claim?arb=6e5c03b3-c926-4106-8a1a-e935665469b7&tag=aad0-21"
    res = await conv.convert_deal(
        raw_text="Amazon Now Get Rs.100 Cashback\nhttps://amzn.to/4AUjryJ",
        raw_url="https://amzn.to/4AUjryJ",
        platform="amazon",
        resolved_urls={"https://amzn.to/4AUjryJ": claim_url},
    )
    assert res.converted is True
    assert res.provider == "amazon_direct"
    assert res.url is not None
    assert "arb=6e5c03b3-c926-4106-8a1a-e935665469b7" in res.url
    assert "tag=topdealrank-21" in res.url
    assert "tag=aad0-21" not in res.url
    assert "https://amzn.to/4AUjryJ" not in (res.converted_text or "")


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
