"""Distinguish desktop sessions in the shared Heimdal ledger."""

import sqlalchemy as sa
from alembic import op

revision = "f6704cd1a001"
down_revision = "fa06d0c00001"
branch_labels = None
depends_on = None
reversibility = "forward-only"


def upgrade() -> None:
    op.add_column(
        "heimdal_meeting_session",
        sa.Column("ingress_source", sa.Text(), nullable=False, server_default="cross_device"),
    )
    op.create_check_constraint(
        "heimdal_meeting_session_ingress_source_check",
        "heimdal_meeting_session",
        "ingress_source IN ('cross_device', 'desktop')",
    )


def downgrade() -> None:
    raise RuntimeError("Heimdal meeting ingress source preserves owner identity and is forward-only")
