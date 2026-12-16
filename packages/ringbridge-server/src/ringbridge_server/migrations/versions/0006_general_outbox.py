"""The outbox carries connector calls as well as webhooks (#24, ADR-0010).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WEBHOOK_TARGET = "connector <> 'webhook' OR (url IS NOT NULL AND signing_secret IS NOT NULL)"


def upgrade() -> None:
    op.alter_column("outbox", "url", existing_type=sa.String(length=2048), nullable=True)
    op.alter_column("outbox", "signing_secret", existing_type=sa.String(length=255), nullable=True)
    op.create_check_constraint(op.f("ck_outbox_webhook_target"), "outbox", WEBHOOK_TARGET)


def downgrade() -> None:
    # Rows that aren't webhooks can't be kept: the old table requires a URL and secret.
    op.execute("DELETE FROM outbox WHERE connector <> 'webhook'")
    op.drop_constraint(op.f("ck_outbox_webhook_target"), "outbox", type_="check")
    op.alter_column("outbox", "signing_secret", existing_type=sa.String(length=255), nullable=False)
    op.alter_column("outbox", "url", existing_type=sa.String(length=2048), nullable=False)
