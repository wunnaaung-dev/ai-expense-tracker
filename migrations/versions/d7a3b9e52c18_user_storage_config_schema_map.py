"""user_storage_config.schema_map: Notion property ids by field

Revision ID: d7a3b9e52c18
Revises: c2e6a8d41f93
Create Date: 2026-11-30 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d7a3b9e52c18"
down_revision: Union[str, Sequence[str], None] = "c2e6a8d41f93"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Nullable: existing Notion rows resolve their map on first use and save it.
    op.add_column("user_storage_config", sa.Column("schema_map", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_storage_config", "schema_map")
