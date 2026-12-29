from __future__ import annotations

from collections.abc import Generator
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import Settings, get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import create_app
from app.services.affiliate import AffiliateConverter
from app.services.dedup import MemoryDedupCache


@pytest.fixture()
def test_settings() -> Settings:
    return Settings(
        environment="test",
        database_url="sqlite:///:memory:",
        api_keys="admin-client:test-admin-key:admin,ingest-client:test-ingest-key:ingest,bot-client:test-bot-key:bot",
        listener_webhook_secret="listener-secret",
        wishlist_webhook_secret="wishlist-secret",
        listener_bot_token="123:LISTENER",
        wishlist_bot_token="456:WISHLIST",
        affiliaters_api_key="aff-test-key",
        earnkaro_api_key="ek-test-key",
        auto_dispatch_notifications=False,
        dedup_window_hours=48,
        price_drop_min_delta=50.0,
        price_drop_min_percent=2.0,
        raw_hash_window_minutes=60,
    )


@pytest.fixture()
def db_session() -> Generator[Session, None, None]:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def client(db_session: Session, test_settings: Settings) -> Generator[TestClient, None, None]:
    app = create_app(test_settings)
    app.state.memory_dedup_cache = MemoryDedupCache(max_size=200)
    app.state.affiliate_converter = AffiliateConverter(test_settings)

    def _override_db():
        yield db_session

    def _override_settings():
        return test_settings

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_settings] = _override_settings

    with TestClient(app) as tc:
        yield tc
