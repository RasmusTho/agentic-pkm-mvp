"""Build STARTUP-04 promotion-test inputs from one isolated runner observation (#6856).

The runner (`scripts/promotion_test/`) starts an empty database, migrates it with the
image PROD runs, migrates it again with the candidate, and starts the candidate api
and companion UI inside an isolated Docker instance. It records what it observed in
`observations.json`. This module turns that observation into the render, the
ChannelManifest, the PROD admission context and the check report that the unchanged
`promotion_receipt promotion-test-verify` writer signs.

The isolated stack has no model access, no embedding index service, no worker or
watcher and an empty vault. The owner decided on 2026-12-18 that smoke and UI pass
when those named dependencies are the only failures in the health report. Any other
required failure fails the check. The PROD deploy health gate still requires full
health after the update.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

OBSERVATION_VERSION = "promotion-test-observation.v1"
CHANNEL = "promotion-test"
DATABASE_IDENTITY = "promotion-test-db-v1"
VAULT_IDENTITY = "promotion-test-vault-v1"
GATEWAY_PORT = 18091
GATEWAY_IDENTITY = "promotion-test-gateway-v1"
SECRET_REFERENCE = "secret://promotion-test/config-runtime-defaults"

# Owner decision 2026-12-18: the four dependencies the isolated stack lacks.
HEALTH_EXCEPTIONS: Mapping[str, Mapping[str, frozenset[str]]] = {
    "model access": {
        "checks": frozenset({"llm_access", "llm_task_routes"}),
        "runtime": frozenset({"llm"}),
    },
    "embedding index service": {
        "checks": frozenset({"embedding_index"}),
        "runtime": frozenset(),
    },
    "background processes": {
        "checks": frozenset({"index_outbox"}),
        "runtime": frozenset({"watcher", "worker"}),
    },
    "vault content": {"checks": frozenset(), "runtime": frozenset()},
}
EXCEPTED_CHECKS = frozenset().union(*(group["checks"] for group in HEALTH_EXCEPTIONS.values()))
EXCEPTED_RUNTIME = frozenset().union(*(group["runtime"] for group in HEALTH_EXCEPTIONS.values()))

OBSERVED_CHECKS = ("readiness", "schema", "smoke", "ui", "version")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_REPOSITORY = re.compile(r"ghcr\.io/[a-z0-9._/-]+\Z")
_IMAGE = re.compile(r"[a-z0-9./-]+@sha256:[0-9a-f]{64}\Z")
_REVISION = re.compile(r"[A-Za-z0-9._-]+\Z")
_DATE = re.compile(r"[0-9]{8}\Z")
_CONFIG = re.compile(r"sha256:[0-9a-f]{64}\Z")


class ObservationError(ValueError):
    """The runner observation cannot become promotion-test inputs."""


def health_failures(payload: object) -> tuple[list[str], list[str]]:
    """Return (unexcepted failures, excepted failures) of one api health payload.

    A payload that is not a well-formed health object is one unexcepted failure.
    """
    if not isinstance(payload, Mapping):
        return ["health_payload_invalid"], []
    checks = payload.get("checks")
    runtime = payload.get("runtime")
    if not isinstance(checks, Mapping) or not isinstance(runtime, Mapping):
        return ["health_payload_invalid"], []
    unexpected: list[str] = []
    excepted: list[str] = []
    for name, check in sorted(checks.items()):
        if not isinstance(check, Mapping):
            unexpected.append(f"checks.{name}")
            continue
        if check.get("required") is True and check.get("ok") is not True:
            (excepted if name in EXCEPTED_CHECKS else unexpected).append(f"checks.{name}")
    for name, status in sorted(runtime.items()):
        if not isinstance(status, Mapping) or status.get("ok") is not True:
            (excepted if name in EXCEPTED_RUNTIME else unexpected).append(f"runtime.{name}")
    return unexpected, excepted


def health_passes(payload: object) -> bool:
    """Smoke/UI health rule: pass when only the named exceptions fail."""
    unexpected, _ = health_failures(payload)
    return not unexpected


def _require(mapping: Mapping[str, Any], key: str, pattern: re.Pattern[str]) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ObservationError(f"observation_field_invalid:{key}")
    return value


def read_observation(value: object) -> dict[str, Any]:
    """Validate one runner observation."""
    if not isinstance(value, Mapping) or value.get("observation_version") != OBSERVATION_VERSION:
        raise ObservationError("observation_version_invalid")
    observation: dict[str, Any] = {
        "candidate_sha": _require(value, "candidate_sha", _SHA),
        # The PROD revision whose image built the baseline schema in this run.
        "baseline_sha": _require(value, "baseline_sha", _SHA),
        "baseline_image": _require(value, "baseline_image", _IMAGE),
        "repository": _require(value, "repository", _REPOSITORY),
        "image_index_digest": _require(value, "image_index_digest", _DIGEST),
        "platform_digest": _require(value, "platform_digest", _DIGEST),
        "database_image": _require(value, "database_image", _IMAGE),
        "config_identity": _require(value, "config_identity", _CONFIG),
        "schema_head": _require(value, "schema_head", _REVISION),
        "observed_on": _require(value, "observed_on", _DATE),
    }
    checks = value.get("checks")
    if (
        not isinstance(checks, Mapping)
        or set(checks) != set(OBSERVED_CHECKS)
        or any(type(result) is not bool for result in checks.values())
    ):
        raise ObservationError("observation_checks_invalid")
    observation["checks"] = {name: checks[name] for name in OBSERVED_CHECKS}
    return observation


def build_inputs(observation: Mapping[str, Any], *, stable_sha: str) -> dict[str, dict[str, Any]]:
    """Return manifest, rendered, context for one validated observation."""
    from app.release_channels.channel_manifest import render_channel_manifest

    if _SHA.fullmatch(stable_sha) is None:
        raise ObservationError("stable_sha_invalid")
    identities = {
        "database": DATABASE_IDENTITY,
        "vault": VAULT_IDENTITY,
        "config": observation["config_identity"],
        "migration": "alembic:" + observation["schema_head"],
    }
    manifest = {
        "schema_version": "channel-manifest.v1",
        "channel": CHANNEL,
        "mode": "promotion",
        "intent": "promotion",
        "compose_project": "pkm-" + CHANNEL,
        "artifact": {
            "repository": observation["repository"],
            "image_index_digest": observation["image_index_digest"],
            "platform_digest": observation["platform_digest"],
            "source_sha": observation["candidate_sha"],
        },
        "identities": identities,
        "llm_policy": "declared-required",
        "gateway": {"port": GATEWAY_PORT, "identity": GATEWAY_IDENTITY},
        # The stack's only credential is the repository default database login.
        "secret_references": [SECRET_REFERENCE],
    }
    compose = {
        "services": {
            "api": {
                "image": observation["repository"] + "@" + observation["platform_digest"],
                "read_only": True,
                "volumes": [{"type": "volume", "source": VAULT_IDENTITY, "target": "/app/vault"}],
            },
            "database": {
                "image": observation["database_image"],
                "volumes": [{
                    "type": "volume", "source": DATABASE_IDENTITY,
                    "target": "/var/lib/postgresql/data",
                }],
            },
        },
        "volumes": {DATABASE_IDENTITY: {}, VAULT_IDENTITY: {}},
        "x-startup-identities": dict(identities),
    }
    rendered = render_channel_manifest(
        manifest, compose, channel=CHANNEL, mode="promotion", intent="promotion",
    )
    context = {
        "artifact_digest": observation["image_index_digest"],
        "config_identity": observation["config_identity"],
        "migration_baseline_identity": "git:" + stable_sha,
        "test_identity": "promotion-test:" + observation["observed_on"],
        "vault_identity": VAULT_IDENTITY,
        "schema_identity": "alembic:" + observation["schema_head"],
    }
    return {"manifest": manifest, "rendered": rendered, "context": context}


def _tree(repo: Path, sha: str) -> str:
    completed = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", sha + "^{tree}"],
        cwd=repo, capture_output=True, text=True, check=False,
    )
    tree = completed.stdout.strip()
    if completed.returncode != 0 or re.fullmatch(r"[0-9a-f]{40}", tree) is None:
        raise ObservationError("baseline_tree_unavailable")
    return tree


def prepare(observation_path: Path, out_dir: Path, *, source_repo: Path) -> dict[str, str]:
    """Write manifest, rendered, context and check report beside each other."""
    from app.release_channels import promotion_receipt as receipts

    observation = read_observation(json.loads(observation_path.read_text(encoding="utf-8")))
    stable_sha = receipts._resolve_authoritative_prod_baseline(source_repo)
    # The writer labels the run with the current stable. Refuse unless the run's
    # baseline image was built from exactly stable's tree, so the signed migration
    # path is the one the runner exercised.
    if _tree(source_repo, observation["baseline_sha"]) != _tree(source_repo, stable_sha):
        raise ObservationError("tested_baseline_is_not_stable")
    inputs = build_inputs(observation, stable_sha=stable_sha)
    report = receipts.build_promotion_test_check_report(
        rendered=inputs["rendered"],
        channel_manifest=inputs["manifest"],
        prod_admission_context=inputs["context"],
        check_results=observation["checks"],
        source_repo=source_repo,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    written = {}
    for name, payload in (*inputs.items(), ("report", report)):
        path = out_dir / f"{name}.json"
        path.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        written[name] = str(path)
    return written


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.release_channels.promotion_test_inputs")
    commands = parser.add_subparsers(dest="command", required=True)
    smoke = commands.add_parser("health", help="apply the smoke/UI health rule to one payload")
    smoke.add_argument("--payload", type=Path, required=True)
    prep = commands.add_parser("prepare", help="build the writer inputs from observations.json")
    prep.add_argument("--observations", type=Path, required=True)
    prep.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "health":
        try:
            payload = json.loads(args.payload.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        unexpected, excepted = health_failures(payload)
        print(json.dumps({"ok": not unexpected, "unexpected": unexpected, "excepted": excepted}))
        return 0 if not unexpected else 1
    from app.release_channels.promotion_receipt import PromotionReceiptError

    try:
        written = prepare(args.observations, args.out, source_repo=Path(__file__).resolve().parents[2])
    except (ObservationError, PromotionReceiptError, ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, **written}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
