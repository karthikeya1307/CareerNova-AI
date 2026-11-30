"""Add resume_readiness_snapshots table for historical readiness score versioning.

Revision ID: d9e2f3a4b5c6
Revises: c8f1a2b3d4e5
Create Date: 2026-11-29 14:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d9e2f3a4b5c6"
down_revision: Union[str, Sequence[str], None] = "c8f1a2b3d4e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "resume_readiness_snapshots",
        sa.Column("snapshot_id", sa.Integer(), nullable=False),
        sa.Column("resume_id", sa.Integer(), nullable=False),
        sa.Column("extraction_id", sa.Integer(), nullable=False),
        sa.Column("algorithm_version", sa.String(length=40), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(length=30), nullable=False),
        sa.Column("categories", sa.JSON(), nullable=False),
        sa.Column("extracted_data_hash", sa.String(length=64), nullable=False),
        sa.Column("reference_date", sa.String(length=10), nullable=False),
        sa.Column(
            "calculated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["extraction_id"],
            ["resume_extractions.extraction_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["resume_id"],
            ["resumes.resume_id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("snapshot_id"),
        sa.UniqueConstraint(
            "extraction_id",
            "algorithm_version",
            "extracted_data_hash",
            "reference_date",
            name="uq_readiness_snapshot_key",
        ),
    )
    op.create_index(
        op.f("ix_resume_readiness_snapshots_extraction_id"),
        "resume_readiness_snapshots",
        ["extraction_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_resume_readiness_snapshots_resume_id"),
        "resume_readiness_snapshots",
        ["resume_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_resume_readiness_snapshots_resume_id"),
        table_name="resume_readiness_snapshots",
    )
    op.drop_index(
        op.f("ix_resume_readiness_snapshots_extraction_id"),
        table_name="resume_readiness_snapshots",
    )
    op.drop_table("resume_readiness_snapshots")
