"""Связывает уведомление об ответе с сообщением о КП в Telegram."""

import sqlalchemy as sa
from alembic import op

revision = "2a1b3c4d5e6f"
down_revision = "1f0a2b3c4d5e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Сохраняет ID отправленного сообщения и связь обратной связи с заявкой."""
    op.add_column("mail_feedback", sa.Column("telegram_message_id", sa.BigInteger()))
    op.add_column("telegram_outbox", sa.Column("reply_to_request_id", sa.Text()))


def downgrade() -> None:
    """Удаляет связь сообщений, оставляя историю писем и уведомления."""
    op.drop_column("telegram_outbox", "reply_to_request_id")
    op.drop_column("mail_feedback", "telegram_message_id")
