from __future__ import annotations

import hmac
import time
from collections import deque
from dataclasses import dataclass
from threading import Lock
from typing import Callable, Set

from fastapi import Depends, Header, HTTPException, Request, status

from app.core.config import Settings, get_settings

# Lightweight in-memory brute-force protection for failed auth attempts (zero Redis/DB overhead)
_AUTH_FAIL_WINDOW_SECONDS = 300.0
_AUTH_FAIL_MAX_ATTEMPTS = 10
_AUTH_FAIL_MAX_TRACKED_IPS = 2000
_fail_lock = Lock()
_failed_attempts: dict[str, deque[float]] = {}


def _client_ip(request: Request | None) -> str:
    if request is None:
        return "unknown"
    forwarded = request.headers.get("x-forwarded-for") or ""
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first[:64]
    return request.client.host if request.client else "unknown"


def _is_rate_limited(ip: str) -> bool:
    now = time.monotonic()
    cutoff = now - _AUTH_FAIL_WINDOW_SECONDS
    with _fail_lock:
        q = _failed_attempts.get(ip)
        if not q:
            return False
        while q and q[0] < cutoff:
            q.popleft()
        if not q:
            _failed_attempts.pop(ip, None)
            return False
        return len(q) >= _AUTH_FAIL_MAX_ATTEMPTS


def _record_auth_failure(ip: str) -> None:
    now = time.monotonic()
    cutoff = now - _AUTH_FAIL_WINDOW_SECONDS
    with _fail_lock:
        if ip not in _failed_attempts and len(_failed_attempts) >= _AUTH_FAIL_MAX_TRACKED_IPS:
            oldest = next(iter(_failed_attempts))
            _failed_attempts.pop(oldest, None)
        q = _failed_attempts.setdefault(ip, deque())
        while q and q[0] < cutoff:
            q.popleft()
        q.append(now)


def _clear_auth_failures(ip: str) -> None:
    with _fail_lock:
        _failed_attempts.pop(ip, None)


def clear_auth_rate_limits() -> None:
    """Helper for tests."""
    with _fail_lock:
        _failed_attempts.clear()


@dataclass(frozen=True)
class AuthenticatedClient:
    name: str
    scopes: Set[str]


def require_scope(*required_scopes: str) -> Callable[..., AuthenticatedClient]:
    """FastAPI dependency validating X-API-Key against configured scoped keys with brute-force throttling."""
    needed = {s.lower() for s in required_scopes}

    def _verify(
        request: Request,
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
        settings: Settings = Depends(get_settings),
    ) -> AuthenticatedClient:
        if settings.allow_unauthenticated_dev and settings.environment.lower() != "production":
            return AuthenticatedClient(name="dev-unauth", scopes={"admin", "ingest", "bot"})

        ip = _client_ip(request)
        if _is_rate_limited(ip):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed authentication attempts. Please wait a few minutes and try again.",
            )

        if not x_api_key:
            _record_auth_failure(ip)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing X-API-Key header",
            )

        keys = settings.parsed_api_keys()
        matched_client: AuthenticatedClient | None = None
        for secret, (name, scopes) in keys.items():
            if hmac.compare_digest(x_api_key, secret):
                matched_client = AuthenticatedClient(name=name, scopes=scopes)
                break

        if matched_client is None:
            _record_auth_failure(ip)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid API key",
            )

        _clear_auth_failures(ip)

        if "admin" not in matched_client.scopes and not (matched_client.scopes & needed):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"API key lacks required scope(s): {sorted(needed)}",
            )

        return matched_client

    return _verify


def verify_webhook_secret(
    expected: str,
    received: str | None,
    *,
    is_production: bool = False,
) -> bool:
    """Constant-time check for Telegram X-Telegram-Bot-Api-Secret-Token (fails closed in production)."""
    if not expected:
        return not is_production
    if not received:
        return False
    return hmac.compare_digest(expected, received)
