"""Add MCQ support columns to interview_questions and interview_answers.

Revision ID: e4f5a6b7c8d9
Revises: d9e2f3a4b5c6
Create Date: 2026-12-03 15:15:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e4f5a6b7c8d9"
down_revision: Union[str, Sequence[str], None] = "d9e2f3a4b5c6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "interview_questions",
        sa.Column(
            "question_format",
            sa.String(length=20),
            server_default=sa.text("'text'"),
            nullable=False,
        ),
    )
    op.add_column(
        "interview_questions",
        sa.Column("options", sa.JSON(), nullable=True),
    )
    op.add_column(
        "interview_questions",
        sa.Column("correct_option", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        "ck_interview_questions_format",
        "interview_questions",
        "question_format IN ('text', 'mcq')",
    )
    op.create_check_constraint(
        "ck_interview_questions_correct_option_range",
        "interview_questions",
        "correct_option IS NULL OR (correct_option >= 0 AND correct_option <= 3)",
    )

    op.add_column(
        "interview_answers",
        sa.Column("selected_option", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        "ck_interview_answers_selected_option_range",
        "interview_answers",
        "selected_option IS NULL OR (selected_option >= 0 AND selected_option <= 3)",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_interview_answers_selected_option_range",
        "interview_answers",
        type_="check",
    )
    op.drop_column("interview_answers", "selected_option")

    op.drop_constraint(
        "ck_interview_questions_correct_option_range",
        "interview_questions",
        type_="check",
    )
    op.drop_constraint(
        "ck_interview_questions_format",
        "interview_questions",
        type_="check",
    )
    op.drop_column("interview_questions", "correct_option")
    op.drop_column("interview_questions", "options")
    op.drop_column("interview_questions", "question_format")
