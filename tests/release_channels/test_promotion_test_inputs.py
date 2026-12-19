"""Promotion-test runner inputs (#6856): the smoke rule and writer-accepted inputs."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from app.release_channels import promotion_receipt as receipts
from app.release_channels import promotion_test_inputs as inputs

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
REPOSITORY = "ghcr.io/rasmustho/pkm-app"


def _health(**overrides: dict) -> dict:
    payload = {
        "ok": False,
        "required_ok": False,
        "checks": {
            "ffmpeg": {"ok": True, "required": False},
            "obsidian": {"ok": False, "required": False},
            "dead_letters": {"ok": True, "required": False},
            "index_outbox": {"ok": False, "required": True},
            "llm_access": {"ok": False, "required": True},
            "llm_task_routes": {"ok": False, "required": True},
            "embedding_index": {"ok": False, "required": True},
        },
        "runtime": {
            "db": {"ok": True},
            "llm": {"ok": False},
            "watcher": {"ok": False},
            "worker": {"ok": False},
        },
    }
    for section, values in overrides.items():
        payload[section].update(values)
    return payload


def test_smoke_rule_admits_only_named_exceptions() -> None:
    assert inputs.health_passes(_health())
    unexpected, excepted = inputs.health_failures(_health())
    assert unexpected == []
    assert excepted == [
        "checks.embedding_index", "checks.index_outbox", "checks.llm_access",
        "checks.llm_task_routes", "runtime.llm", "runtime.watcher", "runtime.worker",
    ]
    # Every other required failure, and every other runtime failure, fails smoke.
    assert inputs.health_failures(_health(checks={"panel_actions": {"ok": False, "required": True}}))[0] \
        == ["checks.panel_actions"]
    assert inputs.health_failures(_health(runtime={"db": {"ok": False}}))[0] == ["runtime.db"]
    assert not inputs.health_passes(_health(checks={"schema": "broken"}))
    assert not inputs.health_passes({"ok": True})
    assert not inputs.health_passes(None)
    # A fully healthy payload passes.
    healthy = _health(
        checks={name: {"ok": True, "required": True}
                for name in ("index_outbox", "llm_access", "llm_task_routes", "embedding_index")},
        runtime={name: {"ok": True} for name in ("llm", "watcher", "worker")},
    )
    assert inputs.health_failures(healthy) == ([], [])


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True,
                          check=True).stdout.strip()


def _source_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "source"
    (repo / "app/alembic/versions").mkdir(parents=True)
    (repo / "app/config").mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Synthetic promotion test")
    _git(repo, "config", "user.email", "promotion-test@example.invalid")
    (repo / "code").write_text("old")
    (repo / "app/alembic/versions/__init__.py").write_text("")
    (repo / "app/config/database.py").write_text("DATABASE_FILE_CREDENTIAL_PROTOCOL = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    (repo / "code").write_text("new")
    _git(repo, "commit", "-qam", "candidate")
    return repo, baseline, _git(repo, "rev-parse", "HEAD")


def _observation(sha: str, baseline: str = "0" * 40) -> dict:
    return {
        "observation_version": inputs.OBSERVATION_VERSION,
        "candidate_sha": sha,
        "baseline_sha": baseline,
        "baseline_image": REPOSITORY + "@sha256:" + "f" * 64,
        "repository": REPOSITORY,
        "image_index_digest": "sha256:" + "a" * 64,
        "platform_digest": "sha256:" + "b" * 64,
        "database_image": "pgvector/pgvector@sha256:" + "c" * 64,
        "config_identity": "sha256:" + "d" * 64,
        "schema_head": "f6704cd1a001",
        "observed_on": "20261218",
        "baseline_revision": "a9d7c5e3b1f0",
        "checks": {name: True for name in inputs.OBSERVED_CHECKS},
    }


def test_prepare_builds_writer_accepted_inputs(tmp_path, monkeypatch) -> None:
    from tests.runtime.test_startup_artifact_call_sites import _seed_promotion_registry

    repo, baseline, sha = _source_repo(tmp_path)
    monkeypatch.setattr(receipts, "_fetch_authoritative_prod_baseline", lambda: baseline)
    observation_path = tmp_path / "observations.json"
    observation_path.write_text(json.dumps(_observation(sha, baseline)))

    written = inputs.prepare(observation_path, tmp_path / "inputs", source_repo=repo)
    loaded = {name: json.loads(Path(path).read_text()) for name, path in written.items()}
    assert loaded["context"]["migration_baseline_identity"] == "git:" + baseline
    assert loaded["context"]["artifact_digest"] == "sha256:" + "a" * 64
    assert loaded["report"]["check_results"] == {name: True for name in inputs.OBSERVED_CHECKS}

    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    store = tmp_path / "receipt-store"
    _seed_promotion_registry(store, public)
    receipt = receipts.write_promotion_test_terminal_receipt(
        attempt_id="pt-" + "2" * 32, rendered=loaded["rendered"], channel_manifest=loaded["manifest"],
        prod_admission_context=loaded["context"], check_report=loaded["report"], source_repo=repo,
        issued_at=NOW, fresh_until=NOW + timedelta(hours=1), issuer_id="promotion-test-issuer",
        issuer_key_id="promotion-test-issuer-key-v1", signer=key.sign, issuer_public_key=public,
        receipt_store=store, resettable_roots=(repo / "tmp-test", repo / "vault-test"),
    )
    assert receipt["outcome"] == "PASS"

    # A context naming another image than the tested candidate is refused.
    mismatched = copy.deepcopy(loaded["context"])
    mismatched["artifact_digest"] = "sha256:" + "e" * 64
    with pytest.raises(receipts.PromotionReceiptError, match="candidate_identity_mismatch"):
        receipts.build_promotion_test_check_report(
            rendered=loaded["rendered"], channel_manifest=loaded["manifest"],
            prod_admission_context=mismatched,
            check_results={name: True for name in inputs.OBSERVED_CHECKS}, source_repo=repo,
        )


def test_prepare_refuses_a_baseline_other_than_stable(tmp_path, monkeypatch) -> None:
    repo, baseline, sha = _source_repo(tmp_path)
    monkeypatch.setattr(receipts, "_fetch_authoritative_prod_baseline", lambda: baseline)
    observation_path = tmp_path / "observations.json"
    # The run migrated from a revision whose tree is not stable's.
    observation_path.write_text(json.dumps(_observation(sha, sha)))
    with pytest.raises(inputs.ObservationError, match="tested_baseline_is_not_stable"):
        inputs.prepare(observation_path, tmp_path / "inputs", source_repo=repo)


def test_observation_with_missing_check_is_refused() -> None:
    observation = _observation("1" * 40)
    del observation["checks"]["ui"]
    with pytest.raises(inputs.ObservationError, match="observation_checks_invalid"):
        inputs.read_observation(observation)
