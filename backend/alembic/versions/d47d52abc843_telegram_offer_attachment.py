"""Привязка уведомления к сохранённому PDF почтового КП."""

import sqlalchemy as sa
from alembic import op

revision = "d47d52abc843"
down_revision = "a6c102b9e842"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Оставляет ранее поставленные в очередь сообщения без вложений."""
    op.add_column("telegram_outbox", sa.Column("pdf_message_id", sa.Text()))


def downgrade() -> None:
    """Убирает привязку, сохраняя текст уведомлений и PDF в истории почты."""
    op.drop_column("telegram_outbox", "pdf_message_id")
