"""Receipt-contract substitution and refusal proof for Issue #6912."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

from app.instance.errors import RegistryError
from app.instance.instance_state import InstanceStateLayout
from app.instance.rebind_contract import (
    RebindScanReceipt,
    SettingsRebindWatcherReceipt,
    load_settings_rebind_watcher_receipt,
    settings_rebind_watcher_receipt_path,
)
from app.instance.runtime import InstanceRegistryRuntime
from app.instance.settings_rebind import SettingsRebindActivation, SettingsRebindRecord
from app.watcher.settings_rebind import _write_receipt
from scripts import package_registry as pr

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _activation(
    root: Path,
    state_dir: Path,
    *,
    wait_timeout_seconds: float = 1.0,
) -> SettingsRebindActivation:
    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(root / "instance-state", "test"),
        root / "ownership",
    )
    return SettingsRebindActivation(
        runtime.registry,
        watcher_state_dir=state_dir,
        watcher_enabled=True,
        wait_timeout_seconds=wait_timeout_seconds,
        poll_seconds=0.01,
    )


def _record(
    revision: int,
    *,
    prior_binding_id: str | None,
    candidate_binding_id: str,
) -> SettingsRebindRecord:
    return SettingsRebindRecord(
        desired_revision=revision,
        applied_revision=revision,
        phase="committed",
        lifecycle_posture="watcher",
        prior_binding_id=prior_binding_id,
        candidate_binding_id=candidate_binding_id,
        reload_revision=revision,
        scalar_drain_revision=revision,
    )


def _child_env() -> dict[str, str]:
    environment = os.environ.copy()
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(REPO_ROOT), existing) if part
    )
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return environment


def _run_child(script: str, path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), str(path)],
        cwd=REPO_ROOT,
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def test_rebind_reader_contract(tmp_path: Path) -> None:
    """The unchanged foreground waiter accepts the real writer and an independent producer."""

    report = pr.cycle_report(pr.load_registry(), REPO_ROOT)
    edges = {tuple(edge) for edge in report["module_graph"]["edges"]}
    assert ("app.instance.settings_rebind", "app.watcher.settings_rebind") not in edges
    assert ("app.instance.settings_rebind", "app.instance.rebind_contract") in edges
    assert ("app.watcher.settings_rebind", "app.instance.rebind_contract") in edges

    reader_source = (REPO_ROOT / "app/instance/settings_rebind.py").read_text(
        encoding="utf-8"
    )
    contract_source = (REPO_ROOT / "app/instance/rebind_contract.py").read_text(
        encoding="utf-8"
    )
    assert "app.watcher.settings_rebind" not in reader_source
    assert "app.watcher.settings_rebind" not in contract_source
    assert "app.instance.settings_rebind" not in contract_source

    injected_root = tmp_path / "injected-reverse-import"
    registry = pr.Registry(
        packages={
            "instance": pr.Package(
                name="instance",
                layer="memory",
                status="canonical",
                owner="WSP",
                note="",
            ),
            "watcher": pr.Package(
                name="watcher",
                layer="execution",
                status="canonical",
                owner="EXE",
                note="",
            ),
        },
        baseline=(),
    )
    _write(injected_root, "app/__init__.py", "")
    instance_path = _write(
        injected_root,
        "app/instance/settings_rebind.py",
        "from app.instance.rebind_contract import load_receipt\n",
    )
    _write(injected_root, "app/instance/__init__.py", "")
    _write(injected_root, "app/instance/rebind_contract.py", "def load_receipt(): ...\n")
    _write(injected_root, "app/watcher/__init__.py", "")
    _write(
        injected_root,
        "app/watcher/settings_rebind.py",
        "from app.instance.settings_rebind import SettingsRebindRecord\n",
    )
    before = pr.cycle_report(registry, injected_root)
    assert before["module_graph"]["largest_component_size"] == 0
    instance_path.write_text(
        instance_path.read_text(encoding="utf-8")
        + "from app.watcher.settings_rebind import load_receipt\n",
        encoding="utf-8",
    )
    after = pr.cycle_report(registry, injected_root)
    assert after["module_graph"]["largest_component_size"] == 2
    injected_cycles = {
        frozenset(component["members"])
        for component in after["module_graph"]["components"]
    }
    assert frozenset(
        {"app.instance.settings_rebind", "app.watcher.settings_rebind"}
    ) in injected_cycles

    state_dir = tmp_path / "watcher-state"
    actual_path = settings_rebind_watcher_receipt_path(state_dir, 7)
    actual_writer = _run_child(
        """
        import sys
        from pathlib import Path
        from app.instance.rebind_contract import RebindScanReceipt, SettingsRebindWatcherReceipt
        from app.watcher.settings_rebind import _write_receipt

        receipt = SettingsRebindWatcherReceipt(
            desired_revision=7,
            prior_binding_id="source-a",
            candidate_binding_id="candidate-b",
            stage="completed",
            buffer=(),
            acknowledgement=RebindScanReceipt(
                scan_kind="pre_commit",
                desired_revision=7,
                observed_at="2026-12-23T00:00:00Z",
                watcher_ticks={"ingest": 1},
            ),
            drain_receipt=RebindScanReceipt(
                scan_kind="post_commit",
                desired_revision=7,
                observed_at="2026-12-23T00:00:01Z",
                watcher_ticks={"ingest": 2},
            ),
            resume_ready_at="2026-12-23T00:00:02Z",
        )
        _write_receipt(Path(sys.argv[1]), receipt)
        """,
        actual_path,
    )
    assert actual_writer.returncode == 0, actual_writer.stdout + actual_writer.stderr
    _activation(tmp_path, state_dir)._wait_for_stage(
        _record(7, prior_binding_id="source-a", candidate_binding_id="candidate-b"),
        required_stage="completed",
    )

    substitute_path = settings_rebind_watcher_receipt_path(state_dir, 8)
    substitute_writer = _run_child(
        """
        import hashlib
        import json
        import sys
        from pathlib import Path

        path = Path(sys.argv[1])
        payload = {
            "schema": "settings_rebind_watcher.v1",
            "desiredRevision": 8,
            "priorBindingId": "source-c",
            "candidateBindingId": "candidate-d",
            "stage": "completed",
            "buffer": [],
            "acknowledgement": {
                "scanKind": "pre_commit",
                "desiredRevision": 8,
                "observedAt": "2026-12-23T00:01:00Z",
                "watcherTicks": {"ingest": 3},
            },
            "drainReceipt": {
                "scanKind": "post_commit",
                "desiredRevision": 8,
                "observedAt": "2026-12-23T00:01:01Z",
                "watcherTicks": {"ingest": 4},
            },
            "resumeReadyAt": "2026-12-23T00:01:02Z",
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        payload["checksum"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\\n",
            encoding="utf-8",
        )
        """,
        substitute_path,
    )
    assert substitute_writer.returncode == 0, substitute_writer.stdout + substitute_writer.stderr
    # A new activation instance models the foreground process restarting after the receipt write.
    _activation(tmp_path, state_dir)._wait_for_stage(
        _record(8, prior_binding_id="source-c", candidate_binding_id="candidate-d"),
        required_stage="completed",
    )

    recovery_path = settings_rebind_watcher_receipt_path(state_dir, 9)
    recovery_writer = _run_child(
        """
        import hashlib
        import json
        import sys
        from pathlib import Path

        path = Path(sys.argv[1])
        payload = {
            "schema": "settings_rebind_watcher.v1",
            "desiredRevision": 9,
            "priorBindingId": None,
            "candidateBindingId": "first-adoption",
            "stage": "completed",
            "buffer": [],
            "acknowledgement": None,
            "drainReceipt": None,
            "resumeReadyAt": "2026-12-23T00:02:02Z",
            "evidenceKind": "first_adoption_recovery",
            "recoveryScan": {
                "scanKind": "recovery",
                "desiredRevision": 9,
                "observedAt": "2026-12-23T00:02:01Z",
                "watcherTicks": {"ingest": 5},
            },
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        payload["checksum"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\\n",
            encoding="utf-8",
        )
        """,
        recovery_path,
    )
    assert recovery_writer.returncode == 0, recovery_writer.stdout + recovery_writer.stderr
    restarted_activation = _activation(tmp_path, state_dir)
    restarted_activation._wait_for_stage(
        _record(9, prior_binding_id=None, candidate_binding_id="first-adoption"),
        required_stage="completed",
    )
    recovered = load_settings_rebind_watcher_receipt(recovery_path)
    assert recovered.evidence_kind == "first_adoption_recovery"
    assert recovered.recovery_scan is not None
    assert recovered.recovery_scan.desired_revision == 9


def test_rebind_reader_failure_boundary(tmp_path: Path) -> None:
    """Malformed, stale, misbound and late receipts never satisfy the foreground wait."""

    state_dir = tmp_path / "watcher-state"
    record = _record(4, prior_binding_id="source-a", candidate_binding_id="candidate-b")

    with pytest.raises(RegistryError, match="did not reach acknowledged"):
        _activation(tmp_path / "missing", state_dir, wait_timeout_seconds=0)._wait_for_stage(
            record,
            required_stage="acknowledged",
        )

    corrupt_path = settings_rebind_watcher_receipt_path(state_dir, 4)
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_text('{"checksum":', encoding="utf-8")
    with pytest.raises(RegistryError, match="receipt is unreadable"):
        _activation(tmp_path / "corrupt", state_dir)._wait_for_stage(
            record,
            required_stage="acknowledged",
        )

    stale_state = tmp_path / "stale-state"
    stale_receipt = SettingsRebindWatcherReceipt(
        desired_revision=3,
        prior_binding_id="source-a",
        candidate_binding_id="candidate-b",
        stage="acknowledged",
        buffer=(),
        acknowledgement=RebindScanReceipt(
            scan_kind="pre_commit",
            desired_revision=3,
            observed_at="2026-12-23T00:00:00Z",
            watcher_ticks={"ingest": 1},
        ),
        drain_receipt=None,
        resume_ready_at=None,
    )
    _write_receipt(settings_rebind_watcher_receipt_path(stale_state, 4), stale_receipt)
    with pytest.raises(RegistryError, match="does not match durable authority"):
        _activation(tmp_path / "stale", stale_state)._wait_for_stage(
            record,
            required_stage="acknowledged",
        )

    for wrong_source, wrong_candidate in (
        ("source-other", "candidate-b"),
        ("source-a", "candidate-other"),
    ):
        binding_state = tmp_path / f"binding-{wrong_source}-{wrong_candidate}"
        receipt = SettingsRebindWatcherReceipt(
            desired_revision=4,
            prior_binding_id=wrong_source,
            candidate_binding_id=wrong_candidate,
            stage="acknowledged",
            buffer=(),
            acknowledgement=RebindScanReceipt(
                scan_kind="pre_commit",
                desired_revision=4,
                observed_at="2026-12-23T00:00:00Z",
                watcher_ticks={"ingest": 1},
            ),
            drain_receipt=None,
            resume_ready_at=None,
        )
        _write_receipt(settings_rebind_watcher_receipt_path(binding_state, 4), receipt)
        with pytest.raises(RegistryError, match="does not match durable authority"):
            _activation(tmp_path / "wrong-binding", binding_state)._wait_for_stage(
                record,
                required_stage="acknowledged",
            )

    late_state = tmp_path / "late-state"
    late_path = settings_rebind_watcher_receipt_path(late_state, 4)
    late_writer = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import hashlib
                import json
                import sys
                import time
                from pathlib import Path

                time.sleep(0.1)
                path = Path(sys.argv[1])
                payload = {
                    "schema": "settings_rebind_watcher.v1",
                    "desiredRevision": 4,
                    "priorBindingId": "source-a",
                    "candidateBindingId": "candidate-b",
                    "stage": "acknowledged",
                    "buffer": [],
                    "acknowledgement": {
                        "scanKind": "pre_commit",
                        "desiredRevision": 4,
                        "observedAt": "2026-12-23T00:00:00Z",
                        "watcherTicks": {"ingest": 1},
                    },
                    "drainReceipt": None,
                    "resumeReadyAt": None,
                }
                encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
                payload["checksum"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\\n",
                    encoding="utf-8",
                )
                """
            ),
            str(late_path),
        ],
        cwd=REPO_ROOT,
        env=_child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    with pytest.raises(RegistryError, match="did not reach acknowledged"):
        _activation(tmp_path / "late", late_state, wait_timeout_seconds=0.02)._wait_for_stage(
            record,
            required_stage="acknowledged",
        )
    stdout, stderr = late_writer.communicate(timeout=15)
    assert late_writer.returncode == 0, stdout + stderr
    assert load_settings_rebind_watcher_receipt(late_path).desired_revision == 4

    disabled = SettingsRebindActivation(
        InstanceRegistryRuntime.for_paths(
            InstanceStateLayout.for_channel(tmp_path / "disabled" / "instance-state", "test"),
            tmp_path / "disabled" / "ownership",
        ).registry,
        watcher_state_dir=None,
        watcher_enabled=False,
        wait_timeout_seconds=0,
    )
    disabled._wait_for_completed_if_enabled(record)
