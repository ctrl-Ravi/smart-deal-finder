"""add deals.raw_html to preserve Telegram bold/strikethrough/italic formatting

Revision ID: i7a9e1c3b546
Revises: h6f8d0e2a435
Create Date: 2026-12-30 16:33:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "i7a9e1c3b546"
down_revision: Union[str, None] = "h6f8d0e2a435"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("deals", sa.Column("raw_html", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("deals", "raw_html")
