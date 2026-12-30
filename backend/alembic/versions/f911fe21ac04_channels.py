"""Связывает личные чаты с аккаунтами и хранит одноразовые разрешения."""

from alembic import op

revision = "f911fe21ac04"
down_revision = "b415ca8d7f63"


def upgrade() -> None:
    """Создаёт независимые от контактных данных привязки."""
    op.execute("""
        CREATE TABLE auth_channels (
            provider text NOT NULL,
            subject bigint NOT NULL,
            user_id uuid NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
            PRIMARY KEY (provider, subject),
            UNIQUE (user_id, provider)
        )
    """)
    op.execute("""
        CREATE TABLE auth_channel_codes (
            digest text PRIMARY KEY,
            purpose text NOT NULL,
            provider text NOT NULL,
            subject bigint NOT NULL,
            user_id uuid REFERENCES auth_users(id) ON DELETE CASCADE,
            address text,
            created timestamptz NOT NULL DEFAULT now(),
            used boolean NOT NULL DEFAULT false
        )
    """)
    op.execute("CREATE INDEX channel_created ON auth_channel_codes(created)")
    op.execute("""
        CREATE TABLE auth_channel_events (
            provider text NOT NULL,
            event_id text NOT NULL,
            created timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (provider, event_id)
        )
    """)


def downgrade() -> None:
    """Удаляет привязки и коды, сохраняя пользователей и историю КП."""
    op.drop_table("auth_channel_events")
    op.drop_table("auth_channel_codes")
    op.drop_table("auth_channels")
