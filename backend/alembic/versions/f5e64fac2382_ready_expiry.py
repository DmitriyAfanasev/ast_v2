"""Ограничивает доступ к КП сроком публикации исходного объявления."""

from alembic import op

revision = "f5e64fac2382"
down_revision = "d5a80245aabe"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Скрывает документы без подтверждённой даты или с истёкшим сроком профиля."""
    op.execute("ALTER VIEW ready.current_offers RENAME TO checked_offers")
    op.execute("""
        CREATE VIEW ready.current_offers AS
        SELECT d.*, expiry.expires FROM ready.checked_offers d
        JOIN ready.runs r ON r.id=d.run
        JOIN ready.observations o ON o.run=d.run AND o.listing=d.listing AND o.stage='check'
        CROSS JOIN LATERAL (
          SELECT least(d.checked + interval '24 hours',
                       o.published + interval '24 hours' *
                       least(30, (r.spec->>'recent_days')::integer)) AS expires
        ) expiry
        WHERE o.date_source='published' AND o.published IS NOT NULL AND now()<expiry.expires
    """)


def downgrade() -> None:
    """Возвращает ограничение только по возрасту проверки карточки."""
    op.execute("DROP VIEW ready.current_offers")
    op.execute("ALTER VIEW ready.checked_offers RENAME TO current_offers")
