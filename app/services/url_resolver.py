from __future__ import annotations

import ipaddress
import logging
import socket
from dataclasses import dataclass
from datetime import timedelta, timezone
from urllib.parse import urljoin, urlparse

import httpx
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.base import utcnow
from app.db.models import UrlCache
from app.services.normalizer import (
    canonicalize_url,
    detect_platform,
    extract_external_product_id,
    is_shortener_url,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResolvedUrl:
    resolved_url: str
    canonical_url: str | None
    merchant_platform: str | None
    external_product_id: str | None
    from_cache: bool


def is_safe_public_url(url: str) -> bool:
    """Strict SSRF guard: allow only http(s) URLs resolving to public global IPs."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False

    host = parsed.hostname.lower().strip()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False

    # If hostname is already an IP literal
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False

    if not infos:
        return False

    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


async def resolve_shortlink_cached(
    db: Session,
    url: str | None,
    settings: Settings,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> ResolvedUrl | None:
    """
    Resolve shortened deal URLs (amzn.to, fkrt.site, myntr.it, etc.) safely with DB caching.
    Returns None if disabled, not a shortener, unsafe, or resolution fails.
    """
    if not url or not settings.enable_shortlink_resolver or not is_shortener_url(url):
        return None

    clean_key = url.strip()[:512]
    now = utcnow()

    cached = db.get(UrlCache, clean_key)
    if cached is not None:
        exp = cached.expires_at
        if exp is None or (exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)) > now:
            return ResolvedUrl(
                resolved_url=cached.resolved_url,
                canonical_url=cached.canonical_url,
                merchant_platform=cached.merchant_platform,
                external_product_id=cached.external_product_id,
                from_cache=True,
            )

    if not is_safe_public_url(clean_key):
        logger.warning("Blocked unsafe shortlink host: %s", clean_key)
        return None

    current = clean_key
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=settings.shortlink_timeout_seconds,
        follow_redirects=False,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )

    try:
        for _ in range(max(1, settings.shortlink_max_redirects)):
            if not is_safe_public_url(current):
                break
            # Stop early as soon as we land on a direct store page with an ASIN/PID (saves 1 hop!)
            cur_plat = detect_platform(current)
            if cur_plat in ("amazon", "flipkart") and extract_external_product_id(current, cur_plat):
                break

            loc: str | None = None
            try:
                resp = await client.head(current)
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                else:
                    # Many shorteners (e.g. link.amazon, amzlinks.in) only redirect on GET
                    async with client.stream("GET", current) as get_resp:
                        if get_resp.status_code in (301, 302, 303, 307, 308):
                            loc = get_resp.headers.get("location")
            except httpx.HTTPError:
                try:
                    async with client.stream("GET", current) as get_resp:
                        if get_resp.status_code in (301, 302, 303, 307, 308):
                            loc = get_resp.headers.get("location")
                except httpx.HTTPError:
                    break

            if not loc:
                break
            nxt = urljoin(current, loc.strip())
            if not is_safe_public_url(nxt):
                logger.warning("Stopped redirect to non-public host: %s", nxt)
                break
            current = nxt
    finally:
        if owns_client:
            await client.aclose()

    if current == clean_key:
        return None

    canon = canonicalize_url(current)
    plat = detect_platform(current)
    ext_id = extract_external_product_id(canon or current, plat)
    expires_at = now + timedelta(days=max(1, settings.shortlink_cache_ttl_days))

    if cached is None:
        db.add(
            UrlCache(
                short_url=clean_key,
                resolved_url=current,
                canonical_url=canon,
                merchant_platform=plat,
                external_product_id=ext_id,
                created_at=now,
                expires_at=expires_at,
            )
        )
    else:
        cached.resolved_url = current
        cached.canonical_url = canon
        cached.merchant_platform = plat
        cached.external_product_id = ext_id
        cached.expires_at = expires_at
    db.flush()

    return ResolvedUrl(
        resolved_url=current,
        canonical_url=canon,
        merchant_platform=plat,
        external_product_id=ext_id,
        from_cache=False,
    )
