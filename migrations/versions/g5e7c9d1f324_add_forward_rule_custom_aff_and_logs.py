"""add forward_rule custom affiliate fields and forward_logs draft/dedup table

Revision ID: g5e7c9d1f324
Revises: f4d6b8c0e213
Create Date: 2026-12-30 14:20:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "g5e7c9d1f324"
down_revision: Union[str, None] = "f4d6b8c0e213"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "forward_rules",
        sa.Column("require_converted_link", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column("forward_rules", sa.Column("custom_affiliaters_api_key", sa.Text(), nullable=True))
    op.add_column("forward_rules", sa.Column("custom_earnkaro_api_key", sa.Text(), nullable=True))
    op.add_column("forward_rules", sa.Column("custom_amazon_tag", sa.String(length=64), nullable=True))
    op.add_column("forward_rules", sa.Column("custom_priority", sa.String(length=64), nullable=True))

    op.create_table(
        "forward_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("rule_id", sa.Integer(), nullable=False),
        sa.Column("deal_id", sa.Integer(), nullable=True),
        sa.Column("dedup_key", sa.String(length=192), nullable=False),
        sa.Column("normalized_title", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("raw_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("rendered_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("raw_url", sa.Text(), nullable=True),
        sa.Column("affiliate_url", sa.Text(), nullable=True),
        sa.Column("affiliate_provider", sa.String(length=32), nullable=True),
        sa.Column("image_file_id", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["deal_id"], ["deals.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["rule_id"], ["forward_rules.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_forward_logs_rule_id", "forward_logs", ["rule_id"], unique=False)
    op.create_index("ix_forward_logs_deal_id", "forward_logs", ["deal_id"], unique=False)
    op.create_index(
        "ix_forward_logs_rule_status_created",
        "forward_logs",
        ["rule_id", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_forward_logs_rule_dedup_status",
        "forward_logs",
        ["rule_id", "dedup_key", "status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_forward_logs_rule_dedup_status", table_name="forward_logs")
    op.drop_index("ix_forward_logs_rule_status_created", table_name="forward_logs")
    op.drop_index("ix_forward_logs_deal_id", table_name="forward_logs")
    op.drop_index("ix_forward_logs_rule_id", table_name="forward_logs")
    op.drop_table("forward_logs")
    op.drop_column("forward_rules", "custom_priority")
    op.drop_column("forward_rules", "custom_amazon_tag")
    op.drop_column("forward_rules", "custom_earnkaro_api_key")
    op.drop_column("forward_rules", "custom_affiliaters_api_key")
    op.drop_column("forward_rules", "require_converted_link")
