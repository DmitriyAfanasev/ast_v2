"""Store the selected listing URL with a mail response.

Revision ID: 1b72df0e091a
Revises: e9fe977b2f47
"""

import sqlalchemy as sa
from alembic import op

revision = "1b72df0e091a"
down_revision = "e9fe977b2f47"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет хранение ссылки выбранного объявления."""
    op.add_column("mail_messages", sa.Column("listing_url", sa.Text(), nullable=True))


def downgrade() -> None:
    """Отменяет добавление ссылки выбранного объявления."""
    op.drop_column("mail_messages", "listing_url")
