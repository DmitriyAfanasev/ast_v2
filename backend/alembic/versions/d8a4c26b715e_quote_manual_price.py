"""Store the manually entered final price with a quote.

Revision ID: d8a4c26b715e
Revises: 1b72df0e091a
"""

import sqlalchemy as sa
from alembic import op

revision = "d8a4c26b715e"
down_revision = "1b72df0e091a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет хранение ручной цены КП."""
    op.add_column("quotes", sa.Column("manual_price_rub", sa.Numeric(12, 2), nullable=True))
    op.create_check_constraint(
        "ck_quotes_manual_price_rub",
        "quotes",
        "manual_price_rub > 0 AND manual_price_rub <= 9999999999.99",
    )


def downgrade() -> None:
    """Отменяет добавление ручной цены КП."""
    op.drop_constraint("ck_quotes_manual_price_rub", "quotes", type_="check")
    op.drop_column("quotes", "manual_price_rub")
