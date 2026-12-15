"""Вид документа, определённый при загрузке (documents.classification)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-15 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("classification", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("documents", "classification")
