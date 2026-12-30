from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class UserCreate(BaseModel):
    display_name: str | None = None
    channel_type: str = "telegram"
    external_id: str
    username: str | None = None


class UserPreferencesUpdate(BaseModel):
    notifications_paused: bool | None = None
    receive_all_deals: bool | None = None
    all_deals_platforms: list[str] | None = None
    quiet_start_hour: int | None = Field(default=None, ge=0, le=23)
    quiet_end_hour: int | None = Field(default=None, ge=0, le=23)
    daily_alert_limit: int | None = Field(default=None, ge=1)
    cap_unlimited_override: bool | None = None


class CapSettingsUpdate(BaseModel):
    global_daily_cap: int | None = Field(default=None, ge=1)
    referral_bonus_per_day: int = Field(default=100, ge=1, le=10000)
    referral_bonus_days: int = Field(default=30, ge=1, le=365)
    reset_user_overrides: bool = False


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    display_name: str | None
    is_active: bool
    notifications_paused: bool
    receive_all_deals: bool
    all_deals_platforms: list[str] = Field(default_factory=list)
    quiet_start_hour: int | None
    quiet_end_hour: int | None
    daily_alert_limit: int | None
    cap_unlimited_override: bool = False
    referral_code: str | None = None
    created_at: datetime


class SourceCreate(BaseModel):
    name: str | None = None
    source_type: str = "telegram_userbot"
    identifier: str
    default_platform: str | None = None


class BulkSourceCreate(BaseModel):
    identifiers: str = Field(min_length=1, description="Comma-, space-, or newline-separated channel links/@usernames")
    source_type: str = "telegram_userbot"
    default_platform: str | None = None


class SourceUpdate(BaseModel):
    name: str | None = None
    default_platform: str | None = None
    is_active: bool | None = None


class SourceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    source_type: str
    identifier: str
    default_platform: str | None
    is_active: bool
    last_message_id: str | None


class WishlistCreate(BaseModel):
    user_id: int
    product_name: str = Field(min_length=2, max_length=255)
    min_price: Decimal | None = Field(default=None, gt=0)
    max_price: Decimal | None = Field(default=None, gt=0)
    min_discount_percent: Decimal | None = Field(default=None, gt=0, le=100)
    brand: str | None = None
    category: str | None = None
    exclude_tokens: list[str] = Field(default_factory=list)
    preferred_platforms: list[str] = Field(default_factory=list)
    attributes: dict[str, str] = Field(default_factory=dict)
    strict_attributes: bool = False
    allow_accessories: bool = False
    fuzzy_threshold: int = Field(default=78, ge=40, le=100)


class WishlistUpdate(BaseModel):
    product_name: str | None = Field(default=None, min_length=2, max_length=255)
    min_price: Decimal | None = Field(default=None, gt=0)
    max_price: Decimal | None = Field(default=None, gt=0)
    min_discount_percent: Decimal | None = Field(default=None, gt=0, le=100)
    brand: str | None = None
    exclude_tokens: list[str] | None = None
    preferred_platforms: list[str] | None = None
    attributes: dict[str, str] | None = None
    strict_attributes: bool | None = None
    allow_accessories: bool | None = None
    fuzzy_threshold: int | None = Field(default=None, ge=40, le=100)
    is_active: bool | None = None


class WishlistResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    product_name: str
    normalized_name: str
    required_tokens: list[str]
    exclude_tokens: list[str]
    allow_accessories: bool
    brand: str | None
    category: str | None
    attributes: dict[str, Any]
    strict_attributes: bool
    min_price: Decimal | None
    max_price: Decimal | None
    min_discount_percent: Decimal | None
    preferred_platforms: list[str]
    fuzzy_threshold: int
    is_active: bool


class DealIngestRequest(BaseModel):
    raw_text: str = Field(min_length=1)
    raw_html: str | None = None
    source_id: int | None = None
    source_type: str | None = None
    source_identifier: str | None = None
    source_name: str | None = None
    source_chat_id: str | None = None
    source_message_id: str | None = None
    posted_at: datetime | None = None
    # Optional structured overrides
    product_name: str | None = None
    price: Decimal | None = Field(default=None, gt=0)
    original_price: Decimal | None = Field(default=None, gt=0)
    discount_percent: Decimal | None = Field(default=None, gt=0, le=100)
    brand: str | None = None
    category: str | None = None
    platform: str | None = None
    url: str | None = None
    image_base64: str | None = None
    media_type: str | None = None
    dispatch_now: bool | None = None


class DealResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    source_id: int | None
    product_name: str
    normalized_title: str
    brand: str | None
    model_key: str | None
    category: str | None
    attributes: dict[str, Any]
    price: Decimal | None
    original_price: Decimal | None
    discount_percent: Decimal | None
    merchant_platform: str | None
    raw_url: str | None
    canonical_url: str | None
    external_product_id: str | None
    affiliate_url: str | None
    affiliate_provider: str | None
    image_path: str | None = None
    media_type: str | None = None
    dedup_key: str
    is_duplicate: bool
    duplicate_of_id: int | None
    is_price_drop: bool
    is_expired: bool
    parse_status: str
    parse_confidence: Decimal


class DealIngestResponse(BaseModel):
    status: str
    dedup_reason: str
    matched_count: int
    notifications_enqueued: int
    matched_users: list[int]
    affiliate_converted: bool
    affiliate_provider: str | None
    dispatched: dict[str, int] | None = None
    deal: DealResponse


class DryRunEvaluation(BaseModel):
    wishlist_id: int
    user_id: int
    matched: bool
    score: Decimal
    match_reason: str
    reject_reason: str | None


class DryRunResponse(BaseModel):
    parsed: dict[str, Any]
    evaluations: list[DryRunEvaluation]


class ClaimRequest(BaseModel):
    channel_type: str = "telegram"
    limit: int = Field(default=25, ge=1, le=200)


class AckRequest(BaseModel):
    status: str = Field(pattern="^(sent|retry|failed)$")
    error_message: str | None = None
    retry_after_seconds: int | None = Field(default=None, ge=1, le=3600)
    user_blocked: bool = False


class DealExpireRequest(BaseModel):
    source_chat_id: str
    source_message_id: str


class ForwardRuleCreate(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    source_ids: list[int] = Field(default_factory=list)
    destination_chat_id: str = Field(min_length=1, max_length=128)
    apply_affiliate: bool = True
    include_image: bool = True
    header_text: str | None = None
    footer_text: str | None = None
    blacklist_phrases: list[str] = Field(default_factory=list)
    replace_rules: dict[str, str] = Field(default_factory=dict)
    skip_duplicates: bool = True
    require_converted_link: bool = True
    custom_affiliaters_api_key: str | None = None
    custom_earnkaro_api_key: str | None = None
    custom_amazon_tag: str | None = None
    custom_priority: str | None = None


class ForwardRuleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=150)
    source_ids: list[int] | None = None
    destination_chat_id: str | None = Field(default=None, min_length=1, max_length=128)
    apply_affiliate: bool | None = None
    include_image: bool | None = None
    header_text: str | None = None
    footer_text: str | None = None
    blacklist_phrases: list[str] | None = None
    replace_rules: dict[str, str] | None = None
    skip_duplicates: bool | None = None
    require_converted_link: bool | None = None
    custom_affiliaters_api_key: str | None = None
    custom_earnkaro_api_key: str | None = None
    custom_amazon_tag: str | None = None
    custom_priority: str | None = None
    is_active: bool | None = None


class ForwardRuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    source_ids: list[int]
    destination_chat_id: str
    apply_affiliate: bool
    include_image: bool
    header_text: str | None
    footer_text: str | None
    blacklist_phrases: list[str]
    replace_rules: dict[str, str]
    skip_duplicates: bool
    require_converted_link: bool = True
    has_custom_affiliaters_key: bool = False
    has_custom_earnkaro_key: bool = False
    custom_amazon_tag: str | None = None
    custom_priority: str | None = None
    is_active: bool
    forwarded_count: int
    last_forwarded_at: datetime | None
    created_at: datetime


class ForwardDraftPublishRequest(BaseModel):
    rendered_text: str | None = None
