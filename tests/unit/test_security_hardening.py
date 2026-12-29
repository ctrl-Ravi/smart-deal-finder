from __future__ import annotations

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import clear_auth_rate_limits, verify_webhook_secret
from app.main import create_app


def test_verify_webhook_secret_fails_closed_in_production():
    assert verify_webhook_secret("", None, is_production=True) is False
    assert verify_webhook_secret("", "anything", is_production=True) is False
    assert verify_webhook_secret("my-secret", None, is_production=True) is False
    assert verify_webhook_secret("my-secret", "wrong", is_production=True) is False
    assert verify_webhook_secret("my-secret", "my-secret", is_production=True) is True
    # Dev/test may still omit secret when explicitly non-production
    assert verify_webhook_secret("", None, is_production=False) is True


def test_production_hides_docs_and_sets_security_headers():
    prod_settings = Settings(
        environment="production",
        database_url="sqlite:///:memory:",
        api_keys="admin:super-secret-admin-key:admin",
        listener_webhook_secret="l-sec",
        wishlist_webhook_secret="w-sec",
    )
    app = create_app(prod_settings)
    with TestClient(app) as tc:
        assert tc.get("/docs").status_code == 404
        assert tc.get("/redoc").status_code == 404
        assert tc.get("/openapi.json").status_code == 404

        admin_resp = tc.get("/admin")
        assert admin_resp.status_code == 200
        assert admin_resp.headers["x-frame-options"] == "DENY"
        assert admin_resp.headers["x-content-type-options"] == "nosniff"
        assert admin_resp.headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in admin_resp.headers["content-security-policy"]
        assert "strict-transport-security" in admin_resp.headers
        assert "safeHttpUrl" in admin_resp.text


def test_auth_brute_force_rate_limit_returns_429(client: TestClient):
    clear_auth_rate_limits()
    headers = {"X-API-Key": "definitely-wrong-key", "X-Forwarded-For": "203.0.113.55"}
    for _ in range(10):
        resp = client.get("/api/v1/admin/overview", headers=headers)
        assert resp.status_code == 401
    blocked = client.get("/api/v1/admin/overview", headers=headers)
    assert blocked.status_code == 429
    # Different IP is unaffected
    other = client.get(
        "/api/v1/admin/overview",
        headers={"X-API-Key": "test-admin-key", "X-Forwarded-For": "203.0.113.99"},
    )
    assert other.status_code == 200
    clear_auth_rate_limits()
