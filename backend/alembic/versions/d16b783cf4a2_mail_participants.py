"""Сохраняет участников переписки до подготовки ответа с КП."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "d16b783cf4a2"
down_revision = "f8c93a47e215"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет адреса участников, оставляя прежние заявки без списка копий."""
    op.add_column("mail_messages", sa.Column("incoming_participants", ARRAY(sa.Text())))


def downgrade() -> None:
    """Удаляет список участников, сохраняя уже сформированные ответы в очереди."""
    op.drop_column("mail_messages", "incoming_participants")
