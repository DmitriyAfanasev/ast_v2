"""Объединяет ветки миграций и сохраняет способ доступа к кабинету и источник КП."""

from alembic import op

revision = "a47c9e822f11"
down_revision = ("d0ee453f04aa", "f921c416d103")


def upgrade() -> None:
    """Сохраняет старые заявки без предположений об их происхождении."""
    op.execute("""
        ALTER TABLE quotes ADD COLUMN request_source text
            CHECK (request_source IN ('browser', 'telegram', 'max'))
    """)
    op.execute("""
        CREATE TABLE auth_events (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
            action text NOT NULL CHECK (action IN ('register', 'login', 'link', 'merge')),
            method text NOT NULL CHECK (method IN ('email', 'telegram', 'max')),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("CREATE INDEX auth_events_user ON auth_events(user_id, id DESC)")


def downgrade() -> None:
    """Удаляет историю способов входа и источники заявок."""
    op.drop_table("auth_events")
    op.drop_column("quotes", "request_source")
