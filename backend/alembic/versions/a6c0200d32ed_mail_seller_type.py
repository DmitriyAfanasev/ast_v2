"""Сохраняет тип продавца выбранного объявления для сотрудников."""

import sqlalchemy as sa
from alembic import op

revision = "a6c0200d32ed"
down_revision = "f62b7c8a9e31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Оставляет тип продавца пустым у ранее подготовленных предложений."""
    op.add_column("mail_messages", sa.Column("seller_type", sa.Text(), nullable=True))


def downgrade() -> None:
    """Удаляет только сведения о типе продавца из истории почты."""
    op.drop_column("mail_messages", "seller_type")
