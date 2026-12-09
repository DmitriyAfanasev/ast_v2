"""Добавляет поле профиля для каждого контакта и дневной счётчик КП."""

import sqlalchemy as sa
from alembic import op

revision = "a7d692be3f41"
down_revision = "c3f8d206a491"
branch_labels = None
depends_on = None

PROFILE_COLUMNS = ("first_name", "last_name", "middle_name", "phone", "telegram", "max_contact")


def upgrade() -> None:
    """Оставляет профили существующих аккаунтов пустыми и создаёт счётчик."""
    for column in PROFILE_COLUMNS:
        op.add_column("auth_users", sa.Column(column, sa.Text(), nullable=True))
    op.create_table(
        "quote_daily_usage",
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("auth_users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("local_date", sa.Date(), primary_key=True),
        sa.Column("used", sa.Integer(), nullable=False),
        sa.CheckConstraint("used > 0", name="ck_quote_daily_usage_positive"),
    )


def downgrade() -> None:
    """Удаляет контакты и счётчик квоты."""
    op.drop_table("quote_daily_usage")
    for column in reversed(PROFILE_COLUMNS):
        op.drop_column("auth_users", column)
