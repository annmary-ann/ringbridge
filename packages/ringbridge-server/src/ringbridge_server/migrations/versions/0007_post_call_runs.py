"""Post-call runs: a call's outcome, read from its transcript (#23).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen copy of the model constant: a migration must not change when the models do.
STATUSES = ("pending", "done", "failed", "skipped")


def upgrade() -> None:
    quoted = ", ".join(f"'{v}'" for v in STATUSES)
    op.create_table(
        "post_call_runs",
        sa.Column("call_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("outcome", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "problems",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("model", sa.String(length=200), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(f"status IN ({quoted})", name=op.f("ck_post_call_runs_status")),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_post_call_runs_attempts_non_negative")),
        sa.ForeignKeyConstraint(
            ["call_id"],
            ["calls.id"],
            name=op.f("fk_post_call_runs_call_id_calls"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_post_call_runs_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("call_id", name=op.f("pk_post_call_runs")),
    )
    op.create_index(
        op.f("ix_post_call_runs_project_id"), "post_call_runs", ["project_id"], unique=False
    )
    op.create_index(
        "ix_post_call_runs_status_next_attempt_at",
        "post_call_runs",
        ["status", "next_attempt_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_post_call_runs_status_next_attempt_at", table_name="post_call_runs")
    op.drop_index(op.f("ix_post_call_runs_project_id"), table_name="post_call_runs")
    op.drop_table("post_call_runs")
