"""Состояние каталога и атомарная очередь ручных перепроверок."""

from alembic import op

revision = "dc65ab913d80"
down_revision = "a6c84175f012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Создаёт индексы чтения и допускает одну ожидающую проверку на профиль."""
    op.execute("""CREATE TABLE ready.runtime (
        service text PRIMARY KEY, updated timestamptz NOT NULL,
        sources text[] NOT NULL, scheduled boolean NOT NULL, daily time NOT NULL)""")
    op.execute("""CREATE TABLE ready.rechecks (
        profile text PRIMARY KEY REFERENCES ready.profiles, requested timestamptz NOT NULL)""")
    op.execute("CREATE INDEX ready_expiry ON ready.documents(checked) WHERE NOT expired")
    op.execute("CREATE INDEX ready_history ON ready.runs(profile, day DESC, revision DESC)")
    op.execute(
        "CREATE INDEX ready_pending ON ready.jobs(dispatch_after) WHERE state IN ('pending','running','staged')"
    )
    op.execute(
        "CREATE INDEX ready_by_listing ON ready.documents(listing) WHERE revoked IS NULL AND NOT expired"
    )
    op.execute(
        "CREATE INDEX ready_by_vehicle ON ready.documents(vehicle) WHERE revoked IS NULL AND NOT expired"
    )


def downgrade() -> None:
    """Удаляет только настройки ожидания, ручную очередь и добавленные индексы."""
    for name in (
        "ready_expiry",
        "ready_history",
        "ready_pending",
        "ready_by_listing",
        "ready_by_vehicle",
    ):
        op.execute(f"DROP INDEX ready.{name}")
    op.execute("DROP TABLE ready.rechecks")
    op.execute("DROP TABLE ready.runtime")
