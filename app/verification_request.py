"""Pure verification dispatch wire contract for producers and read-only identity consumers.

This module deliberately has no dispatcher, store, network or application bootstrap imports.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Mapping, Sequence, TypeGuard

LEGACY_CONTRACT_VERSION = "verification_dispatch_request.v1"
PREVIOUS_CONTRACT_VERSION = "verification_dispatch_request.v2"
CONTRACT_VERSION = "verification_dispatch_request.v3"

# Keep every issue-snapshot producer and verification consumer inside one
# bounded multi-issue authority contract. The normal case remains one closing
# issue; ten leaves room for an explicitly approved batch without permitting
# PR-controlled API fan-out.
MAX_CLOSING_ISSUES = 10


def verification_run_id_for_canary(
    repository: str, pr_number: int, stage: str
) -> str:
    """Derive the stable run identity shared by canary request consumers."""

    identity = json.dumps(
        [repository.casefold(), pr_number, stage],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return f"vrun-{hashlib.sha256(identity.encode()).hexdigest()[:16]}"


_REQUEST_FIELDS_V1 = (
    "contract_version",
    "stage",
    "repository",
    "pr_number",
    "linked_issue",
    "supporting_issues",
    "current_head_sha",
    "source_workflow",
    "artifact_provenance",
    "evidence_pack",
    "live_truth",
    "generated_at",
    "idempotency_key",
)
_REQUEST_FIELDS_V2 = (
    *_REQUEST_FIELDS_V1[:5],
    "closing_issues",
    *_REQUEST_FIELDS_V1[5:],
)
_REQUEST_FIELDS = (
    *_REQUEST_FIELDS_V2[:6],
    "final_review_rounds",
    *_REQUEST_FIELDS_V2[6:],
)
_REQUEST_FIELDS_WITH_CANARY = (*_REQUEST_FIELDS, "canary_identity")
_CANARY_IDENTITY_FIELDS = frozenset(
    {
        "schema_version",
        "repository",
        "issue_number",
        "pr_number",
        "head_sha",
        "verification_run_id",
        "route_lineage_id",
        "route_decision_id",
        "route_decision_hash",
        "semantic_hashes",
        "attempts",
        "receipt_hash",
    }
)
_CANARY_ATTEMPT_IDENTITY_FIELDS = frozenset(
    {
        "attempt_id",
        "attempt_hash",
        "attempt_number",
        "repository",
        "route_lineage_id",
        "route_decision_id",
        "route_decision_hash",
        "semantic_hashes",
    }
)
_NESTED_REQUEST_FIELDS = {
    "source_workflow": ("name", "run_id", "run_attempt", "head_sha"),
    "artifact_provenance": (
        "workflow_run_id",
        "repository_id",
        "artifact_name",
    ),
    "evidence_pack": (
        "contract",
        "workflow_name",
        "artifact_name",
        "repository",
        "pr_number",
        "head_sha",
    ),
    "live_truth": (
        "repository",
        "pr_number",
        "current_head_sha",
        "source_run_id",
    ),
}


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _positive_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _closed_projection(
    value: Mapping[str, object], *, fields: Sequence[str], location: str
) -> dict[str, object]:
    if any(not isinstance(key, str) or key not in fields for key in value):
        raise ValueError(
            f"verification request contains unknown properties in {location}"
        )
    if any(field not in value for field in fields):
        raise ValueError(
            f"verification request is missing required properties in {location}"
        )
    return {field: value[field] for field in fields}


def _canonical_request_projection(request: Mapping[str, object]) -> dict[str, object]:
    """Return the only request shape permitted to cross into durable state."""
    version = request.get("contract_version")
    fields = (
        _REQUEST_FIELDS_V1
        if version == LEGACY_CONTRACT_VERSION
        else _REQUEST_FIELDS_V2
        if version == PREVIOUS_CONTRACT_VERSION
        else _REQUEST_FIELDS_WITH_CANARY
        if version == CONTRACT_VERSION and "canary_identity" in request
        else _REQUEST_FIELDS
    )
    projected = _closed_projection(request, fields=fields, location="request")
    for field, nested_fields in _NESTED_REQUEST_FIELDS.items():
        value = projected.get(field)
        if not isinstance(value, Mapping):
            raise ValueError(f"malformed verification {field.replace('_', '-')} identity")
        projected[field] = _closed_projection(
            value, fields=nested_fields, location=field
        )
    supporting_issues = projected.get("supporting_issues")
    if isinstance(supporting_issues, list):
        projected["supporting_issues"] = list(supporting_issues)
    closing_issues = projected.get("closing_issues")
    if isinstance(closing_issues, list):
        projected["closing_issues"] = list(closing_issues)
    return projected


def _validate_canary_identity(
    request: Mapping[str, object],
    *,
    repository: str,
    issue_number: int,
    pr_number: int,
    head_sha: str,
    idempotency_key: str,
) -> None:
    value = request.get("canary_identity")
    if value is None:
        return
    if not isinstance(value, Mapping) or set(value) != _CANARY_IDENTITY_FIELDS:
        raise ValueError("verification request canary identity is malformed")
    if (
        value.get("schema_version") != "builder_execution_routing_canary.v1"
        or not isinstance(value.get("repository"), str)
        or value.get("repository", "").casefold() != repository.casefold()
        or not _positive_int(value.get("issue_number"))
        or not _positive_int(value.get("pr_number"))
        or value.get("issue_number") != issue_number
        or value.get("pr_number") != pr_number
        or value.get("head_sha") != head_sha
        or value.get("verification_run_id")
        != verification_run_id_for_canary(repository, pr_number, "verification")
        or not isinstance(value.get("route_lineage_id"), str)
        or not value.get("route_lineage_id")
        or not isinstance(value.get("route_decision_id"), str)
        or not value.get("route_decision_id")
        or not isinstance(value.get("route_decision_hash"), str)
        or re.fullmatch(r"[0-9a-f]{64}", value["route_decision_hash"]) is None
        or not isinstance(value.get("receipt_hash"), str)
        or re.fullmatch(r"[0-9a-f]{64}", value["receipt_hash"]) is None
    ):
        raise ValueError("verification request canary identity is malformed")
    semantic_hashes = value.get("semantic_hashes")
    if (
        not isinstance(semantic_hashes, Mapping)
        or set(semantic_hashes)
        != {"context_pack_hash", "authority_hash", "verification_profile_hash"}
        or any(
            not isinstance(semantic_hashes.get(key), str)
            or re.fullmatch(r"[0-9a-f]{64}", semantic_hashes[key]) is None
            for key in semantic_hashes
        )
    ):
        raise ValueError("verification request canary identity is malformed")
    attempts = value.get("attempts")
    if not isinstance(attempts, list) or not 1 <= len(attempts) <= 2:
        raise ValueError("verification request canary identity is malformed")
    for expected_number, attempt in enumerate(attempts, start=1):
        if (
            not isinstance(attempt, Mapping)
            or set(attempt) != _CANARY_ATTEMPT_IDENTITY_FIELDS
        ):
            raise ValueError("verification request canary identity is malformed")
        attempt_hashes = attempt.get("semantic_hashes")
        if (
            not _positive_int(attempt.get("attempt_number"))
            or attempt.get("attempt_number") != expected_number
            or not isinstance(attempt.get("attempt_id"), str)
            or not attempt.get("attempt_id")
            or not isinstance(attempt.get("attempt_hash"), str)
            or re.fullmatch(r"[0-9a-f]{64}", attempt["attempt_hash"]) is None
            or attempt.get("repository") != value.get("repository")
            or attempt.get("route_lineage_id") != value.get("route_lineage_id")
            or attempt.get("route_decision_id") != value.get("route_decision_id")
            or attempt.get("route_decision_hash") != value.get("route_decision_hash")
            or attempt_hashes != semantic_hashes
        ):
            raise ValueError("verification request canary identity is malformed")


def _required_string(request: Mapping[str, object], field: str) -> str:
    value = request.get(field)
    if not isinstance(value, str) or not value:
        raise ValueError("malformed verification dispatch request")
    return value


def _required_mapping(
    request: Mapping[str, object], field: str
) -> Mapping[str, object]:
    value = request.get(field)
    if not isinstance(value, Mapping):
        raise ValueError(f"malformed verification {field.replace('_', '-')} identity")
    return value


def _required_positive_int(request: Mapping[str, object], field: str) -> int:
    value = request.get(field)
    if not _positive_int(value):
        raise ValueError("malformed verification dispatch request")
    return value


def _validate_request(
    request: Mapping[str, object], *, allow_legacy_audit: bool = False
) -> None:
    if "base_ref" in request or "head_ref" in request:
        raise ValueError("verification request contains untrusted branch refs")
    required_strings = {
        "contract_version",
        "stage",
        "repository",
        "current_head_sha",
        "idempotency_key",
        "generated_at",
    }
    strings = {field: _required_string(request, field) for field in required_strings}
    if request["contract_version"] not in {
        LEGACY_CONTRACT_VERSION,
        PREVIOUS_CONTRACT_VERSION,
        CONTRACT_VERSION,
    } or request["stage"] != "verification":
        raise ValueError("unsupported verification dispatch request")
    pr_number = _required_positive_int(request, "pr_number")
    linked_issue = _required_positive_int(request, "linked_issue")
    supporting_issues = request.get("supporting_issues")
    if (
        not isinstance(supporting_issues, list)
        or any(not _positive_int(value) for value in supporting_issues)
        or len(set(supporting_issues)) != len(supporting_issues)
        or linked_issue in supporting_issues
    ):
        raise ValueError("verification request supporting issues are malformed")
    if (
        request["contract_version"] == LEGACY_CONTRACT_VERSION
        and not allow_legacy_audit
    ):
        raise ValueError(
            "legacy verification request does not authenticate closing authority; "
            "fresh v2 artifact required"
        )
    if request["contract_version"] in {PREVIOUS_CONTRACT_VERSION, CONTRACT_VERSION}:
        closing_issues = request.get("closing_issues")
        if (
            not isinstance(closing_issues, list)
            or not closing_issues
            or len(closing_issues) > MAX_CLOSING_ISSUES
            or any(not _positive_int(value) for value in closing_issues)
            or len(set(closing_issues)) != len(closing_issues)
            or not set(closing_issues).issubset({linked_issue, *supporting_issues})
        ):
            raise ValueError("verification request closing issues are malformed")
    if request["contract_version"] == CONTRACT_VERSION:
        final_review_rounds = request.get("final_review_rounds")
        if (
            not isinstance(final_review_rounds, int)
            or isinstance(final_review_rounds, bool)
            or final_review_rounds not in {1, 2}
        ):
            raise ValueError("verification final review rounds are malformed")
    repository = strings["repository"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or any(
        component in {".", ".."} for component in repository.split("/")
    ):
        raise ValueError("malformed verification repository identity")
    head_sha = strings["current_head_sha"]
    if not re.fullmatch(r"[0-9a-fA-F]{40}", head_sha):
        raise ValueError("malformed verification head identity")
    source = _required_mapping(request, "source_workflow")
    source_name = _required_string(source, "name")
    source_run_id = _required_positive_int(source, "run_id")
    _required_positive_int(source, "run_attempt")
    source_head_sha = _required_string(source, "head_sha")
    expected_source_name = (
        "CI"
        if request["contract_version"] == LEGACY_CONTRACT_VERSION
        and allow_legacy_audit
        else "CI Smoke"
    )
    if source_name != expected_source_name or source_head_sha != head_sha:
        raise ValueError("malformed verification source identity")
    artifact_provenance = _required_mapping(request, "artifact_provenance")
    _required_positive_int(artifact_provenance, "workflow_run_id")
    _required_positive_int(artifact_provenance, "repository_id")
    artifact_name = _required_string(artifact_provenance, "artifact_name")
    expected_artifact_name = f"verification-dispatch-{pr_number}-{head_sha}"
    if artifact_name != expected_artifact_name:
        raise ValueError("malformed verification artifact provenance")
    evidence_pack = _required_mapping(request, "evidence_pack")
    evidence_contract = _required_string(evidence_pack, "contract")
    evidence_workflow = _required_string(evidence_pack, "workflow_name")
    evidence_artifact = _required_string(evidence_pack, "artifact_name")
    evidence_repository = _required_string(evidence_pack, "repository")
    evidence_pr_number = _required_positive_int(evidence_pack, "pr_number")
    evidence_head_sha = _required_string(evidence_pack, "head_sha")
    if (
        evidence_contract != "pr_evidence_pack"
        or evidence_workflow != "PR Evidence Pack"
        or evidence_artifact != f"pr-evidence-pack-{pr_number}"
        or evidence_repository != repository
        or evidence_pr_number != pr_number
        or evidence_head_sha != head_sha
    ):
        raise ValueError("malformed verification evidence-pack identity")
    live_truth = _required_mapping(request, "live_truth")
    live_repository = _required_string(live_truth, "repository")
    live_pr_number = _required_positive_int(live_truth, "pr_number")
    live_head_sha = _required_string(live_truth, "current_head_sha")
    live_source_run_id = _required_positive_int(live_truth, "source_run_id")
    if (
        live_repository != repository
        or live_pr_number != pr_number
        or live_head_sha != head_sha
        or live_source_run_id != source_run_id
    ):
        raise ValueError("verification live truth does not match request identity")
    identity = {
        "contract_version": strings["contract_version"],
        "head_sha": head_sha,
        "pr_number": pr_number,
        "repository": repository,
        "stage": strings["stage"],
    }
    expected = hashlib.sha256(_json(identity).encode()).hexdigest()
    if strings["idempotency_key"] != expected:
        raise ValueError("verification request idempotency key does not match identity")
    _validate_canary_identity(
        request,
        repository=repository,
        issue_number=linked_issue,
        pr_number=pr_number,
        head_sha=head_sha,
        idempotency_key=strings["idempotency_key"],
    )


def validate_supporting_authority(
    loaded: object, request: Mapping[str, object]
) -> list[int]:
    """Validate the durable cumulative supporting evidence for a run."""
    requested = request.get("supporting_issues")
    if (
        not isinstance(loaded, list)
        or any(not _positive_int(issue) for issue in loaded)
        or len(set(loaded)) != len(loaded)
        or not isinstance(requested, list)
        or not set(requested).issubset(loaded)
    ):
        raise ValueError("verification canonical supporting authority is malformed")
    return loaded


def _request_closing_authority(request: Mapping[str, object]) -> list[int]:
    if request.get("contract_version") not in {
        PREVIOUS_CONTRACT_VERSION,
        CONTRACT_VERSION,
    }:
        raise ValueError("verification closing authority requires a v2+ artifact")
    closing = request.get("closing_issues")
    if not isinstance(closing, list):
        raise ValueError("verification closing authority is malformed")
    return list(closing)


def validate_closing_authority(
    loaded: object, request: Mapping[str, object]
) -> list[int]:
    requested = _request_closing_authority(request)
    if (
        not isinstance(loaded, list)
        or any(not _positive_int(issue) for issue in loaded)
        or len(set(loaded)) != len(loaded)
        or loaded != requested
    ):
        raise ValueError("verification canonical closing authority is malformed")
    return loaded


@dataclass(frozen=True)
class VerificationRun:
    run_id: str
    idempotency_key: str
    repository: str
    pr_number: int
    requested_head_sha: str
    current_head_sha: str
    verified_head_sha: str | None
    stage: str
    status: str
    authority_state: str
    claimed_by: str | None
    lease_id: str | None
    lease_expires_at: str | None
    coordinator_session_id: str | None
    request: dict[str, object]
    supporting_authority: tuple[int, ...]
    closing_authority: tuple[int, ...]
    repair_budget_policy: str
    context_pack: dict[str, object] | None
    terminal_receipt: dict[str, object] | None
    stop_reason: str | None
    retry_after: str | None

    @property
    def head_sha(self) -> str:
        """Compatibility name for the lease-fenced current PR head."""
        return self.current_head_sha
