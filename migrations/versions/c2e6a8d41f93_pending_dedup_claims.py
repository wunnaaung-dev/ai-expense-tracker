"""pending dedup claims after an uncertain write

Revision ID: c2e6a8d41f93
Revises: b3f7e2a91c08
Create Date: 2026-11-30 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c2e6a8d41f93"
down_revision: Union[str, Sequence[str], None] = "b3f7e2a91c08"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "expenses_dedup",
        sa.Column("pending", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("expenses_dedup", sa.Column("record_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("expenses_dedup", "record_id")
    op.drop_column("expenses_dedup", "pending")
