"""Recordings and per-project retention (#27).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen copy of the model constant: a migration must not change when the models do.
STATUSES = ("starting", "recording", "ready", "failed", "deleted")


def upgrade() -> None:
    op.add_column("projects", sa.Column("recording_retention_days", sa.Integer(), nullable=True))
    quoted = ", ".join(f"'{v}'" for v in STATUSES)
    op.create_table(
        "recordings",
        sa.Column("call_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="starting", nullable=False),
        sa.Column("egress_id", sa.String(length=64), nullable=True),
        sa.Column("storage_key", sa.String(length=512), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(f"status IN ({quoted})", name=op.f("ck_recordings_status")),
        sa.ForeignKeyConstraint(
            ["call_id"], ["calls.id"], name=op.f("fk_recordings_call_id_calls"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_recordings_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("call_id", name=op.f("pk_recordings")),
        sa.UniqueConstraint("egress_id", name=op.f("uq_recordings_egress_id")),
    )
    op.create_index(op.f("ix_recordings_project_id"), "recordings", ["project_id"], unique=False)
    op.create_index(
        "ix_recordings_status_ended_at", "recordings", ["status", "ended_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_recordings_status_ended_at", table_name="recordings")
    op.drop_index(op.f("ix_recordings_project_id"), table_name="recordings")
    op.drop_table("recordings")
    op.drop_column("projects", "recording_retention_days")
