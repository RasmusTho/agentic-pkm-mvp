"""Run the local meeting retention assessment by hand (#6791). Assesses and marks only."""

from __future__ import annotations

import click


@click.group(name="retention", help="Retention assessment (assess and mark only).")
def retention_group() -> None:
    pass


@retention_group.command(name="assess-meeting", help="Assess one finalized meeting where due.")
@click.argument("session_id")
def assess_meeting(session_id: str) -> None:
    from app.heimdal.meeting_finalization import latest_receipt
    from app.retention.candidates_view import configured_ledger_path
    from app.retention.meeting_trigger import run_meeting_retention

    if configured_ledger_path() is None:
        raise click.ClickException("no retention ledger location is configured")
    receipt = latest_receipt(session_id)
    if receipt is None:
        raise click.ClickException("the meeting has no finalization receipt")
    for entry in run_meeting_retention(session_id, receipt=receipt):
        click.echo(
            f"{entry.artifact_ref.artifact_id}: {entry.assessment.outcome}"
            + (f" ({entry.assessment.band})" if entry.assessment.band else "")
        )
