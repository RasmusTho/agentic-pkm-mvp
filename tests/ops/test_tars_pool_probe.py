"""The TARS storage alert: when it speaks, and when it stays quiet (#6736)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "ops" / "host-setup" / "mac-mini"))

import tars_pool_probe as probe  # noqa: E402

HOUR = 3600.0
NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def state_file(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "STATE_FILE", tmp_path / "state")


def _subjects(channel):
    return [call.args[0] for call in channel.send.call_args_list]


def test_each_level_alerts_once_and_recovery_is_reported():
    channel = MagicMock()
    for hour, data in enumerate((62.0, 80.0, 81.0, 90.5, 91.0, 79.0, 77.0, 60.0)):
        probe.run_probe(channel, (data, 3.0), now=NOW + hour * HOUR)
    assert _subjects(channel) == [
        "TARS storage warning - Yggdrasil",
        "TARS storage critical - Yggdrasil",
        "TARS storage warning - Yggdrasil",  # 79 % is still inside the margin
        "TARS storage recovered - Yggdrasil",
    ]


def test_full_metadata_alerts_even_when_data_is_low():
    channel = MagicMock()
    assert probe.run_probe(channel, (40.0, 92.0), now=NOW) == "critical"


def test_standing_alert_repeats_daily_and_failed_push_retries():
    channel = MagicMock()
    channel.send.side_effect = [OSError("offline"), None, None]
    for hour in (0, 1, 2, 24, 25, 26):
        probe.run_probe(channel, (85.0, 3.0), now=NOW + hour * HOUR)
    # Hour 0 failed, hour 1 delivered, hour 25 is the daily reminder.
    assert channel.send.call_count == 3


def test_unreadable_pool_alerts_after_three_runs_and_never_counts_as_healthy():
    channel = MagicMock()
    levels = [probe.run_probe(channel, None, now=NOW + hour * HOUR) for hour in range(4)]
    assert levels == ["ok", "ok", "unreadable", "unreadable"]
    assert _subjects(channel) == ["TARS storage cannot be read - Yggdrasil"]
    assert probe.run_probe(channel, (62.0, 3.0), now=NOW + 5 * HOUR) == "ok"
    assert _subjects(channel)[-1] == "TARS storage recovered - Yggdrasil"


@pytest.mark.parametrize("returncode,stdout,expected", [
    (0, "  62.41,2.66\n", (62.41, 2.66)),
    (255, "", None),
    (0, "", None),
    (0, "nan,2.0", None),
])
def test_read_pool_accepts_only_a_complete_reading(monkeypatch, returncode, stdout, expected):
    monkeypatch.setattr(probe.subprocess, "run",
                        lambda argv, **_: subprocess.CompletedProcess(argv, returncode, stdout, ""))
    assert probe.read_pool() == expected
