"""Добавляет устойчивое состояние запроса обратной связи."""

import sqlalchemy as sa
from alembic import op

revision = "1f0a2b3c4d5e"
down_revision = "d47d52abc843"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создаёт очередь только для новых КП, без рассылки по старой истории."""
    op.create_table(
        "mail_feedback",
        sa.Column("mailbox", sa.Text(), primary_key=True),
        sa.Column("request_id", sa.Text(), primary_key=True),
        sa.Column("offer_id", sa.Text(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("followup_id", sa.Text()),
        sa.Column("message", sa.LargeBinary()),
        sa.Column("response_id", sa.Text()),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("mail_feedback_due", "mail_feedback", ["mailbox", "state", "due_at"])


def downgrade() -> None:
    """Удаляет состояние обратной связи, не затрагивая письма и КП."""
    op.drop_table("mail_feedback")
