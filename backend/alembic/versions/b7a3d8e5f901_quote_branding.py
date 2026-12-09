"""Сохраняет вариант оформления КП.

Revision ID: b7a3d8e5f901
Revises: e2f8a1b3c4d5
"""

import sqlalchemy as sa
from alembic import op

revision = "b7a3d8e5f901"
down_revision = "e2f8a1b3c4d5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет оформление с фирменным значением для прежних заявок."""
    op.add_column("quotes", sa.Column("branding", sa.Text(), nullable=False, server_default="ast"))
    op.create_check_constraint("ck_quotes_branding", "quotes", "branding IN ('ast', 'anonymous')")


def downgrade() -> None:
    """Удаляет настройку оформления."""
    op.drop_constraint("ck_quotes_branding", "quotes", type_="check")
    op.drop_column("quotes", "branding")
