"""Оставляет телефон и почту лизинг-менеджера только в заявке."""

import sqlalchemy as sa
from alembic import op

revision = "f2ace690db15"
down_revision = "d11b4e78c6f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Удаляет шаблоны из профилей и поле почты компании из заявок."""
    for column in ("company_email", "manager_phone", "manager_email"):
        op.drop_column("auth_users", column)
    op.drop_column("quotes", "company_email")


def downgrade() -> None:
    """Восстанавливает структуру удалённых полей с пустыми значениями."""
    for column in ("company_email", "manager_phone", "manager_email"):
        op.add_column("auth_users", sa.Column(column, sa.Text(), nullable=True))
    op.add_column("quotes", sa.Column("company_email", sa.Text(), nullable=True))
