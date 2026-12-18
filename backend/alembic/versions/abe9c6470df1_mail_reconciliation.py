"""Сохраняет ограничение повторной отправки и запрет повтора при частичной доставке."""

import sqlalchemy as sa
from alembic import op

revision = "abe9c6470df1"
down_revision = "d16b783cf4a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Включает сверку для существующих неподтверждённых ответов из очереди."""
    for name in ("resend_attempted", "manual_review"):
        op.add_column(
            "mail_pending_outgoing",
            sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    """Возвращает прежний режим ручной проверки всех неподтверждённых ответов."""
    op.drop_column("mail_pending_outgoing", "manual_review")
    op.drop_column("mail_pending_outgoing", "resend_attempted")
