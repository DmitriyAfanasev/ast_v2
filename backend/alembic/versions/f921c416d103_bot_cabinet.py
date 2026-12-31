"""Сохраняет шаги диалогов и ожидающие отправки КП."""

from alembic import op

revision = "f921c416d103"
down_revision = "f911fe21ac04"


def upgrade() -> None:
    """Изолирует шаги и доставку по каналу и пользователю."""
    op.execute("""
        CREATE TABLE bot_steps (
            provider text NOT NULL, subject bigint NOT NULL, owner_id uuid,
            action text NOT NULL, argument text NOT NULL,
            expires timestamptz NOT NULL DEFAULT now() + interval '15 minutes',
            PRIMARY KEY (provider, subject)
        )
    """)
    op.execute("""
        CREATE TABLE bot_results (
            quote_id uuid PRIMARY KEY REFERENCES quotes(id) ON DELETE CASCADE,
            provider text NOT NULL, subject bigint NOT NULL,
            owner_id uuid NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
            due timestamptz NOT NULL DEFAULT now(), attempts int NOT NULL DEFAULT 0
        )
    """)


def downgrade() -> None:
    """Удаляет только незавершённые диалоги и подписки на PDF."""
    op.drop_table("bot_results")
    op.drop_table("bot_steps")
