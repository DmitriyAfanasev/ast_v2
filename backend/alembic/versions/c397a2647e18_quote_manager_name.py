"""Добавляет необязательное имя лизинг-менеджера в заявку на КП."""

import sqlalchemy as sa
from alembic import op

revision = "c397a2647e18"
down_revision = "f2ace690db15"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет поле подписи без изменения ранее сохранённых контактов."""
    op.add_column("quotes", sa.Column("manager_name", sa.Text(), nullable=True))


def downgrade() -> None:
    """Удаляет имя менеджера из заявки."""
    op.drop_column("quotes", "manager_name")
