"""Добавляет одноразовые ссылки для смены пароля."""

import sqlalchemy as sa
from alembic import op

revision = "f68c70cd224b"
down_revision = "f09b5f41e780"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет хеш ссылки и время её выдачи."""
    op.add_column("auth_users", sa.Column("reset_token_hash", sa.Text()))
    op.add_column("auth_users", sa.Column("reset_issued_at", sa.DateTime(timezone=True)))
    op.create_unique_constraint("uq_auth_users_reset_token_hash", "auth_users", ["reset_token_hash"])


def downgrade() -> None:
    """Удаляет поля восстановления пароля."""
    op.drop_constraint("uq_auth_users_reset_token_hash", "auth_users", type_="unique")
    op.drop_column("auth_users", "reset_issued_at")
    op.drop_column("auth_users", "reset_token_hash")
