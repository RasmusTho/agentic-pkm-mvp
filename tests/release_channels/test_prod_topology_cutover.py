from __future__ import annotations

import json

import pytest

from app.release_channels import prod_topology_cutover as cutover
from app.release_channels import stable_promotion

SHA = "a" * 40
DIGEST = "sha256:" + "f" * 64


def _fitness(**overrides):
    services = [{"service": name, "image_tag": SHA, "app_bind_mount_sources": [], "state": "running"}
                for name in ("api", "worker", "watcher", "companion-ui")]
    fitness = {"guard": "fleet_model_fitness.v1", "channel": "prod", "model": "pinned-image", "ok": True,
               "violations": [], "pin": SHA, "api_version_git_sha": SHA, "api_health_git_sha": SHA,
               "gateway_sha": SHA, "services": services}
    fitness.update(overrides)
    return fitness


@pytest.fixture
def evidence(tmp_path):
    directory = tmp_path / "evidence"
    directory.mkdir()
    for name in cutover._REQUIRED_EVIDENCE:
        (directory / name).write_text("x\n")
    (directory / "alembic.txt").write_text("a9d7c5e3b1f0\n")
    return directory


def _run(tmp_path, evidence, fitness):
    path = tmp_path / "fitness.json"
    path.write_text(json.dumps(fitness))
    return cutover.main(["--root", str(tmp_path / "root"), "--sha", SHA, "--image-digest", DIGEST,
                         "--fitness", str(path), "--evidence-dir", str(evidence)])


def test_receipt_satisfies_promotion_cutover_predicate(tmp_path, evidence):
    root = tmp_path / "root"
    with pytest.raises(Exception, match="cutover_receipt_required"):
        stable_promotion._pinned_model(root)
    assert _run(tmp_path, evidence, _fitness()) == 0
    stable_promotion._pinned_model(root)
    receipt = json.loads((root / "ops/deployments/prod-latest.json").read_text())
    assert receipt["action"] == "topology-cutover"
    assert receipt["sha"] == receipt["previous_sha"] == SHA
    assert receipt["migration_receipt"] == {"schema_revision": "a9d7c5e3b1f0", "migrations_applied": []}


@pytest.mark.parametrize("fault", [
    {"ok": False}, {"model": "checkout"}, {"channel": "test"}, {"violations": ["x"]},
    {"gateway_sha": "b" * 40}, {"pin": "b" * 40},
    {"services": [{"service": "api", "image_tag": SHA, "app_bind_mount_sources": [], "state": "running"}]},
])
def test_refuses_unproven_fitness(tmp_path, evidence, fault):
    assert _run(tmp_path, evidence, _fitness(**fault)) == 78
    assert not (tmp_path / "root/ops/deployments/prod-latest.json").exists()


def test_refuses_bind_mounted_service(tmp_path, evidence):
    fitness = _fitness()
    fitness["services"][0]["app_bind_mount_sources"] = ["/srv/app"]
    assert _run(tmp_path, evidence, fitness) == 78


def test_refuses_missing_evidence_or_changed_vault(tmp_path, evidence):
    (evidence / "vault-manifest-after-reboot.txt").write_text("changed\n")
    assert _run(tmp_path, evidence, _fitness()) == 78
    (evidence / "vault-manifest-after-reboot.txt").unlink()
    assert _run(tmp_path, evidence, _fitness()) == 78


def test_never_overwrites_an_existing_receipt(tmp_path, evidence):
    assert _run(tmp_path, evidence, _fitness()) == 0
    path = tmp_path / "root/ops/deployments/prod-latest.json"
    path.write_text('{"action": "deploy"}')
    assert _run(tmp_path, evidence, _fitness()) == 78
    assert json.loads(path.read_text()) == {"action": "deploy"}
