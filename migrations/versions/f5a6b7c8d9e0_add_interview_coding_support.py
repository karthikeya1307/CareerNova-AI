"""Add coding question support columns to interview_questions and interview_answers.

Revision ID: f5a6b7c8d9e0
Revises: e4f5a6b7c8d9
Create Date: 2026-12-05 09:50:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f5a6b7c8d9e0"
down_revision: Union[str, Sequence[str], None] = "e4f5a6b7c8d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint("ck_interview_questions_format", "interview_questions", type_="check")
    op.create_check_constraint(
        "ck_interview_questions_format",
        "interview_questions",
        "question_format IN ('text', 'mcq', 'coding')",
    )

    op.add_column("interview_questions", sa.Column("coding_metadata", sa.JSON(), nullable=True))
    op.add_column("interview_questions", sa.Column("hidden_test_cases", sa.JSON(), nullable=True))
    op.add_column("interview_questions", sa.Column("submitted_language", sa.String(length=20), nullable=True))
    op.add_column("interview_questions", sa.Column("submitted_code", sa.Text(), nullable=True))
    op.add_column("interview_questions", sa.Column("last_run_result", sa.JSON(), nullable=True))

    op.add_column("interview_answers", sa.Column("language", sa.String(length=20), nullable=True))
    op.add_column("interview_answers", sa.Column("source_code", sa.Text(), nullable=True))
    op.add_column("interview_answers", sa.Column("execution_status", sa.String(length=30), nullable=True))
    op.add_column("interview_answers", sa.Column("passed_tests", sa.Integer(), nullable=True))
    op.add_column("interview_answers", sa.Column("total_tests", sa.Integer(), nullable=True))
    op.add_column("interview_answers", sa.Column("execution_time_ms", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_interview_answers_language",
        "interview_answers",
        "language IS NULL OR language IN ('python', 'java')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_interview_answers_language", "interview_answers", type_="check")
    op.drop_column("interview_answers", "execution_time_ms")
    op.drop_column("interview_answers", "total_tests")
    op.drop_column("interview_answers", "passed_tests")
    op.drop_column("interview_answers", "execution_status")
    op.drop_column("interview_answers", "source_code")
    op.drop_column("interview_answers", "language")

    op.drop_column("interview_questions", "last_run_result")
    op.drop_column("interview_questions", "submitted_code")
    op.drop_column("interview_questions", "submitted_language")
    op.drop_column("interview_questions", "hidden_test_cases")
    op.drop_column("interview_questions", "coding_metadata")

    op.drop_constraint("ck_interview_questions_format", "interview_questions", type_="check")
    op.create_check_constraint(
        "ck_interview_questions_format",
        "interview_questions",
        "question_format IN ('text', 'mcq')",
    )
