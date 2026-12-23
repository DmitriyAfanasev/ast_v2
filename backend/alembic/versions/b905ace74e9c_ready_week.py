"""Хранит напечатанный срок КП и сохраняет суточный предел старых выпусков."""

from alembic import op

revision = "b905ace74e9c"
down_revision = "f5e64fac2382"
branch_labels = None
depends_on = None


def _views(weekly: bool) -> None:
    """Обновляет обе проверки срока без изменения набора полей каталога."""
    deadline = "d.checked + interval '24 hours'"
    if weekly:
        deadline = f"least(coalesce(d.valid_until, {deadline}), d.checked + interval '168 hours')"
    op.execute(f"""
        CREATE OR REPLACE VIEW ready.checked_offers AS
        SELECT d.run,d.position,d.vehicle,d.listing,d.checked,d.price,d.total,d.metadata,
               d.checksum,d.path,d.content,d.seller,d.revoked,d.expired,
               r.profile,p.priority,b.published
        FROM ready.documents d
        JOIN ready.batches b ON b.run=d.run JOIN ready.runs r ON r.id=d.run
        JOIN ready.profiles p ON p.id=r.profile
        WHERE b.active AND p.active AND d.revoked IS NULL AND NOT d.expired
        AND d.content IS NOT NULL AND now() < {deadline}
        AND NOT EXISTS (SELECT 1 FROM seller_exclusions s WHERE s.normalized_name=d.seller)
    """)
    op.execute(f"""
        CREATE OR REPLACE VIEW ready.current_offers AS
        SELECT c.*, expiry.expires FROM ready.checked_offers c
        JOIN ready.documents d USING (run,position)
        JOIN ready.runs r ON r.id=c.run
        JOIN ready.observations o ON o.run=c.run AND o.listing=c.listing AND o.stage='check'
        CROSS JOIN LATERAL (
          SELECT least({deadline}, o.published + interval '24 hours' *
                       least(30, (r.spec->>'recent_days')::integer)) AS expires
        ) expiry
        WHERE o.date_source='published' AND o.published IS NOT NULL AND now()<expiry.expires
    """)


def upgrade() -> None:
    """Ограничивает доступ к новым КП семью сутками и возрастом объявления."""
    op.execute("ALTER TABLE ready.documents ADD COLUMN valid_until timestamptz")
    _views(True)


def downgrade() -> None:
    """Возвращает ограничение в 24 часа для всех КП."""
    _views(False)
    op.execute("ALTER TABLE ready.documents DROP COLUMN valid_until")
