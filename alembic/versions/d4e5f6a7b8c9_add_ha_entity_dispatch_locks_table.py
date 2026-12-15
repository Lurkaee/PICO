"""add ha_entity_dispatch_locks table for cross-process entity dispatch serialization

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-15 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4e5f6a7b8c9"
down_revision: Union[str, None] = "c3d4e5f6a7b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ha_entity_dispatch_locks",
        sa.Column("entity_id", sa.String(length=128), nullable=False),
        sa.Column("owner_execution_id", sa.String(length=64), nullable=False),
        sa.Column("owner_token", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("entity_id"),
    )
    op.create_index(
        op.f("ix_ha_entity_dispatch_locks_owner_execution_id"),
        "ha_entity_dispatch_locks",
        ["owner_execution_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_ha_entity_dispatch_locks_status"),
        "ha_entity_dispatch_locks",
        ["status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_ha_entity_dispatch_locks_expires_at"),
        "ha_entity_dispatch_locks",
        ["expires_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_ha_entity_dispatch_locks_expires_at"),
        table_name="ha_entity_dispatch_locks",
    )
    op.drop_index(
        op.f("ix_ha_entity_dispatch_locks_status"),
        table_name="ha_entity_dispatch_locks",
    )
    op.drop_index(
        op.f("ix_ha_entity_dispatch_locks_owner_execution_id"),
        table_name="ha_entity_dispatch_locks",
    )
    op.drop_table("ha_entity_dispatch_locks")
