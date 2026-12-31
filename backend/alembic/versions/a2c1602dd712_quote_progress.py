"""Persist direct quote progress and timing.

Revision ID: a2c1602dd712
Revises: f6b9b853716e
"""

import sqlalchemy as sa
from alembic import op

revision = "a2c1602dd712"
down_revision = "f6b9b853716e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет хранение этапа подготовки КП."""
    op.add_column("quotes", sa.Column("processing_stage", sa.Text(), nullable=True))
    for column in ("processing_started_at", "search_finished_at", "processing_finished_at"):
        op.add_column("quotes", sa.Column(column, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Отменяет добавление этапа подготовки КП."""
    for column in (
        "processing_finished_at",
        "search_finished_at",
        "processing_started_at",
        "processing_stage",
    ):
        op.drop_column("quotes", column)
