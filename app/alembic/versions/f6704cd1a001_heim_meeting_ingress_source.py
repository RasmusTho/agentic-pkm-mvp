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
    op.execute(
        """
        CREATE OR REPLACE FUNCTION heimdal_meeting_source_guard_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'meeting ingress source is immutable';
        END;
        $$;
        CREATE TRIGGER heimdal_meeting_source_guard
        BEFORE UPDATE OF ingress_source ON heimdal_meeting_session
        FOR EACH ROW WHEN (OLD.ingress_source IS DISTINCT FROM NEW.ingress_source)
        EXECUTE FUNCTION heimdal_meeting_source_guard_mutation();
        """
    )


def downgrade() -> None:
    raise RuntimeError("Heimdal meeting ingress source preserves owner identity and is forward-only")
