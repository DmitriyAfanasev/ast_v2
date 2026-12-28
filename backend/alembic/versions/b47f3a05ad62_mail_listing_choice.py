"""Сохраняет просмотренные объявления и выбор оператора для почтового КП."""

import sqlalchemy as sa
from alembic import op

revision = "b47f3a05ad62"
down_revision = "a9b136ae7390"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Оставляет старые списки неопределёнными для чтения из сохранённой сводки."""
    op.add_column("mail_messages", sa.Column("review_urls", sa.ARRAY(sa.Text())))
    op.add_column("mail_messages", sa.Column("review_text", sa.Text()))
    op.add_column("mail_messages", sa.Column("selected_listing_url", sa.Text()))


def downgrade() -> None:
    """Удаляет поля выбора, не запуская автоматический поиск вместо ручного КП."""
    op.execute(
        "UPDATE mail_messages SET status = 'no_offer', processing_claim = NULL, "
        "processing_stage = NULL WHERE selected_listing_url IS NOT NULL "
        "AND status IN ('pending_processing', 'processing')",
    )
    op.execute(
        "UPDATE mail_messages SET processing_error = review_text "
        "WHERE review_text IS NOT NULL AND status IN ('no_offer', 'cancelled')",
    )
    op.drop_column("mail_messages", "selected_listing_url")
    op.drop_column("mail_messages", "review_text")
    op.drop_column("mail_messages", "review_urls")
