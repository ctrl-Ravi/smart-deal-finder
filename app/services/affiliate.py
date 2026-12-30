from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from threading import Lock

from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from app.core.config import Settings
from app.services.normalizer import detect_platform, extract_external_product_id, extract_urls

logger = logging.getLogger(__name__)

_AMAZON_DIRECT_STRIP_PARAMS: frozenset[str] = frozenset(
    {"tag", "ascsubtag", "linkcode", "linkid", "ref", "ref_"}
)


def _tag_amazon_url(target_url: str | None, tag: str, asin: str | None = None) -> str | None:
    """
    Build a direct Amazon Associates URL STRICTLY for verified amazon.in/amazon.com URLs.
    Never converts Flipkart/Myntra/other store URLs or PIDs into Amazon links!
    """
    if not target_url or not tag:
        return None
    try:
        parsed = urlparse(target_url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.")
    is_direct_amz = host in ("amazon.in", "amazon.com")
    is_resolved_amz_short = (
        detect_platform(target_url) == "amazon"
        and bool(asin and len(asin) == 10 and asin.isalnum() and asin.upper().startswith("B"))
    )
    if not is_direct_amz and not is_resolved_amz_short:
        return None
    if asin and len(asin) == 10 and asin.isalnum() and asin.upper().startswith("B"):
        out_host = host if is_direct_amz else "amazon.in"
        return f"https://www.{out_host}/dp/{asin.upper()}?tag={tag}"
    # If the URL itself contains /dp/<ASIN>, canonicalize it cleanly with our tag
    embedded_asin = extract_external_product_id(target_url, "amazon")
    if embedded_asin:
        return f"https://www.{host}/dp/{embedded_asin.upper()}?tag={tag}"
    qs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in _AMAZON_DIRECT_STRIP_PARAMS
    ]
    qs.append(("tag", tag))
    return urlunparse(parsed._replace(query=urlencode(qs)))


_STORE_FAMILY_TOKENS: dict[str, tuple[str, ...]] = {
    "amazon": ("amazon.", "amzn.", "amazn.", "amzlinks.", "link.amazon", "a.co", "ekaro.in", "bitli.in", "extp.in", "pwap.in", "clnk.in"),
    "flipkart": ("flipkart.", "fkrt.", "fktr.", "ekaro.in", "bitli.in", "extp.in", "pwap.in", "clnk.in"),
    "myntra": ("myntra.", "myntr.", "mynt.ro", "ekaro.in", "bitli.in", "extp.in", "pwap.in", "clnk.in"),
    "ajio": ("ajio.", "ajiio.", "ekaro.in", "bitli.in", "extp.in", "pwap.in", "clnk.in"),
}


def is_cross_store_mismatch(
    raw_url: str | None,
    converted_url: str | None,
    platform: str | None = None,
) -> bool:
    """
    Safety check: reject affiliate conversions that accidentally swap a known store
    to a DIFFERENT major store (e.g. Flipkart -> amazon.in/dp/...).
    """
    if not raw_url or not converted_url:
        return False
    src_plat = (platform or detect_platform(raw_url) or "").lower()
    if src_plat not in _STORE_FAMILY_TOKENS:
        return False
    dst_plat = (detect_platform(converted_url) or "").lower()
    if dst_plat in _STORE_FAMILY_TOKENS and dst_plat != src_plat:
        return True
    return False


def verify_links_converted(
    raw_text: str,
    converted_text: str | None,
    *,
    provider: str | None,
    converted: bool,
    platform: str | None = None,
) -> tuple[bool, str | None]:
    """
    Strict conversion gate for channel forwarding:
    Returns (True, None) ONLY if the post has at least one URL, conversion succeeded,
    no link swapped to a different major store, and NONE of the original URLs stayed unchanged.
    """
    orig_urls = list(dict.fromkeys(extract_urls(raw_text or "")))
    if not orig_urls:
        return False, "no_url_in_post"
    if not converted or not provider or provider == "none":
        return False, "affiliate_conversion_failed"
    final_text = converted_text or ""
    if not final_text.strip():
        return False, "empty_converted_text"
    final_urls = extract_urls(final_text)
    final_urls_low = {u.lower().rstrip(").,;:") for u in final_urls}
    for orig in orig_urls:
        if orig.lower().rstrip(").,;:") in final_urls_low:
            return False, "link_not_changed"
    # Pairwise cross-store check when URL counts match
    if len(orig_urls) == len(final_urls):
        for orig, conv in zip(orig_urls, final_urls):
            if is_cross_store_mismatch(orig, conv, platform=platform if len(orig_urls) == 1 else None):
                return False, "cross_store_mismatch"
    return True, None


@dataclass(frozen=True)
class AffiliateConversionResult:
    url: str | None
    provider: str  # "affiliaters", "earnkaro", "amazon_direct", or "none"
    converted: bool
    error: str | None = None
    converted_text: str | None = None


