"""Добавляет подтверждение почты, сохраняя доступ существующих аккаунтов."""

import sqlalchemy as sa
from alembic import op

revision = "f09b5f41e780"
down_revision = "c397a2647e18"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Добавляет статус, хеш ссылки и журнал квоты отправки."""
    op.add_column(
        "auth_users",
        sa.Column("email_confirmed", sa.Boolean(), server_default=sa.true(), nullable=False),
    )
    op.add_column("auth_users", sa.Column("verification_hash", sa.Text()))
    op.add_column("auth_users", sa.Column("verification_issued_at", sa.DateTime(timezone=True)))
    op.create_unique_constraint(
        "uq_auth_users_verification_hash", "auth_users", ["verification_hash"]
    )
    op.create_table(
        "auth_verification_sends",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_auth_verification_sends_issued_at",
        "auth_verification_sends",
        ["issued_at"],
    )


def downgrade() -> None:
    """Удаляет поля подтверждения и журнал квоты."""
    op.drop_table("auth_verification_sends")
    op.drop_constraint("uq_auth_users_verification_hash", "auth_users", type_="unique")
    op.drop_column("auth_users", "verification_issued_at")
    op.drop_column("auth_users", "verification_hash")
    op.drop_column("auth_users", "email_confirmed")
