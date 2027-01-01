"""The worker and watcher come back after an unexpected exit, in real processes."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from app.cli import outbox_worker, process_restart, watcher

_PROGRAM = """
import os, signal, sys, time, logging
from pathlib import Path
from app.cli.process_restart import run_with_restart
logging.basicConfig(level=logging.ERROR)
runs = Path(sys.argv[1])

def target():
    with runs.open("a") as out:
        out.write(f"{os.getpid()} {time.monotonic()}\\n")
    n = len(runs.read_text().splitlines())
    {body}

run_with_restart("probe", target, first_delay={first}, max_delay={most}, healthy_run={healthy})
print("returned")
"""


def _start(runs: Path, body: str, *, first: float = 0.2, most: float = 5.0, healthy: float = 60.0):
    program = (
        _PROGRAM.replace("{body}", body).replace("{first}", str(first))
        .replace("{most}", str(most)).replace("{healthy}", str(healthy))
    )
    return subprocess.Popen(
        [sys.executable, "-c", program, str(runs)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )


def _wait_runs(runs: Path, count: int) -> list[tuple[int, float]]:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        lines = runs.read_text().splitlines() if runs.exists() else []
        if len(lines) >= count:
            return [(int(a), float(b)) for a, b in (line.split() for line in lines)]
        time.sleep(0.02)
    raise AssertionError(f"expected {count} runs")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_unexpected_exit_restarts_with_growing_delay(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    body = (
        "if n == 1: raise RuntimeError('lost')\n"
        "    if n == 2: os.kill(os.getpid(), signal.SIGKILL)\n"
        "    if n == 3: raise SystemExit(7)"
    )
    process = _start(runs, body, most=0.5)
    out, err = process.communicate(timeout=60)
    starts = [at for _pid, at in _wait_runs(runs, 4)]
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
    assert gaps[0] >= 0.2 and gaps[1] >= 0.4 and gaps[2] >= 0.5
    assert re.findall(r"exit code (-?\d+)", err) == ["1", "-9", "7"]
    assert "RuntimeError: lost" in err
    assert process.returncode == 0 and "returned" in out


def test_long_run_resets_the_delay(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    process = _start(runs, "time.sleep(0.05)\n    raise SystemExit(0 if n == 4 else 1)", healthy=0.05)
    _out, err = process.communicate(timeout=60)
    starts = [at for _pid, at in _wait_runs(runs, 4)]
    assert process.returncode == 0 and err.count("ended unexpectedly") == 3
    assert starts[3] - starts[2] < 0.8


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("moment", ["running", "waiting"])
def test_stop_signal_ends_without_restart(tmp_path: Path, signum: signal.Signals, moment: str) -> None:
    runs = tmp_path / "runs"
    process = _start(
        runs, "time.sleep(60)" if moment == "running" else "raise SystemExit(1)", first=30.0, most=30.0
    )
    child = _wait_runs(runs, 1)[0][0]
    if moment == "waiting":
        deadline = time.monotonic() + 10
        while _alive(child) and time.monotonic() < deadline:
            time.sleep(0.02)
    process.send_signal(signum)
    process.communicate(timeout=10)
    assert process.returncode == 128 + signum
    assert not _alive(child)
    assert len(runs.read_text().splitlines()) == 1


@pytest.mark.parametrize("when", ["before", "after"])
def test_stop_signal_around_the_fork_is_not_lost(tmp_path: Path, when: str) -> None:
    """A stop just before the signals are held starts nothing; one just after reaches the child."""
    runs = tmp_path / "runs"
    program = f"""
import os, signal, sys, time
from pathlib import Path
from app.cli.process_restart import run_with_restart
hold = signal.pthread_sigmask
sent = []

def patched(how, signals):
    first = how == signal.SIG_BLOCK and not sent
    if first and {when!r} == "before":
        sent.append(os.kill(os.getpid(), signal.SIGTERM))
    previous = hold(how, signals)
    if first and {when!r} == "after":
        sent.append(os.kill(os.getpid(), signal.SIGTERM))
    return previous

signal.pthread_sigmask = patched

def target():
    Path(sys.argv[1]).write_text("started")
    time.sleep(60)

run_with_restart("probe", target)
"""
    done = subprocess.run([sys.executable, "-c", program, str(runs)], timeout=40, check=False)
    assert done.returncode == 128 + signal.SIGTERM
    if when == "before":
        assert not runs.exists()


def test_clean_exit_is_not_restarted(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    process = _start(runs, "pass")
    out, err = process.communicate(timeout=60)
    assert process.returncode == 0 and "returned" in out and "unexpectedly" not in err
    assert len(runs.read_text().splitlines()) == 1


def test_entry_points_are_supervised_only_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(process_restart, "run_with_restart", lambda name, _target: calls.append(name))
    monkeypatch.setattr(outbox_worker, "_run_worker", lambda: calls.append("direct worker"))
    monkeypatch.setattr(watcher, "_run_watcher", lambda _config, _ticks: calls.append("direct watcher"))
    monkeypatch.setattr("app.observability.logging_setup.configure_json_logging", lambda: None)
    monkeypatch.setattr(watcher, "configure_json_logging", lambda: None)

    def watch(*args: str) -> None:
        assert CliRunner().invoke(watcher.watcher_group, ["run", *args]).exit_code == 0

    monkeypatch.delenv(process_restart.ENABLE_ENV, raising=False)
    outbox_worker.main()
    watch()
    assert calls == ["direct worker", "direct watcher"]

    calls.clear()
    monkeypatch.setenv(process_restart.ENABLE_ENV, "1")
    outbox_worker.main()
    watch()
    watch("--max-ticks", "1")
    assert calls == ["worker", "watcher", "direct watcher"]

    image = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text(encoding="utf-8")
    assert f"ENV {process_restart.ENABLE_ENV}=1" in image
