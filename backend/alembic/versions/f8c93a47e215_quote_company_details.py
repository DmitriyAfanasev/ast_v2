"""Добавляет выбор страницы с реквизитами АСТ для КП по ссылке."""

import sqlalchemy as sa
from alembic import op

revision = "f8c93a47e215"
down_revision = "f68c70cd224b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Сохраняет одностраничный формат для ранее созданных заявок."""
    op.add_column(
        "quotes",
        sa.Column(
            "include_company_details",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    """Удаляет признак добавления реквизитов, сохраняя готовые PDF."""
    op.drop_column("quotes", "include_company_details")
