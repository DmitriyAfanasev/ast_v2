"""Цена и город объявления на момент подготовки почтового КП."""

import sqlalchemy as sa
from alembic import op

revision = "a6c102b9e842"
down_revision = "fb2478c51c09"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Сохраняет новые сведения без пересчёта истории по сегодняшним объявлениям."""
    op.add_column("mail_messages", sa.Column("listing_price_rub", sa.Numeric()))
    op.add_column("mail_messages", sa.Column("listing_city", sa.Text()))


def downgrade() -> None:
    """Удаляет дополнительные поля объявления, оставляя цены КП и ссылки."""
    op.drop_column("mail_messages", "listing_city")
    op.drop_column("mail_messages", "listing_price_rub")
