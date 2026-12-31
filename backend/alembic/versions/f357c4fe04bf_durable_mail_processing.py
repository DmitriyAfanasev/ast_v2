"""Persist mail work before advancing the IMAP cursor.

Revision ID: f357c4fe04bf
Revises: a2c1602dd712
"""

import sqlalchemy as sa
from alembic import op

revision = "f357c4fe04bf"
down_revision = "a2c1602dd712"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет хранение состояния обработки почты."""
    op.add_column("mail_messages", sa.Column("processing_claim", sa.Uuid(), nullable=True))
    op.add_column("mail_messages", sa.Column("incoming_references", sa.Text(), nullable=True))
    op.add_column("mail_messages", sa.Column("incoming_automated", sa.Boolean(), nullable=True))
    op.add_column("mail_messages", sa.Column("incoming_parse_error", sa.Boolean(), nullable=True))
    op.create_index(
        "mail_messages_pending_processing",
        "mail_messages",
        ["mailbox", "validity", "uid"],
        postgresql_where=sa.text("status = 'pending_processing'"),
    )


def downgrade() -> None:
    """Отменяет добавление состояния обработки почты."""
    op.drop_index("mail_messages_pending_processing", table_name="mail_messages")
    op.execute(
        "UPDATE mail_messages SET status = 'failed_or_delivery_unknown', "
        "processing_error = 'Обработка письма прервана. Требуется ручная проверка.' "
        "WHERE status = 'pending_processing' OR processing_claim IS NOT NULL"
    )
    op.drop_column("mail_messages", "incoming_parse_error")
    op.drop_column("mail_messages", "incoming_automated")
    op.drop_column("mail_messages", "incoming_references")
    op.drop_column("mail_messages", "processing_claim")
