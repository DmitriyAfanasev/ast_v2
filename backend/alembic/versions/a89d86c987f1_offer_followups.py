"""Добавляет журнал двух касаний, независимый от состояний звонка и старой очереди."""

import sqlalchemy as sa
from alembic import op

revision = "a89d86c987f1"
down_revision = "f78962c420be"
branch_labels = None
depends_on = None

TEXT_FIELDS = ("first_id", "second_id", "stop_reason", "followup_error")
DATES = ("first_at", "second_at", "stopped_at", "answer_at", "replacement_at", "error_at")


def upgrade() -> None:
    """Сохраняет старые задания без изменения их сроков и состояний."""
    for name in TEXT_FIELDS:
        op.add_column("mail_feedback", sa.Column(name, sa.Text()))
    for name in DATES:
        op.add_column("mail_feedback", sa.Column(name, sa.DateTime(timezone=True)))
    op.add_column(
        "mail_feedback", sa.Column("pause", sa.Boolean(), nullable=False, server_default="false")
    )


def downgrade() -> None:
    """Удаляет историю клиентских напоминаний, оставляя старую очередь и звонки."""
    for name in (*TEXT_FIELDS, *DATES, "pause"):
        op.drop_column("mail_feedback", name)
