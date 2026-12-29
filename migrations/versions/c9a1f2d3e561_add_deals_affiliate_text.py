"""add deals affiliate_text column

Revision ID: c9a1f2d3e561
Revises: b8f3d1e2c450
Create Date: 2026-12-28 16:36:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c9a1f2d3e561"
down_revision: Union[str, None] = "b8f3d1e2c450"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("deals", sa.Column("affiliate_text", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("deals", "affiliate_text")
