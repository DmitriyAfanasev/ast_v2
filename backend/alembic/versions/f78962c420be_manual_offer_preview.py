"""Сохраняет позиции ручного подбора и подготовленные PDF до подтверждения."""

import sqlalchemy as sa
from alembic import op

revision = "f78962c420be"
down_revision = "b47f3a05ad62"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Оставляет ранее созданные задания в исходном режиме обработки."""
    op.add_column("mail_messages", sa.Column("review_groups", sa.Text()))
    op.add_column("mail_messages", sa.Column("manual_batch", sa.Text()))
    op.add_column("mail_messages", sa.Column("manual_pdfs", sa.ARRAY(sa.LargeBinary())))


def downgrade() -> None:
    """Возвращает незавершённые ручные задания к выбору без отправки писем."""
    op.execute(
        "UPDATE mail_messages SET status = 'no_offer', processing_claim = NULL, "
        "processing_stage = NULL WHERE manual_batch IS NOT NULL "
        "AND status IN ('pending_processing', 'processing')",
    )
    op.drop_column("mail_messages", "manual_pdfs")
    op.drop_column("mail_messages", "manual_batch")
    op.drop_column("mail_messages", "review_groups")
