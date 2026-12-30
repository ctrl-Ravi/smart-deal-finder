from __future__ import annotations

from functools import lru_cache
from typing import Dict, List, Set

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "Smart Deal Finder"
    environment: str = "development"
    log_level: str = "INFO"

    # Database
    database_url: str = "sqlite:///./deal_finder.db"
    database_direct_url: str = ""
    db_pool_size: int = 5
    db_max_overflow: int = 5

    # Auth: comma-separated "name:key:scope1|scope2"
    api_keys: str = "local-dev:change-me-dev-key:admin|ingest|bot"
    allow_unauthenticated_dev: bool = False

    # Telegram Bots
    listener_bot_token: str = ""
    listener_webhook_secret: str = ""
    wishlist_bot_token: str = ""
    wishlist_bot_username: str = "tdfwishlistbot"
    wishlist_webhook_secret: str = ""
    listener_allowed_chat_ids: str = ""
    auto_dispatch_notifications: bool = True

    # Affiliate Converters (always convert_only)
    affiliaters_api_key: str = ""
    affiliaters_endpoint: str = "https://app-api.affiliaters.in/api/converter/public"
    affiliaters_rate_limit_per_min: int = 55

    earnkaro_api_key: str = ""
    earnkaro_endpoint: str = "https://ekaro-api.affiliaters.in/api/converter/public"
    earnkaro_rate_limit_per_min: int = 55

    affiliate_priority_amazon: str = "earnkaro,affiliaters"
    affiliate_priority_default: str = "earnkaro,affiliaters"
    # Optional direct Amazon Associates tag (disabled globally by default so ALL Amazon links go via EarnKaro/Affiliaters;
    # set ENABLE_GLOBAL_AMAZON_DIRECT=true to re-enable globally, or configure custom_amazon_tag per ForwardRule)
    amazon_associate_tag: str = ""
    enable_global_amazon_direct: bool = False
    affiliate_timeout_seconds: float = 12.0
    affiliate_circuit_cooldown_seconds: int = 60

    # Optional Telegram chat ID to notify admins on critical errors (401/inactive affiliate plan)
    admin_telegram_chat_id: str = ""
    # Fast non-blocking ingest: return 200 OK immediately after matching & enqueueing, convert/send in background
    fast_ingest_mode: bool = False

    # Shortlink Resolver (SSRF-safe, cached in Postgres url_cache)
    enable_shortlink_resolver: bool = True
    shortlink_timeout_seconds: float = 6.0
    shortlink_max_redirects: int = 6
    shortlink_cache_ttl_days: int = 30

    # Dedup & Matching
    dedup_window_hours: int = 48
    price_drop_min_delta: float = 50.0
    price_drop_min_percent: float = 2.0
    raw_hash_window_minutes: int = 60
    default_fuzzy_threshold: int = 78
    memory_dedup_cache_size: int = 500
    # When False (default), each unique deal is sent strictly ONCE to Wishlist Bot (no 2nd copy when a photo version arrives later).
    enable_photo_upgrade_resend: bool = False

    # Outbox & Background Sweeper
    outbox_max_retries: int = 5
    outbox_batch_size: int = 25
    telegram_send_concurrency: int = 15
    outbox_sweep_interval_seconds: int = 10
    enable_outbox_sweeper: bool = True
    media_dir: str = "./media"
    media_cleanup_hours: int = 24

    # Render Free Tier helpers (optional keep-alive /health ping + single-container embedded userbot)
    render_external_url: str = ""
    keep_alive_interval_seconds: int = 300
    embed_userbot: bool = False

    @field_validator("database_url", "database_direct_url")
    @classmethod
    def normalize_postgres_url(cls, value: str) -> str:
        # Render/Neon often provide postgres:// or postgresql://; SQLAlchemy + psycopg3 expects postgresql+psycopg://
        if value.startswith("postgres://"):
            return "postgresql+psycopg://" + value[len("postgres://") :]
        if value.startswith("postgresql://") and "+psycopg" not in value:
            return "postgresql+psycopg://" + value[len("postgresql://") :]
        return value

    def parsed_api_keys(self) -> Dict[str, tuple[str, Set[str]]]:
        """Returns {secret_key: (client_name, set_of_scopes)}."""
        mapping: Dict[str, tuple[str, Set[str]]] = {}
        for entry in self.api_keys.split(","):
            item = entry.strip()
            if not item:
                continue
            parts = item.split(":")
            if len(parts) != 3:
                continue
            name, secret, scopes_raw = parts
            if not secret:
                continue
            scopes = {s.strip().lower() for s in scopes_raw.split("|") if s.strip()}
            mapping[secret] = (name.strip(), scopes)
        return mapping

    def priority_for_platform(self, platform: str | None) -> List[str]:
        raw = (
            self.affiliate_priority_amazon
            if (platform or "").lower() == "amazon"
            else self.affiliate_priority_default
        )
        return [p.strip().lower() for p in raw.split(",") if p.strip()]

    def allowed_listener_chat_ids(self) -> Set[str]:
        return {c.strip() for c in self.listener_allowed_chat_ids.split(",") if c.strip()}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