class _ProviderState:
    """In-memory sliding-window rate limiter + cooldown circuit breaker."""

    def __init__(self, name: str, endpoint: str, api_key: str, rate_limit_per_min: int) -> None:
        self.name = name
        self.endpoint = endpoint
        self.api_key = api_key
        self.rate_limit_per_min = max(1, rate_limit_per_min)
        self._timestamps: deque[float] = deque()
        self._cooldown_until: float = 0.0
        self._last_trip_reason: str | None = None
        self._lock = Lock()

    def is_configured(self) -> bool:
        return bool(self.api_key and self.endpoint)

    def can_call(self) -> tuple[bool, str | None]:
        now = time.monotonic()
        with self._lock:
            if now < self._cooldown_until:
                remaining = int(self._cooldown_until - now)
                return False, f"circuit_open({self._last_trip_reason}, {remaining}s left)"
            while self._timestamps and now - self._timestamps[0] >= 60.0:
                self._timestamps.popleft()
            if len(self._timestamps) >= self.rate_limit_per_min:
                return False, "local_rate_limit_reached"
            self._timestamps.append(now)
            return True, None

    def trip_circuit(self, cooldown_seconds: int, reason: str) -> None:
        with self._lock:
            self._cooldown_until = time.monotonic() + cooldown_seconds
            self._last_trip_reason = reason
            logger.warning("Affiliate provider '%s' circuit opened for %ss: %s", self.name, cooldown_seconds, reason)

    def reset_circuit(self) -> None:
        with self._lock:
            self._cooldown_until = 0.0
            self._last_trip_reason = None


