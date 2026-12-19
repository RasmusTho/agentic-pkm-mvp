"""Record the PROD topology-only cutover receipt (STARTUP-05, issue #4918).

PROD promotion admission (``stable_promotion._pinned_model``) requires
``<deploy root>/ops/deployments/prod-latest.json`` to carry a passing
``fleet_model_fitness.v1`` result for the pinned-image model. A normal deploy
writes that file, but a normal PROD deploy is itself refused until the file
exists. This command writes the first one after an operator has moved the
running PROD fleet onto pinned images with no code or schema change.

It records evidence; it does not change containers. It refuses unless:
- the supplied guard output is a passing pinned-image result for ``prod``;
- every service runs the stated SHA and the stated SHA is the guard's pin;
- the backup, schema, vault and rehearsal evidence files are present;
- no receipt exists yet (a later deploy receipt is never overwritten).

Standard library only, so the operator can run a copy on the PROD VM, where
the installed deploy tooling predates this module.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = "prod-topology-cutover.v1"
GOVERNING_ISSUE = 4918
_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_REQUIRED_EVIDENCE = (
    "prod-db.dump",
    "alembic.txt",
    "containers-before.json",
    "rollback-drill.txt",
    "vault-manifest-before-reboot.txt",
    "vault-manifest-after-reboot.txt",
    "boot-after-reboot.txt",
)


class CutoverRefused(RuntimeError):
    """The evidence does not prove a topology-only pinned-image cutover."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def check_fitness(fitness: Any, sha: str) -> None:
    if not isinstance(fitness, dict):
        raise CutoverRefused("fitness_invalid")
    if (fitness.get("guard") != "fleet_model_fitness.v1" or fitness.get("channel") != "prod"
            or fitness.get("model") != "pinned-image" or fitness.get("ok") is not True
            or fitness.get("violations") != []):
        raise CutoverRefused("fitness_not_passing_pinned_prod")
    if (fitness.get("pin") != sha or fitness.get("api_version_git_sha") != sha
            or fitness.get("api_health_git_sha") != sha or fitness.get("gateway_sha") != sha):
        raise CutoverRefused("fitness_sha_mismatch")
    services = fitness.get("services")
    if not isinstance(services, list) or not all(isinstance(s, dict) for s in services):
        raise CutoverRefused("fitness_services_invalid")
    names = {s.get("service") for s in services}
    if not {"api", "worker", "watcher", "companion-ui"} <= names:
        raise CutoverRefused("fitness_services_incomplete")
    for service in services:
        if (service.get("image_tag") != sha or service.get("app_bind_mount_sources")
                or service.get("state") != "running"):
            raise CutoverRefused("fitness_service_not_pinned")


def build_receipt(*, sha: str, image_digest: str, fitness: dict[str, Any],
                  evidence_dir: Path, recorded_at: str) -> dict[str, Any]:
    if _SHA.fullmatch(sha) is None or _DIGEST.fullmatch(image_digest) is None:
        raise CutoverRefused("identity_invalid")
    check_fitness(fitness, sha)
    missing = [name for name in _REQUIRED_EVIDENCE if not (evidence_dir / name).is_file()]
    if missing:
        raise CutoverRefused("evidence_missing:" + ",".join(missing))
    before = (evidence_dir / "vault-manifest-before-reboot.txt").read_bytes()
    after = (evidence_dir / "vault-manifest-after-reboot.txt").read_bytes()
    if before != after:
        raise CutoverRefused("vault_changed_across_reboot")
    schema = (evidence_dir / "alembic.txt").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[0-9a-z_]+", schema):
        raise CutoverRefused("schema_revision_invalid")
    return {
        "channel": "prod",
        "action": "topology-cutover",
        "schema": SCHEMA,
        "governing_issue": GOVERNING_ISSUE,
        "sha": sha,
        "previous_sha": sha,
        "image": f"ghcr.io/rasmustho/pkm-app:{sha}@{image_digest}",
        "image_digest": image_digest,
        "automatic": False,
        "recorded_at": recorded_at,
        "migration_receipt": {"schema_revision": schema, "migrations_applied": []},
        "fleet_model_fitness": fitness,
        "cutover_evidence": {
            "evidence_dir": str(evidence_dir),
            "database_backup_sha256": _sha256(evidence_dir / "prod-db.dump"),
            "containers_before_sha256": _sha256(evidence_dir / "containers-before.json"),
            "vault_manifest_sha256": "sha256:" + hashlib.sha256(after).hexdigest(),
            "rollback_drill": (evidence_dir / "rollback-drill.txt").read_text(encoding="utf-8").strip(),
            "booted_at_after_reboot": (evidence_dir / "boot-after-reboot.txt").read_text(
                encoding="utf-8").strip(),
        },
    }


def write_receipt(root: Path, receipt: dict[str, Any]) -> Path:
    directory = root / "ops" / "deployments"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / "prod-latest.json"
    temporary = directory / f".prod-latest.json.{os.getpid()}.tmp"
    data = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode("utf-8")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(descriptor, data)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    try:
        # link() fails if a receipt already exists: never replace a deploy receipt.
        os.link(temporary, target)
    except FileExistsError:
        raise CutoverRefused("receipt_already_exists") from None
    finally:
        temporary.unlink()
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, required=True, help="PROD deploy root of the native supervisor")
    parser.add_argument("--sha", required=True, help="SHA PROD runs before and after the cutover")
    parser.add_argument("--image-digest", required=True, help="image index digest of that SHA")
    parser.add_argument("--fitness", type=Path, required=True, help="fleet_model_fitness --json output")
    parser.add_argument("--evidence-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        fitness = json.loads(args.fitness.read_text(encoding="utf-8"))
        receipt = build_receipt(
            sha=args.sha, image_digest=args.image_digest, fitness=fitness,
            evidence_dir=args.evidence_dir.resolve(),
            recorded_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        path = write_receipt(args.root, receipt)
    except (CutoverRefused, OSError, ValueError) as error:
        print(json.dumps({"ok": False, "refused": str(error)}), file=sys.stderr)
        return 78
    print(json.dumps({"ok": True, "receipt": str(path), "sha256": _sha256(path)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
