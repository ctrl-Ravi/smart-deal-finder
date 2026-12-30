"""add deals normalized_title btree index, user all_deals_platforms, and forward_logs retry cols

Revision ID: h6f8d0e2a435
Revises: g5e7c9d1f324
Create Date: 2026-12-30 14:58:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "h6f8d0e2a435"
down_revision: Union[str, None] = "g5e7c9d1f324"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index("ix_deals_normalized_title", "deals", ["normalized_title"], unique=False)
    op.add_column(
        "users",
        sa.Column("all_deals_platforms", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
    )
    op.add_column(
        "forward_logs",
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "forward_logs",
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_forward_logs_status_retry",
        "forward_logs",
        ["status", "next_retry_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_forward_logs_status_retry", table_name="forward_logs")
    op.drop_column("forward_logs", "next_retry_at")
    op.drop_column("forward_logs", "retry_count")
    op.drop_column("users", "all_deals_platforms")
    op.drop_index("ix_deals_normalized_title", table_name="deals")
