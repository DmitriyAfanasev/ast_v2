"""Добавляет составляющие цены к истории почтовых КП."""

import sqlalchemy as sa
from alembic import op

revision = "d3a814cf27e9"
down_revision = "a6c0200d32ed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Оставляет старые КП без расчёта, поскольку параметры могли измениться."""
    op.add_column("mail_messages", sa.Column("vat_status", sa.Text()))
    for column in ("markup_rub", "applied_vat_rate", "added_vat_rub"):
        op.add_column("mail_messages", sa.Column(column, sa.Numeric()))


def downgrade() -> None:
    """Удаляет составляющие расчёта, сохраняя цены объявления и КП."""
    for column in ("markup_rub", "applied_vat_rate", "added_vat_rub", "vat_status"):
        op.drop_column("mail_messages", column)
