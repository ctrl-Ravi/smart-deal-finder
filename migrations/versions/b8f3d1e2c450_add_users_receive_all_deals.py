"""add users receive_all_deals column

Revision ID: b8f3d1e2c450
Revises: a7c9e2b4d110
Create Date: 2026-12-28 16:12:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b8f3d1e2c450"
down_revision: Union[str, None] = "a7c9e2b4d110"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("receive_all_deals", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("users", "receive_all_deals")
