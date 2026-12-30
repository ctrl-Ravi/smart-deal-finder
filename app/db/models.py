from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    display_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notifications_paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    receive_all_deals: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Empty list = ALL platforms; e.g. ["amazon", "flipkart"] filters All Unique Deals per user
    all_deals_platforms: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    quiet_start_hour: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quiet_end_hour: Mapped[int | None] = mapped_column(Integer, nullable=True)
    daily_alert_limit: Mapped[int | None] = mapped_column(Integer, default=None, nullable=True)
    cap_unlimited_override: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    referral_code: Mapped[str | None] = mapped_column(String(24), unique=True, index=True, nullable=True)
    cap_notice_sent_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    identities: Mapped[list[UserIdentity]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    wishlists: Mapped[list[Wishlist]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class UserIdentity(Base):
    __tablename__ = "user_identities"
    __table_args__ = (
        UniqueConstraint("channel_type", "external_id", name="uq_identity_channel_external"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    channel_type: Mapped[str] = mapped_column(String(32), nullable=False)  # telegram, whatsapp, web
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    username: Mapped[str | None] = mapped_column(String(120), nullable=True)
    is_reachable: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    user: Mapped[User] = relationship(back_populates="identities")


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (
        UniqueConstraint("source_type", "identifier", name="uq_source_type_identifier"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    identifier: Mapped[str] = mapped_column(String(150), nullable=False)
    default_platform: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Wishlist(Base):
    __tablename__ = "wishlists"
    __table_args__ = (
        Index("ix_wishlists_active_price", "is_active", "max_price"),
        Index("ix_wishlists_active_brand", "is_active", "brand"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    product_name: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(255), nullable=False)
    required_tokens: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    exclude_tokens: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    allow_accessories: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    brand: Mapped[str | None] = mapped_column(String(64), nullable=True)
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attributes: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    strict_attributes: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    min_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    max_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    min_discount_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    preferred_platforms: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="INR", nullable=False)
    fuzzy_threshold: Mapped[int] = mapped_column(Integer, default=78, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    user: Mapped[User] = relationship(back_populates="wishlists")


class Deal(Base):
    __tablename__ = "deals"
    __table_args__ = (
        UniqueConstraint("source_chat_id", "source_message_id", name="uq_deal_source_chat_msg"),
        Index("ix_deals_dedup_key_created", "dedup_key", "created_at"),
        Index("ix_deals_raw_hash_created", "raw_hash", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id", ondelete="SET NULL"), nullable=True)
    source_chat_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    raw_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    product_name: Mapped[str] = mapped_column(String(300), nullable=False)
    normalized_title: Mapped[str] = mapped_column(String(300), nullable=False)
    brand: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attributes: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)

    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    original_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    discount_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), default="INR", nullable=False)
    merchant_platform: Mapped[str | None] = mapped_column(String(64), nullable=True)

    raw_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    canonical_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_product_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    image_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_type: Mapped[str | None] = mapped_column(String(24), nullable=True)
    wishlist_photo_file_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    listener_photo_file_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    affiliate_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    affiliate_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    affiliate_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    affiliate_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    affiliate_converted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    dedup_key: Mapped[str] = mapped_column(String(192), nullable=False)
    is_duplicate: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    duplicate_of_id: Mapped[int | None] = mapped_column(ForeignKey("deals.id", ondelete="SET NULL"), nullable=True)
    is_price_drop: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_expired: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    parse_status: Mapped[str] = mapped_column(String(32), default="ok", nullable=False)
    parse_confidence: Mapped[Decimal] = mapped_column(Numeric(4, 2), default=Decimal("1.00"), nullable=False)

    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("user_id", "deal_id", name="uq_notification_user_deal"),
        Index("ix_notifications_status_retry", "status", "next_retry_at"),
        Index("ix_notifications_user_dedup", "user_id", "dedup_key", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    deal_id: Mapped[int] = mapped_column(ForeignKey("deals.id", ondelete="CASCADE"), nullable=False)
    wishlist_id: Mapped[int | None] = mapped_column(ForeignKey("wishlists.id", ondelete="SET NULL"), nullable=True)

    channel_type: Mapped[str] = mapped_column(String(32), default="telegram", nullable=False)
    dedup_key: Mapped[str] = mapped_column(String(192), nullable=False)
    match_score: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("0.00"), nullable=False)
    match_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    status: Mapped[str] = mapped_column(String(24), default="pending", nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ForwardRule(Base):
    """Routes deals from one or more source channels into a destination channel via Listener Bot."""

    __tablename__ = "forward_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    # Empty list means ALL active sources
    source_ids: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)
    destination_chat_id: Mapped[str] = mapped_column(String(128), nullable=False)
    apply_affiliate: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    include_image: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    header_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    footer_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    blacklist_phrases: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    replace_rules: Mapped[dict[str, str]] = mapped_column(JSON, default=dict, nullable=False)
    skip_duplicates: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    require_converted_link: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Optional per-channel affiliate credentials (never returned raw by GET endpoints)
    custom_affiliaters_api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    custom_earnkaro_api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    custom_amazon_tag: Mapped[str | None] = mapped_column(String(64), nullable=True)
    custom_priority: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    forwarded_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_forwarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ForwardLog(Base):
    """Per-ForwardRule delivery log, channel-level dedup ledger, and unconverted-link draft queue."""

    __tablename__ = "forward_logs"
    __table_args__ = (
        Index("ix_forward_logs_rule_status_created", "rule_id", "status", "created_at"),
        Index("ix_forward_logs_rule_dedup_status", "rule_id", "dedup_key", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_id: Mapped[int] = mapped_column(ForeignKey("forward_rules.id", ondelete="CASCADE"), nullable=False, index=True)
    deal_id: Mapped[int | None] = mapped_column(ForeignKey("deals.id", ondelete="SET NULL"), nullable=True, index=True)
    dedup_key: Mapped[str] = mapped_column(String(192), nullable=False)
    normalized_title: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="draft", nullable=False)  # pending, sent, draft, failed, skipped
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    rendered_text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    raw_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    affiliate_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    affiliate_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    image_file_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UrlCache(Base):
    """Persistent cache for resolved shortened URLs (amzn.to, fkrt.site, etc.)."""

    __tablename__ = "url_cache"

    short_url: Mapped[str] = mapped_column(String(512), primary_key=True)
    resolved_url: Mapped[str] = mapped_column(Text, nullable=False)
    canonical_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    merchant_platform: Mapped[str | None] = mapped_column(String(64), nullable=True)
    external_product_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Referral(Base):
    """Tracks user referrals and time-limited daily All Unique Deals boosts."""

    __tablename__ = "referrals"
    __table_args__ = (
        Index("ix_referrals_referrer_status_exp", "referrer_id", "status", "expires_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    referrer_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    referred_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    status: Mapped[str] = mapped_column(String(24), default="pending", nullable=False)  # pending, rewarded
    bonus_amount: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    duration_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    activation_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)  # wishlist, all_unique_deals
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    awarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AppSetting(Base):
    """Persistent key-value platform settings (e.g. global Wishlist Bot replace/blacklist filters)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )
