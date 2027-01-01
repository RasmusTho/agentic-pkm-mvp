"""MVR-07A. All roots and operator baselines here are private local fixtures."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import multi_vault_test_channel_smoke as smoke


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    sandbox = tmp_path.resolve() / "scratch"
    sandbox.mkdir(mode=0o700)
    sandbox.chmod(0o700)
    baseline = tmp_path.resolve() / "standing"
    baseline.mkdir()
    monkeypatch.setenv("PKM_ENVIRONMENT", "test")
    monkeypatch.setenv("PKM_CHANNEL", "test")
    monkeypatch.setenv("MVR_TEST_SANDBOX_ROOT", str(sandbox))
    monkeypatch.setenv("MVR_TEST_BASELINE_ROOT", str(baseline))
    monkeypatch.setenv("INSTANCE_OWNERSHIP_ROOT", str(baseline / "ledger"))
    monkeypatch.setenv("INSTANCE_VAULT_REGISTRY_PATH", str(baseline / "registry"))
    monkeypatch.setenv("VAULT_ROOT_TEST", str(baseline / "operator"))
    manifest = tmp_path / "manifest.json"
    bindings = [{"id": name, "root": str(sandbox / f"private-{name}")} for name in ("a", "b")]
    manifest.write_text(json.dumps({"bindings": bindings}))
    return sandbox, baseline, manifest


def invoke(manifest):
    return smoke.run_smoke(manifest, channel="test")


def test_smoke_harness_is_production_path_and_redacted(fixture):
    sandbox, _, manifest = fixture
    completed = subprocess.run(
        [
            sys.executable,
            "scripts/multi_vault_test_channel_smoke.py",
            "--channel",
            "test",
            "--fixture-manifest",
            str(manifest),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    receipt = json.loads(completed.stdout)
    assert (
        receipt.pop("sha")
        == subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    )
    assert receipt.pop("receipt_id").startswith("authority_receipt_")
    assert receipt == {
        "status": "PASS",
        "fixture_ids": ["a", "b"],
        "sessions": True,
        "dimension": True,
        "write": True,
        "health": True,
        "teardown": True,
        "baseline_unchanged": True,
    }
    assert "private" not in completed.stdout and str(sandbox) not in completed.stdout
    assert str(sandbox) not in completed.stdout and "private-" not in completed.stdout
    assert not completed.stderr
    assert not list(sandbox.iterdir())


@pytest.mark.parametrize("index", [0, 1])
def test_smoke_rejects_non_test_manifest_roots_before_registration(fixture, monkeypatch, index):
    sandbox, baseline, manifest = fixture
    called = []
    monkeypatch.setattr(smoke, "worker", lambda *a, **k: called.append(True))
    entries = json.loads(manifest.read_text())["bindings"]
    root = Path(entries[index]["root"])
    other = Path(entries[1 - index]["root"])
    for rejected in [
        sandbox,
        sandbox.parent / "other",
        other,
        other / "child",
        baseline,
        sandbox / ".." / sandbox.name / "unsafe",
        Path("relative"),
    ]:
        mutated = list(entries)
        mutated[index] = {"id": entries[index]["id"], "root": str(rejected)}
        manifest.write_text(json.dumps({"bindings": mutated}))
        assert invoke(manifest)["status"] == "FAIL"
        assert not list(sandbox.iterdir())
    manifest.write_text(json.dumps({"bindings": entries}))
    for key in ("VAULT_ROOT_PROD", "VAULT_ROOT_DEV", "NATIVE_VAULT_ROOT", "VAULT_ROOT_TEST"):
        with monkeypatch.context() as patch:
            patch.setenv(key, str(root))
            assert invoke(manifest)["status"] == "FAIL"
            assert not list(sandbox.iterdir())
    root.symlink_to(baseline, target_is_directory=True)
    assert invoke(manifest)["status"] == "FAIL" and root.is_symlink()
    root.unlink()
    root.write_text("unowned")
    assert invoke(manifest)["status"] == "FAIL" and root.read_text() == "unowned"
    root.unlink()
    root.mkdir()
    (root / smoke.MARK).write_bytes(b"old")
    assert invoke(manifest)["status"] == "FAIL"
    assert (root / smoke.MARK).read_bytes() == b"old"
    assert not called and not other.exists()


@pytest.mark.parametrize("fault", ["race", "symlink", "missing", "wrong", "replace"])
def test_smoke_never_adopts_or_removes_unverified_roots(fixture, monkeypatch, fault):
    sandbox, baseline, manifest = fixture
    second = sandbox / "private-b"
    create = smoke.OwnedDirectory.__init__
    called = []
    monkeypatch.setattr(smoke, "worker", lambda *a, **k: called.append(True))

    def interfere(entry, path, nonce):
        if path == second and fault == "race":
            path.mkdir()
            (path / "operator").touch()
        create(entry, path, nonce)
        if path == second:
            if fault == "symlink":
                entry.marker.unlink()
                entry.marker.symlink_to(baseline)
            elif fault == "missing":
                entry.marker.unlink()
            elif fault == "wrong":
                entry.marker.write_bytes(b"other")
            elif fault == "replace":
                path.rename(sandbox / "original")
                path.mkdir()
                (path / smoke.MARK).write_bytes(nonce)

    monkeypatch.setattr(smoke.OwnedDirectory, "__init__", interfere)
    assert invoke(manifest)["status"] == "FAIL"
    assert not called and second.is_dir()
    assert not (sandbox / "private-a").exists()
    if fault == "race":
        assert (second / "operator").exists()


@pytest.mark.parametrize("mode", ["compatibility", "explicit"])
def test_smoke_restores_prior_test_state_on_success_and_failure(fixture, mode):
    sandbox, baseline, manifest = fixture
    (baseline / "registry").write_text(
        json.dumps(
            {
                "intent": {"mode": mode, "members": ["known"]},
                "default": "other",
                "dimensions": {"kept": ["known"]},
                "revision": 15,
            }
        )
    )
    (baseline / "ledger").mkdir()
    (baseline / "ledger/leases").write_text("held")
    (baseline / "projection").write_bytes(b"existing")
    before = smoke.fingerprint(baseline)
    for fail in (False, True):
        receipt = smoke.run_smoke(manifest, channel="test", inject_failure=fail)
        assert receipt["status"] == ("FAIL" if fail else "PASS")
        assert receipt["teardown"] and receipt["baseline_unchanged"]
        assert not list(sandbox.iterdir())
        assert smoke.fingerprint(baseline) == before


def test_wrong_channel_cleanup_error_or_changed_baseline_blocks_receipt(fixture, monkeypatch):
    sandbox, baseline, manifest = fixture
    assert smoke.run_smoke(manifest, channel="prod")["status"] == "FAIL"
    assert not list(sandbox.iterdir())

    def drift(*a, **kwargs):
        if not (baseline / "operator").exists():
            (baseline / "operator").write_text("changed")
        return dict(
            sessions=True,
            dimension=True,
            write=True,
            health=True,
            receipt_id="authority_receipt_" + "a" * 32,
        )

    monkeypatch.setattr(smoke, "worker", drift)
    receipt = invoke(manifest)
    assert receipt["status"] == "FAIL" and not receipt["baseline_unchanged"]
    assert not list(sandbox.iterdir())

    def refused(entry):
        raise OSError("private")

    monkeypatch.setattr(smoke.OwnedDirectory, "cleanup", refused)
    assert invoke(manifest) == {"status": "FAIL", "baseline_unchanged": True, "teardown": False}
    assert len(list(sandbox.iterdir())) == 3


def test_smoke_refuses_ambiguous_or_unredacted_configuration(fixture, monkeypatch):
    sandbox, _, manifest = fixture
    monkeypatch.setattr(smoke, "worker", lambda *a, **k: pytest.fail("worker started"))
    raw = manifest.read_text()
    for payload in [
        raw.replace('"id": "a"', '"id": "wrong", "id": "a"'),
        raw.replace('"id": "a"', '"id": "Private Name"'),
        raw.replace('"id": "b"', '"id": "a"'),
        raw.replace('"id": "a"', '"id": "a", "database": "other"'),
        "{}",
    ]:
        manifest.write_text(payload)
        assert invoke(manifest)["status"] == "FAIL"
        assert not list(sandbox.iterdir())
    manifest.write_text(raw)
    monkeypatch.setenv("PKM_ENVIRONMENT", "prod")
    assert invoke(manifest)["status"] == "FAIL"
    assert not list(sandbox.iterdir())
