#!/usr/bin/env python3
"""Hourly alert when the shared TARS thin pool `pve/data` fills up (#6736).

A full pool pauses every guest, PROD included. The probe runs on the control
Mac, not on TARS, so it needs nothing installed there and also notices when
TARS cannot be read.

One alert per change of level, a reminder every 24 h while it lasts, and one
message when it is over. A failed push is not recorded, so the next run retries.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from notification_channels import NotificationChannel, build_channel

SSH_HOST = os.environ.get("TARS_SSH_HOST", "tars")
WARN_PERCENT = float(os.environ.get("TARS_POOL_WARN_PERCENT", "80"))
CRITICAL_PERCENT = float(os.environ.get("TARS_POOL_CRITICAL_PERCENT", "90"))
STATE_FILE = Path(os.environ.get("TARS_POOL_PROBE_STATE_FILE", "/tmp/yggdrasil-tars-pool-probe.state"))
REMIND_SECONDS = 24 * 3600
# An alert ends only this far below its threshold, so a level that hovers
# around the threshold does not send a message every hour.
HYSTERESIS_PERCENT = 2.0
# One missed reading is usually the network; three in a row is a blind watcher.
UNREADABLE_RUNS = 3


def read_pool() -> tuple[float, float] | None:
    """Return (data %, metadata %) of pve/data, or None when it cannot be read."""
    argv = ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", SSH_HOST,
            "lvs --noheadings --separator , -o data_percent,metadata_percent pve/data"]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        if result.returncode:
            return None
        data, metadata = (float(value) for value in result.stdout.strip().split(","))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return (data, metadata) if 0 <= data <= 100 and 0 <= metadata <= 100 else None


def level_for(percent: float, previous: str) -> str:
    critical = CRITICAL_PERCENT - (HYSTERESIS_PERCENT if previous == "critical" else 0)
    warning = WARN_PERCENT - (HYSTERESIS_PERCENT if previous in {"warning", "critical"} else 0)
    return "critical" if percent >= critical else "warning" if percent >= warning else "ok"


def _load_state() -> dict[str, Any]:
    try:
        state = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        state = None
    if not isinstance(state, dict) or state.get("level") not in {"ok", "warning", "critical", "unreadable"}:
        return {"level": "ok", "alerted_at": 0, "misses": 0}
    return state


def run_probe(channel: NotificationChannel, reading: tuple[float, float] | None, now: float | None = None) -> str:
    """Compare a reading with the last alerted level, notify if needed, return the level."""
    now = time.time() if now is None else now
    state = _load_state()
    previous = state["level"]
    misses = 0
    if reading is None:
        misses = int(state.get("misses", 0)) + 1
        level = "unreadable" if misses >= UNREADABLE_RUNS else previous
        detail = f"The pool could not be read in the last {misses} hourly runs."
    else:
        level = level_for(max(reading), previous)
        detail = f"Data {reading[0]:.1f} %, metadata {reading[1]:.1f} %."

    alerted_at = float(state.get("alerted_at", 0))
    # A missed run says nothing about the level, so it never repeats an old alert.
    remind = level != "ok" and (reading is not None or level == "unreadable") and now - alerted_at >= REMIND_SECONDS
    if level != previous or remind:
        if level == "ok":
            subject, action = "TARS storage recovered - Yggdrasil", ""
        elif level == "unreadable":
            subject, action = "TARS storage cannot be read - Yggdrasil", "\nCheck that TARS is up and reachable."
        else:
            subject = f"TARS storage {level} - Yggdrasil"
            action = "\nIf the pool fills, every guest pauses, PROD included.\nSee RUNBOOK_TARS_PLATFORM.md, Storage."
        try:
            channel.send(subject, detail + action)
        except Exception as exc:
            print(f"alert not delivered, retrying next run: {type(exc).__name__}", file=sys.stderr)
            level = previous
        else:
            alerted_at = now
    STATE_FILE.write_text(json.dumps({"level": level, "alerted_at": alerted_at, "misses": misses}))
    print(f"level={level} {detail}")
    return level


def main() -> int:
    channel = build_channel(os.environ.get("TARS_POOL_PROBE_CHANNEL", "ntfy"), ntfy_tags="floppy_disk,warning")
    return 0 if run_probe(channel, read_pool()) == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
