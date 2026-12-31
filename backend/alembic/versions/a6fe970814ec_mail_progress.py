"""Persist mail request preparation stages and timing.

Revision ID: a6fe970814ec
Revises: f357c4fe04bf
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a6fe970814ec"
down_revision = "f357c4fe04bf"
branch_labels = None
depends_on = None

TIMESTAMPS = (
    "processing_started_at",
    "processing_finished_at",
    "search_started_at",
    "search_finished_at",
)


def upgrade() -> None:
    """Добавляет хранение прогресса почтовой заявки."""
    op.add_column("mail_messages", sa.Column("processing_stage", sa.Text(), nullable=True))
    op.add_column("mail_messages", sa.Column("search_providers", postgresql.JSONB(), nullable=True))
    for column in TIMESTAMPS:
        op.add_column("mail_messages", sa.Column(column, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Отменяет добавление прогресса почтовой заявки."""
    for column in reversed(TIMESTAMPS):
        op.drop_column("mail_messages", column)
    op.drop_column("mail_messages", "search_providers")
    op.drop_column("mail_messages", "processing_stage")
