"""Pure VM102 DevUI receipt producers over redacted caller-supplied evidence.

No host inspection, network access, deployment, service startup or receipt
persistence occurs here. The shared receipt contract owns validation; this
module owns producer composition and the CLI surface.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from app.builderops.devui_receipt_contract import (
    ANCHOR,
    FIRST_READ_TYPE,
    TARGET,
    TYPES,
    VERDICTS,
    ReceiptValidationError,
    _COMMON_EVIDENCE,
    _contains_secret,
    _dependencies,
    _rollback_refs,
    canonical_digest,
    first_read_record,
    first_read_schema,
    validate_first_read_observation,
    validate_receipt as _validate_receipt_contract,
)
from app.ops.builderops_vm_rebuild_activation import validate_activation_receipt
from app.ops.devsystem_vm102_component_inventory import validate_component_inventory_receipt


__all__ = [
    "ReceiptValidationError",
    "build_first_read_observation",
    "build_receipt",
    "canonical_digest",
    "validate_first_read_observation",
    "validate_receipt",
]


def validate_receipt(
    receipt: Mapping[str, Any], prerequisites: Mapping[str, Any], *, now: datetime | None = None
) -> None:
    """Validate producer output with the shared contract and strong source checks."""
    _validate_receipt_contract(
        receipt,
        prerequisites,
        now=now,
        validate_inventory=validate_component_inventory_receipt,
        validate_activation=validate_activation_receipt,
    )


def build_receipt(
    kind: str,
    evidence: Mapping[str, Any],
    prerequisites: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Produce canonical JSON from explicit evidence, without external effects."""
    try:
        captured = now or datetime.now(timezone.utc)
        expected = _COMMON_EVIDENCE | (
            {"rollback_baseline_state", "previous_identity"} if kind == "deploy" else set()
        )
        if (
            kind not in TYPES
            or not isinstance(evidence, Mapping)
            or set(evidence) != expected
            or _contains_secret(evidence)
        ):
            raise ReceiptValidationError("receipt evidence fields are incomplete or unsupported")
        plain = json.loads(json.dumps(evidence, allow_nan=False))
        inventory, refs = _dependencies(
            kind,
            prerequisites,
            captured,
            validate_inventory=validate_component_inventory_receipt,
            validate_activation=validate_activation_receipt,
        )
        plain["topology"] = sorted(plain["topology"], key=lambda row: row["component_id"])
        plain["operator_evidence_digest"] = canonical_digest(plain)
        receipt = {
            **plain,
            "receipt_type": TYPES[kind],
            "receipt_version": 1,
            "target_vm": TARGET,
            "component_id": "devui_projection",
            "component_inventory_digest": inventory["component_inventory_digest"],
            "source_refs": sorted(
                [ANCHOR, "operator:sha256:" + plain["operator_evidence_digest"], *refs]
            ),
            "verdict": VERDICTS[kind],
            "secret_material": "absent",
            "gaps": [],
            "refusals": ["no_compatible_baseline"]
            if kind == "deploy" and plain["rollback_baseline_state"] == "no_baseline"
            else [],
        }
        if kind == "deploy":
            receipt["rollback_baseline_refs"] = _rollback_refs(
                receipt,
                prerequisites,
                validate_inventory=validate_component_inventory_receipt,
                validate_activation=validate_activation_receipt,
            )
            receipt["source_refs"] = sorted(
                [*receipt["source_refs"], *receipt["rollback_baseline_refs"]]
            )
        receipt["evidence_fingerprint"] = canonical_digest(receipt)
        validate_receipt(receipt, prerequisites, now=captured)
        return receipt
    except ReceiptValidationError:
        raise
    except Exception as exc:
        raise ReceiptValidationError("receipt evidence is invalid") from exc


def build_first_read_observation(
    evidence: Mapping[str, Any],
    prerequisites: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """One closed, derived observation; cannot feed any full-chain producer."""
    captured = now or datetime.now(timezone.utc)
    try:
        receipt = first_read_record(
            evidence,
            prerequisites,
            captured,
            validate_inventory=validate_component_inventory_receipt,
            validate_activation=validate_activation_receipt,
        )
        receipt["evidence_fingerprint"] = canonical_digest(receipt)
        Draft202012Validator(first_read_schema(), format_checker=FormatChecker()).validate(receipt)
        return receipt
    except Exception:
        return {
            "receipt_type": FIRST_READ_TYPE,
            "receipt_version": 1,
            "observed_at": captured.isoformat(),
            "verdict": "refused",
            "refusals": ["first_read_evidence_invalid_or_unavailable"],
            "secret_material": "absent",
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=[*TYPES, "first-read"], required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument(
        "--verify", action="store_true", help="Verify bundle.receipt with bundle.prerequisites"
    )
    args = parser.parse_args(argv)
    try:
        bundle = json.loads(args.bundle.read_text())
        expected = {"receipt" if args.verify else "evidence", "prerequisites"}
        if not isinstance(bundle, dict) or set(bundle) != expected:
            raise ReceiptValidationError("bundle fields are invalid")
        if args.verify:
            receipt = bundle["receipt"]
            if args.kind == "first-read":
                raise ReceiptValidationError(
                    "first-read verification requires retained evidence; use its bounded reader"
                )
            if receipt.get("receipt_type") != TYPES[args.kind]:
                raise ReceiptValidationError("receipt type does not match selected operation")
            validate_receipt(receipt, bundle["prerequisites"])
        else:
            receipt = (
                build_first_read_observation(bundle["evidence"], bundle["prerequisites"])
                if args.kind == "first-read"
                else build_receipt(args.kind, bundle["evidence"], bundle["prerequisites"])
            )
        print(json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False))
        return 2 if receipt.get("verdict") == "refused" else 0
    except Exception:
        print(
            json.dumps(
                {
                    "verdict": "refused",
                    "operation": args.kind,
                    "reason": "runtime_evidence_invalid_or_unavailable",
                    "mutation_performed": False,
                    "secret_material": "absent",
                },
                sort_keys=True,
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
