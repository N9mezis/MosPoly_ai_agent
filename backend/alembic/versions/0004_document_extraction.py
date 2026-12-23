"""Полнота извлечения текста при загрузке (documents.extraction)

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-15 15:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("extraction", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("documents", "extraction")
