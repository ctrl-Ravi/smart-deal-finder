"""add postgres partial and trigram performance indexes

Revision ID: a7c9e2b4d110
Revises: 6d507a1a53d9
Create Date: 2026-12-28 14:46:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "a7c9e2b4d110"
down_revision: Union[str, None] = "6d507a1a53d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # Partial indexes keep hot lookup trees tiny & fast even at 100k+ rows
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_wishlists_active_only "
        "ON wishlists (max_price, brand) WHERE is_active = true"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_notifications_ready_outbox "
        "ON notifications (channel_type, next_retry_at, id) WHERE status = 'pending'"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_deals_non_dup_created "
        "ON deals (dedup_key, created_at DESC) WHERE is_duplicate = false"
    )
    # Optional pg_trgm GIN index for fast fuzzy product lookup (no-op if extension restricted)
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_deals_norm_title_trgm "
        "ON deals USING gin (normalized_title gin_trgm_ops)"
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    op.execute("DROP INDEX IF EXISTS ix_deals_norm_title_trgm")
    op.execute("DROP INDEX IF EXISTS ix_deals_non_dup_created")
    op.execute("DROP INDEX IF EXISTS ix_notifications_ready_outbox")
    op.execute("DROP INDEX IF EXISTS ix_wishlists_active_only")
