"""Store custom equipment options with a quote.

Revision ID: e2f8a1b3c4d5
Revises: a6fe970814ec
"""

import sqlalchemy as sa
from alembic import op

revision = "e2f8a1b3c4d5"
down_revision = "a6fe970814ec"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет хранение оснащения в КП."""
    op.add_column("quotes", sa.Column("equipment", sa.JSON(), nullable=True))


def downgrade() -> None:
    """Отменяет добавление оснащения в КП."""
    op.drop_column("quotes", "equipment")
