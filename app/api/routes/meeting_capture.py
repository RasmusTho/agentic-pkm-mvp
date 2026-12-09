"""Microphone control for the Companion's desktop meeting (#6770, #6774).

Reading the capture state and pausing, resuming or stopping the microphone write nothing to any
vault: stop closes the device and the ledger session (runtime state) and never the transcript.
These routes are therefore outside the Companion router's pre-05C vault-mutation seal, so a
selection, handoff or registry refusal can never keep a microphone recording. Starting a meeting
(which writes the consent receipt) and finalizing its transcript stay sealed in
``app.api.routes.companion``.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.encoders import jsonable_encoder

from app.meeting_context import capture_controller
from app.meeting_context.capture_controller import (
    MeetingCaptureControlError,
    MeetingMetadataUpdate,
    notice_payload,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/companion/meeting-capture", tags=["companion"])


def _run(command: str) -> dict[str, Any]:
    controller = capture_controller.MEETING_CAPTURE
    try:
        status = getattr(controller, command)()
    except MeetingCaptureControlError as exc:
        raise HTTPException(
            status_code=409, detail={"error": exc.code, "message": str(exc)}
        ) from exc
    return {"capture": jsonable_encoder(status)}


@router.get("")
def read_meeting_capture() -> dict[str, Any]:
    """The capture state, the notice and whether this device has already acknowledged it."""
    controller = capture_controller.MEETING_CAPTURE
    capture = jsonable_encoder(controller.status())
    try:
        acknowledgement = controller.notice_acknowledgement()
    except Exception:  # noqa: BLE001 - the capture state (and its stop) must stay readable
        logger.warning("meeting notice acknowledgement could not be read", exc_info=True)
        acknowledgement = None
    return {
        "capture": capture,
        "notice": notice_payload(),
        "notice_acknowledgement": acknowledgement,
    }


@router.post("/metadata")
def update_meeting_capture_metadata(req: MeetingMetadataUpdate) -> dict[str, Any]:
    """Edit the current meeting's title and agenda (#6774); held in memory, writes no vault."""
    try:
        status = capture_controller.MEETING_CAPTURE.update_metadata(
            title=req.title, agenda=req.agenda
        )
    except MeetingCaptureControlError as exc:
        raise HTTPException(
            status_code=409, detail={"error": exc.code, "message": str(exc)}
        ) from exc
    return {"capture": jsonable_encoder(status)}


@router.post("/pause")
def pause_meeting_capture() -> dict[str, Any]:
    """Pause: the microphone closes; nothing is written."""
    return _run("pause")


@router.post("/resume")
def resume_meeting_capture() -> dict[str, Any]:
    """Resume a paused meeting."""
    return _run("resume")


@router.post("/stop")
def stop_meeting_capture() -> dict[str, Any]:
    """Stop the microphone and close the meeting; the transcript is written by ``finalize``."""
    return _run("stop")


__all__ = ["router"]
