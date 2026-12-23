"""Сохраняет параметры почтовых КП и очередь уведомлений Telegram."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "fb2478c51c09"
down_revision = "abe9c6470df1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет необязательные поля без пересылки старых писем в Telegram."""
    op.add_column("mail_messages", sa.Column("offer_vehicle", sa.Text()))
    op.add_column("mail_messages", sa.Column("search_summary", sa.Text()))
    op.add_column("mail_messages", sa.Column("offer_price_rub", sa.Numeric()))
    op.create_table(
        "telegram_outbox",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("mailbox", sa.Text(), nullable=False),
        sa.Column("chat_id", sa.Text(), nullable=False),
        sa.Column("report_day", sa.Date()),
        sa.Column("parts", ARRAY(sa.Text())),
        sa.Column(
            "next_attempt", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("mailbox", "chat_id", "report_day"),
    )
    op.create_index(
        "telegram_due",
        "telegram_outbox",
        ["mailbox", "chat_id", "next_attempt"],
        postgresql_where=sa.text("parts IS NOT NULL"),
    )


def downgrade() -> None:
    """Удаляет очередь Telegram и дополнительные сведения, сохраняя исходные КП."""
    op.drop_table("telegram_outbox")
    op.drop_column("mail_messages", "offer_price_rub")
    op.drop_column("mail_messages", "search_summary")
    op.drop_column("mail_messages", "offer_vehicle")
