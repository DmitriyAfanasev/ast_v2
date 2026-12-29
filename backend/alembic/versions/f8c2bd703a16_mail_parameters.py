"""Хранение извлечённых параметров до добавления условий поиска."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f8c2bd703a16"
down_revision = "d2e1a714bc09"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Оставляет исходные параметры архивных заявок неизвестными."""
    op.add_column("mail_messages", sa.Column("extracted_parameters", JSONB()))


def downgrade() -> None:
    """Удаляет только снимки распознанных параметров."""
    op.drop_column("mail_messages", "extracted_parameters")
