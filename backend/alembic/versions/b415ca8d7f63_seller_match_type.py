"""Способ сравнения названий исключённых продавцов."""

import sqlalchemy as sa
from alembic import op

revision = "b415ca8d7f63"
down_revision = "f8c2bd703a16"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Сохраняет точное совпадение для всех прежних записей."""
    op.add_column(
        "seller_exclusions",
        sa.Column("match_type", sa.Text(), nullable=False, server_default="exact"),
    )
    op.create_check_constraint(
        "ck_seller_match_type",
        "seller_exclusions",
        "match_type IN ('exact', 'word_prefix')",
    )


def downgrade() -> None:
    """Возвращает все исключения к точному сравнению названий."""
    op.drop_constraint("ck_seller_match_type", "seller_exclusions", type_="check")
    op.drop_column("seller_exclusions", "match_type")
