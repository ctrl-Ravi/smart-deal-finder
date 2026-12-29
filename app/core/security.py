from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Callable, Set

from fastapi import Depends, Header, HTTPException, status

from app.core.config import Settings, get_settings


@dataclass(frozen=True)
class AuthenticatedClient:
    name: str
    scopes: Set[str]


def require_scope(*required_scopes: str) -> Callable[..., AuthenticatedClient]:
    """FastAPI dependency validating X-API-Key against configured scoped keys."""
    needed = {s.lower() for s in required_scopes}

    def _verify(
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
        settings: Settings = Depends(get_settings),
    ) -> AuthenticatedClient:
        if settings.allow_unauthenticated_dev and settings.environment.lower() != "production":
            return AuthenticatedClient(name="dev-unauth", scopes={"admin", "ingest", "bot"})

        if not x_api_key:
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
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid API key",
            )

        if "admin" not in matched_client.scopes and not (matched_client.scopes & needed):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"API key lacks required scope(s): {sorted(needed)}",
            )

        return matched_client

    return _verify


def verify_webhook_secret(expected: str, received: str | None) -> bool:
    """Constant-time check for Telegram X-Telegram-Bot-Api-Secret-Token."""
    if not expected:
        return True
    if not received:
        return False
    return hmac.compare_digest(expected, received)