class AffiliateConverter:
    """
    Smart dual-provider affiliate converter for:
      - Affiliaters: https://app-api.affiliaters.in/api/converter/public
      - EarnKaro (EK Affiliaters): https://ekaro-api.affiliaters.in/api/converter/public

    Guarantees:
      - ALWAYS sends convert_option="convert_only" (never auto-posts to external channels).
      - Platform-aware routing (Amazon -> Affiliaters first; Flipkart/Myntra/etc. -> EarnKaro first).
      - Safe fallback to next provider, then original raw_url if all fail.
      - Sliding-window rate limit + circuit breaker on 429 / 401 / inactive plan errors.
    """

    def __init__(self, settings: Settings, http_client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http_client = http_client
        self._providers: dict[str, _ProviderState] = {
            "affiliaters": _ProviderState(
                name="affiliaters",
                endpoint=settings.affiliaters_endpoint,
                api_key=settings.affiliaters_api_key,
                rate_limit_per_min=settings.affiliaters_rate_limit_per_min,
            ),
            "earnkaro": _ProviderState(
                name="earnkaro",
                endpoint=settings.earnkaro_endpoint,
                api_key=settings.earnkaro_api_key,
                rate_limit_per_min=settings.earnkaro_rate_limit_per_min,
            ),
        }

    def provider_status(self) -> dict[str, dict[str, object]]:
        now = time.monotonic()
        status = {
            name: {
                "configured": p.is_configured(),
                "endpoint": p.endpoint,
                "circuit_open": now < p._cooldown_until,
                "rate_limit_per_min": p.rate_limit_per_min,
            }
            for name, p in self._providers.items()
        }
        if self._settings.enable_global_amazon_direct and self._settings.amazon_associate_tag:
            status["amazon_direct"] = {
                "configured": True,
                "endpoint": f"tag={self._settings.amazon_associate_tag}",
                "circuit_open": False,
                "rate_limit_per_min": 999999,
            }
        return status

    async def convert_url(self, raw_url: str | None, platform: str | None = None) -> AffiliateConversionResult:
        res = await self.convert_deal(raw_text=raw_url or "", raw_url=raw_url, platform=platform)
        return res

    async def convert_deal(
        self,
        *,
        raw_text: str,
        raw_url: str | None,
        platform: str | None = None,
        canonical_url: str | None = None,
        external_product_id: str | None = None,
        resolved_asins: dict[str, str] | None = None,
        resolved_urls: dict[str, str] | None = None,
    ) -> AffiliateConversionResult:
        """
        Convert ALL product/store URLs inside raw_text in ONE single step:
          - If AMAZON_ASSOCIATE_TAG is set and ALL URLs resolve to Amazon ASINs or amazon.in/amazon.com pages
            (including /ax/claim, /b?node=..., /s?k=..., single OR multi-link!), tag every link directly
            with ?tag=<tag> (stripping competitor tags) in <1ms with zero external API calls.
          - Otherwise send full deal text to Affiliaters/EarnKaro in 1 API call.
        """
        urls = extract_urls(raw_text)
        unique_urls = list(dict.fromkeys(urls)) if urls else ([raw_url] if raw_url else [])
        primary_url = raw_url or (unique_urls[0] if unique_urls else None)
        if not primary_url and not unique_urls:
            return AffiliateConversionResult(url=None, provider="none", converted=False, error="no_url")

        # Optional direct Amazon Associates tagging — OFF globally by default so ALL Amazon links
        # go through EarnKaro/Affiliaters unless enabled globally or configured on a specific ForwardRule.
        if self._settings.enable_global_amazon_direct and self._settings.amazon_associate_tag and unique_urls:
            tag = self._settings.amazon_associate_tag.strip()
            direct_map: dict[str, str] = {}
            for u in unique_urls:
                resolved_target = (resolved_urls or {}).get(u)
                if not resolved_target and u == primary_url:
                    resolved_target = canonical_url or u
                candidate_url = resolved_target or u
                # Strictly verify the URL itself is actually amazon.in / amazon.com (never Flipkart/Myntra!)
                if detect_platform(candidate_url) != "amazon":
                    continue
                asin = (resolved_asins or {}).get(u) if detect_platform(candidate_url) == "amazon" else None
                if not asin and u == primary_url and (platform or "").lower() == "amazon":
                    asin = external_product_id or extract_external_product_id(canonical_url, "amazon")
                if not asin:
                    asin = extract_external_product_id(candidate_url, "amazon")
                tagged = _tag_amazon_url(candidate_url, tag, asin=asin)
                if tagged:
                    direct_map[u] = tagged

            if len(direct_map) == len(unique_urls):
                replaced_text = raw_text or ""
                for orig_u in sorted(direct_map.keys(), key=len, reverse=True):
                    replaced_text = replaced_text.replace(orig_u, direct_map[orig_u]) if replaced_text else direct_map[orig_u]
                primary_tagged = direct_map.get(primary_url or "") or next(iter(direct_map.values()))
                return AffiliateConversionResult(
                    url=primary_tagged,
                    provider="amazon_direct",
                    converted=True,
                    error=None,
                    converted_text=replaced_text or primary_tagged,
                )

        # Send full deal text when multiple links exist so ALL links are converted in 1 call!
        deal_payload = raw_text if len(unique_urls) >= 2 else (primary_url or raw_text)
        priority = self._settings.priority_for_platform(platform)
        errors: list[str] = []

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self._settings.affiliate_timeout_seconds)

        try:
            for provider_name in priority:
                state = self._providers.get(provider_name)
                if state is None or not state.is_configured():
                    continue

                allowed, skip_reason = state.can_call()
                if not allowed:
                    errors.append(f"{provider_name}:{skip_reason}")
                    continue

                converted_url, converted_full, err = await self._call_provider(client, state, deal_payload)
                if converted_url:
                    final_text = (
                        converted_full
                        if len(unique_urls) >= 2 and converted_full
                        else (raw_text.replace(primary_url, converted_url) if (raw_text and primary_url) else converted_url)
                    )
                    return AffiliateConversionResult(
                        url=converted_url,
                        provider=provider_name,
                        converted=True,
                        error=None,
                        converted_text=final_text,
                    )
                if err:
                    errors.append(f"{provider_name}:{err}")
        finally:
            if owns_client:
                await client.aclose()

        return AffiliateConversionResult(
            url=primary_url,
            provider="none",
            converted=False,
            error="; ".join(errors) if errors else "no_provider_configured",
            converted_text=None,
        )

    async def _call_provider(
        self,
        client: httpx.AsyncClient,
        state: _ProviderState,
        deal_text: str,
    ) -> tuple[str | None, str | None, str | None]:
        try:
            response = await client.post(
                state.endpoint,
                headers={
                    "Authorization": f"Bearer {state.api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "deal": deal_text,
                    "convert_option": "convert_only",
                },
                timeout=self._settings.affiliate_timeout_seconds,
            )
        except httpx.TimeoutException:
            return None, None, "timeout"
        except httpx.HTTPError as exc:
            return None, None, f"http_error:{type(exc).__name__}"

        try:
            payload = response.json()
        except ValueError:
            payload = {}

        message = str(payload.get("message") or response.text[:160]).strip()
        msg_low = message.lower()

        if response.status_code == 200 and payload.get("success") == 1 and payload.get("data"):
            converted_text = str(payload["data"])
            urls = extract_urls(converted_text)
            if urls:
                state.reset_circuit()
                return urls[0], converted_text, None
            return None, None, "no_url_in_provider_response"

        if response.status_code == 429:
            state.trip_circuit(self._settings.affiliate_circuit_cooldown_seconds, "429_rate_limit")
            return None, None, f"429:{message}"

        if response.status_code == 401:
            state.trip_circuit(max(300, self._settings.affiliate_circuit_cooldown_seconds), "401_auth")
            return None, None, f"401:{message}"

        if response.status_code == 400 and "active plan" in msg_low:
            state.trip_circuit(max(300, self._settings.affiliate_circuit_cooldown_seconds), "inactive_plan")
            return None, None, f"400:{message}"

        return None, None, f"{response.status_code}:{message}"
