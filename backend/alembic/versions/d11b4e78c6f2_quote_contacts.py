"""Добавляет шаблон контактов в профиль и сохраняет контакты конкретного КП."""

import sqlalchemy as sa
from alembic import op

revision = "d11b4e78c6f2"
down_revision = "a7d692be3f41"
branch_labels = None
depends_on = None

CONTACT_COLUMNS = ("company_email", "manager_phone", "manager_email")


def upgrade() -> None:
    """Добавляет необязательные контакты к существующим профилям и заявкам."""
    for table in ("auth_users", "quotes"):
        for column in CONTACT_COLUMNS:
            op.add_column(table, sa.Column(column, sa.Text(), nullable=True))


def downgrade() -> None:
    """Удаляет сохранённые контакты из профилей и заявок."""
    for table in ("quotes", "auth_users"):
        for column in reversed(CONTACT_COLUMNS):
            op.drop_column(table, column)
