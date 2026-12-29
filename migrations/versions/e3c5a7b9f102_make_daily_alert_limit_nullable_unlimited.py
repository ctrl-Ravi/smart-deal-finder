"""make daily_alert_limit nullable for unlimited alerts

Revision ID: e3c5a7b9f102
Revises: d2b4e6f8a901
Create Date: 2026-12-28 17:20:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e3c5a7b9f102"
down_revision: Union[str, None] = "d2b4e6f8a901"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "users",
        "daily_alert_limit",
        existing_type=sa.Integer(),
        nullable=True,
        server_default=None,
    )
    op.execute(sa.text("UPDATE users SET daily_alert_limit = NULL"))


def downgrade() -> None:
    op.execute(sa.text("UPDATE users SET daily_alert_limit = 50 WHERE daily_alert_limit IS NULL"))
    op.alter_column(
        "users",
        "daily_alert_limit",
        existing_type=sa.Integer(),
        nullable=False,
    )
