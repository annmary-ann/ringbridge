"""LiveKit outbound trunk id per SIP trunk, for outbound and test calls (#16).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "sip_trunks", sa.Column("livekit_outbound_trunk_id", sa.String(length=100), nullable=True)
    )
    op.create_unique_constraint(
        op.f("uq_sip_trunks_livekit_outbound_trunk_id"), "sip_trunks", ["livekit_outbound_trunk_id"]
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("uq_sip_trunks_livekit_outbound_trunk_id"), "sip_trunks", type_="unique"
    )
    op.drop_column("sip_trunks", "livekit_outbound_trunk_id")
