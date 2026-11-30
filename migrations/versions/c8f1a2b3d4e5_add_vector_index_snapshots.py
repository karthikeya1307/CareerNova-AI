"""add vector index snapshots table for ephemeral runtime hydration

Revision ID: c8f1a2b3d4e5
Revises: a7c9e1b3d5f6
Create Date: 2026-11-28
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "c8f1a2b3d4e5"
down_revision: Union[str, Sequence[str], None] = "a7c9e1b3d5f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "vector_index_snapshots",
        sa.Column("snapshot_id", sa.Integer(), nullable=False),
        sa.Column("source_type", sa.String(length=50), nullable=False),
        sa.Column(
            "manifest",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("index_data", sa.LargeBinary(), nullable=False),
        sa.Column("checksum_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("snapshot_id"),
        sa.UniqueConstraint("source_type", name="uq_vector_index_snapshots_source_type"),
    )


def downgrade() -> None:
    op.drop_table("vector_index_snapshots")
