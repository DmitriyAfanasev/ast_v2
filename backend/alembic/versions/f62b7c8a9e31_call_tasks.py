"""Добавляет групповые задачи на звонок к отправленным КП."""

import sqlalchemy as sa
from alembic import op

revision = "f62b7c8a9e31"
down_revision = "c92e18ab4301"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Сохраняет старые задания обратной связи без изменения их сроков и статусов."""
    op.add_column("mail_feedback", sa.Column("call_message_id", sa.BigInteger()))
    op.add_column("mail_feedback", sa.Column("call_chat", sa.Text()))
    op.add_column(
        "mail_feedback",
        sa.Column("call_dirty", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    """Удаляет реквизиты групповых задач, сохраняя историю предложений."""
    op.drop_column("mail_feedback", "call_dirty")
    op.drop_column("mail_feedback", "call_chat")
    op.drop_column("mail_feedback", "call_message_id")
