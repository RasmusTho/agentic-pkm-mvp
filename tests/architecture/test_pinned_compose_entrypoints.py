"""Candidates must still start under the Compose roots that DEV and TEST pin (#6992)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.ops import pinned_compose_entrypoints as pinned

REPO_ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = REPO_ROOT / pinned.DEFAULT_SNAPSHOT


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_candidate_missing_pinned_entrypoint_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    compose = """
services:
  worker:
    command:
      - /bin/sh
      - -c
      - |
        python -m app.instance.runtime preflight --consumer worker;
        exec python -m app.workers.outbox_worker
    healthcheck:
      test: ["CMD", "python", "-m", "app.runtime.health_probe", "worker"]
  migrate:
    command: ["/bin/bash", "-c", "bash /app/scripts/run_migrations.sh"]
  api:
    volumes:
      - "./scripts/start_api.sh:/app/scripts/start_api.sh:ro"
    command: ["/bin/bash", "-c", "bash /app/scripts/start_api.sh"]
"""
    entrypoints = pinned.extract_entrypoints([compose])
    assert {(e.service, e.kind, e.target) for e in entrypoints} == {
        ("worker", "module", "app.instance.runtime"),
        ("worker", "module", "app.workers.outbox_worker"),
        ("worker", "module", "app.runtime.health_probe"),
        ("migrate", "script", "/app/scripts/run_migrations.sh"),
    }  # The mounted start_api.sh comes from the root, not the candidate.

    # The candidate of 94e63b242: the old worker module only told the caller to use the new CLI.
    _write(tmp_path / "app/workers/outbox_worker.py",
           'if __name__ == "__main__":\n'
           '    raise SystemExit("Start the outbox worker with python -m app.cli.outbox_worker")\n')
    _write(tmp_path / "app/runtime/health_probe.py", "def probe():\n    return 0\n")
    refusals = pinned.check_candidate(tmp_path, entrypoints)
    assert {(r.service, r.target, r.reason) for r in refusals} == {
        ("worker", "app.instance.runtime preflight", pinned.MISSING),
        ("worker", "app.workers.outbox_worker", pinned.EXITS),
        ("worker", "app.runtime.health_probe worker", pinned.NOT_RUNNABLE),
        ("migrate", "/app/scripts/run_migrations.sh", pinned.SCRIPT_MISSING),
    }

    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(pinned.render_snapshot({"0" * 40: (["dev"], entrypoints)}), encoding="utf-8")
    assert pinned.main(["check", "--candidate", str(tmp_path), "--snapshot", str(snapshot)]) == 1
    assert ("pinned compose entrypoint refused: service=worker target=app.workers.outbox_worker "
            "reason=pinned_entrypoint_exits") in capsys.readouterr().err


def test_flagged_interpreters_and_python_files_are_pinned(tmp_path: Path) -> None:
    # The instance-state-init command of root 2318505df.
    compose = """
services:
  instance-state-init:
    command:
      - /bin/bash
      - -p
      - -c
      - >-
        export PATH=/usr/local/bin:/usr/bin:/bin;
        /bin/bash -p /app/scripts/prepare_instance_state_permissions.sh
        /app/instance-state /app/instance-ownership
        && /usr/local/bin/python -I -S /app/app/watcher/prepare_heartbeat_ownership.py
"""
    entrypoints = pinned.extract_entrypoints([compose])
    targets = {"/app/scripts/prepare_instance_state_permissions.sh",
               "/app/app/watcher/prepare_heartbeat_ownership.py"}
    assert {(e.kind, e.target) for e in entrypoints} == {("script", target) for target in targets}
    assert {(r.target, r.reason) for r in pinned.check_candidate(tmp_path, entrypoints)} == {
        (target, pinned.SCRIPT_MISSING) for target in targets}


def test_current_main_supports_pinned_compose_entrypoints() -> None:
    roots = pinned.load_snapshot(SNAPSHOT)
    assert roots, "the snapshot must name the roots DEV and TEST pin"
    refusals = [r for entries in roots.values() for r in pinned.check_candidate(REPO_ROOT, entries)]
    assert refusals == []


def test_snapshot_matches_the_pinned_roots() -> None:
    """The committed snapshot is what those root revisions really launch (when git has them)."""
    checked = 0
    for revision, entries in pinned.load_snapshot(SNAPSHOT).items():
        present = subprocess.run(["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{revision}^{{commit}}"],
                                 capture_output=True, check=False).returncode == 0
        if not present:
            continue
        assert sorted(pinned.root_entrypoints(REPO_ROOT, revision), key=repr) == sorted(entries, key=repr)
        checked += 1
    if checked == 0:
        pytest.skip("no pinned root revision in this clone's history")


def test_renamed_subcommand_of_a_pinned_module_is_refused(tmp_path: Path) -> None:
    entry = pinned.Entrypoint("worker", "module", "app.instance.runtime", ("preflight",))
    _write(tmp_path / "app/instance/runtime.py",
           "import argparse\n"
           "def main():\n"
           "    parser = argparse.ArgumentParser()\n"
           "    parser.add_subparsers().add_parser('check')\n"
           "if __name__ == '__main__':\n"
           "    main()\n")
    assert [r.reason for r in pinned.check_candidate(tmp_path, [entry])] == [pinned.COMMAND_MISSING]

    (tmp_path / "app/instance/runtime.py").write_text(
        (tmp_path / "app/instance/runtime.py").read_text().replace("'check'", "'preflight'"))
    assert pinned.check_candidate(tmp_path, [entry]) == []
