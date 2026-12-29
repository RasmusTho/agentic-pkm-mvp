"""Finite managed transports into the existing Cockpit read model.

Source permissions stay with the authenticated API and gh. Candidate documents
are baked, content-addressed image inputs, never an operator-selected directory.
This module has no source writes, store fallback, or Product bootstrap.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.builderops.verification_request import (
    VerificationRun,
    _canonical_request_projection,
    _validate_request,
    validate_supporting_authority,
    validate_closing_authority,
    verification_run_id_for_canary,
)
from app.builderops import cockpit_docs_plane, cockpit_github_plane
from app.builderops.cockpit_chain import parse_timestamp
from app.builderops.devui_focus_inputs import FocusInputError, read_focus_inputs
from app.builderops.devui_assets import validate_packaged_assets
from app.builderops.devui_component_evidence import read_component_time
from app.builderops.issue_delivery_readback import (
    TASK_CONTRACT as ISSUE_DELIVERY_TASK_CONTRACT,
    CANDIDATE_TASK_CONTRACT,
    read_issue_delivery_projection,
)
from app.builderops.cockpit_registry import _SourceRead, _Sources, compose_registry
from app.builderops.control_plane.client import (
    BuilderOpsControlPlaneClient,
    ClientConfig,
    ControlPlaneAuthError,
    ControlPlaneScopeError,
    ControlPlaneUnavailableError,
    StaleLeaseError,
)
from app.builderops.control_plane.models import EnvelopeValidationError, canonical_repository
from app.builderops.control_plane.issue_delivery import (
    QUALIFIED_REPOSITORY, CANDIDATE_CONTRACT_VERSIONS, TWO_SOURCE_VERSIONS, SECOND_REPOSITORY,
)

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}\Z")
_SHA = re.compile(r"[a-f0-9]{40}\Z")
_MAX_TASKS = 200
_MAX_RECEIPTS = 200
_MAX_ISSUE_DELIVERY_READBACKS = 10


class SourceConfigurationError(ValueError):
    """Contradictory managed source configuration; safe to report by type only."""


class SourceReadRefusal(ValueError):
    """A bounded source observation cannot support its claim."""


@dataclass(frozen=True)
class SourceConfiguration:
    repository: str | None
    authority_epoch: int | None
    api_environment: Mapping[str, str] = field(repr=False)
    github_enabled: bool
    github_config_dir: Path | None
    candidate_root: Path
    candidate_sha: str
    receipt_dir: Path | None = None
    image_digest: str = ""
    config_fingerprint: str = ""

    def component_time(self) -> str | None:
        """Reopen the publication on each read using the immutable listener identity."""
        if not self.receipt_dir or not self.image_digest or not self.config_fingerprint:
            return None
        return read_component_time(
            self.receipt_dir, source_sha=self.candidate_sha,
            image_digest=self.image_digest, config_fingerprint=self.config_fingerprint,
        )


def _manifest(root: Path) -> dict[str, Any]:
    if root.is_symlink() or (root / "manifest.json").is_symlink():
        raise SourceReadRefusal("candidate_path_refused")
    value = json.loads((root / "manifest.json").read_text())
    if not isinstance(value, dict):
        raise SourceReadRefusal("candidate_manifest_invalid")
    return value


def load_source_configuration(
    environment: Mapping[str, str], *, candidate_root: Path, source_sha: str
) -> SourceConfiguration:
    repo = environment.get("DEVUI_REPOSITORY", "")
    epoch = environment.get("DEVUI_BUILDEROPS_AUTHORITY_EPOCH", "")
    github = environment.get("DEVUI_GITHUB_ENABLED", "false")
    api = {
        key: environment[key]
        for key in ("BUILDEROPS_API_URL", "BUILDEROPS_API_TOKEN", "BUILDEROPS_API_TOKEN_FILE")
        if environment.get(key)
    }
    try:
        if repo:
            repo = canonical_repository(repo)
        if epoch and (not epoch.isascii() or not epoch.isdecimal() or int(epoch) < 1):
            raise SourceConfigurationError()
        if github not in {"true", "false"} or (not repo and (api or epoch or github == "true")):
            raise SourceConfigurationError()
        if any(
            environment.get(key)
            for key in (
                "COCKPIT_REGISTRY_DB",
                "COCKPIT_DOCS_ROOT",
                "COCKPIT_GITHUB_REPO",
                "DEVUI_DOCS_ROOT",
                "BUILDEROPS_STORE_MODE",
                "BUILDEROPS_DATABASE_URL",
            )
        ):
            raise SourceConfigurationError()
        if api.get("BUILDEROPS_API_TOKEN") and api.get("BUILDEROPS_API_TOKEN_FILE"):
            raise SourceConfigurationError()
        if url := api.get("BUILDEROPS_API_URL"):
            parsed = urlsplit(url)
            if (
                parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or parsed.path not in {"", "/"}
                or not parsed.hostname
            ):
                raise SourceConfigurationError()
            if parsed.scheme != "https":
                if parsed.scheme != "http" or not ip_address(parsed.hostname).is_loopback:
                    raise SourceConfigurationError()
        if github == "true" and environment.get("GH_HOST", "github.com") != "github.com":
            raise SourceConfigurationError()
        if repo and (candidate_root / "manifest.json").exists():
            identity = _manifest(candidate_root)
            if identity.get("repository") != repo or identity.get("source_sha") != source_sha:
                raise SourceConfigurationError()
    except (ValueError, OSError, TypeError, EnvelopeValidationError) as exc:
        raise SourceConfigurationError("managed source binding is invalid") from exc
    return SourceConfiguration(
        repo or None,
        int(epoch) if epoch else None,
        api,
        github == "true",
        Path(environment["GH_CONFIG_DIR"]) if environment.get("GH_CONFIG_DIR") else None,
        candidate_root,
        source_sha,
        receipt_dir=Path(environment["DEVUI_VM102_RECEIPT_DIR"]) if environment.get("DEVUI_VM102_RECEIPT_DIR") else None,
        image_digest=environment.get("DEVUI_IMAGE_DIGEST", ""),
        config_fingerprint=environment.get("DEVUI_CONFIG_FINGERPRINT", ""),
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _reference(row: dict[str, Any], *, repository: str) -> dict[str, Any]:
    envelope = row.get("authority_envelope")
    if not isinstance(envelope, dict) or envelope.get("repository") != repository:
        raise SourceReadRefusal("repository_mismatch")
    return envelope


def _task(row: dict[str, Any], *, repository: str) -> dict[str, Any] | None:
    _reference(row, repository=repository)
    payload = row.get("payload")
    delivery = payload.get("issue_delivery") if isinstance(payload, dict) else None
    sources = delivery.get("delivery_sources") if isinstance(delivery, dict) else None
    issue_repository = repository
    if isinstance(delivery, dict) and "delivery_sources" in delivery:
        if (
            not isinstance(sources, dict)
            or set(sources) != {"contract_version", "repository", "source_revision",
                                "issue_repository", "workflow_repository", "workflow_source_revision"}
            or repository != SECOND_REPOSITORY
            or sources.get("repository") != repository
            or sources.get("contract_version") not in TWO_SOURCE_VERSIONS
            or sources.get("issue_repository") != QUALIFIED_REPOSITORY
            or sources.get("workflow_repository") != QUALIFIED_REPOSITORY
            or sources.get("source_revision") != delivery.get("source_revision")
            or any(not isinstance(sources.get(key), str) or _SHA.fullmatch(sources[key]) is None
                   for key in ("source_revision", "workflow_source_revision"))
        ):
            raise SourceReadRefusal("issue_delivery_task_binding_invalid")
        issue_repository = QUALIFIED_REPOSITORY
    if (
        row.get("repository") != repository
        or not isinstance(payload, dict)
        or ("repo" in payload and payload["repo"] != issue_repository)
    ):
        raise SourceReadRefusal("task_scope_mismatch")
    task_id = row.get("task_id")
    if (
        not isinstance(task_id, str)
        or _ID.fullmatch(task_id) is None
        or ("task_id" in payload and payload["task_id"] != task_id)
    ):
        raise SourceReadRefusal("task_identity_invalid")
    if (
        type(row.get("version")) is not int
        or row["version"] < 1
        or parse_timestamp(row.get("updated_at")) is None
    ):
        raise SourceReadRefusal("task_version_invalid")
    if not isinstance(row.get("state"), str):
        raise SourceReadRefusal("task_state_invalid")
    lease = row.get("lease")
    if lease is not None and (
        not isinstance(lease, dict)
        or lease.get("repository") != repository
        or lease.get("resource_id") != task_id
        or lease.get("lease_kind") != "task"
        or not isinstance(lease.get("holder"), str)
        or type(lease.get("fencing_token")) is not int
        or lease["fencing_token"] < 1
        or parse_timestamp(lease.get("expires_at")) is None
        or (lease.get("updated_at") is not None and parse_timestamp(lease["updated_at"]) is None)
    ):
        raise SourceReadRefusal("task_lease_mismatch")
    # The API also stores generic CLI tasks and native verification documents.
    # Neither supplies the GitHub-Issue subject required by the existing Now
    # adapter. Keep their addressed observations explicit without guessing an
    # issue/title or treating them as malformed Cockpit task records.
    if not {"repo", "task_id", "issue_number", "title"}.issubset(payload):
        return None
    if (
        (payload.get("status") is not None and payload["status"] != row.get("state"))
        or type(payload.get("issue_number")) is not int
        or payload["issue_number"] <= 0
        or not isinstance(payload.get("title"), str)
        or not payload["title"].strip()
        or (
            payload.get("last_heartbeat_at") is not None
            and parse_timestamp(payload["last_heartbeat_at"]) is None
        )
    ):
        raise SourceReadRefusal("task_payload_invalid")
    # Copy only existing Cockpit fields; never expose the authority envelope or
    # arbitrary source payload (including embedded credentials/diagnostics).
    result = {
        key: payload[key]
        for key in (
            "task_id",
            "repo",
            "issue_number",
            "title",
            "why_now",
            "status",
            "priority",
            "created_at",
            "updated_at",
            "last_heartbeat_at",
            "linked_pr",
            "blocked_reason",
            "sync_state",
        )
        if key in payload
    }
    result["updated_at"], result["status"] = row["updated_at"], row["state"]
    # TaskRecord.to_dict carries a mapping; the existing Cockpit seam expects
    # the equivalent database JSON representation, with the same source fields.
    if isinstance(result.get("sync_state"), dict):
        result["sync_state"] = json.dumps(result["sync_state"])
    if lease is not None:
        result.update(claimed_by=lease["holder"], lease_expires_at=lease["expires_at"])
        # The lease writer owns activity across claim, heartbeat and completion.
        # Keep that timestamp distinct from task updates and native heartbeats.
        if lease.get("updated_at") is not None:
            result["lease_updated_at"] = lease["updated_at"]
    delivery = payload.get("issue_delivery")
    if delivery is not None:
        expected = {
            "contract", "task_record_version", "approval_id",
            "approval_manifest_hash", "operation_key", "authority_epoch",
            "issue_node_id", "issue_body_hash", "acceptance_criteria_hash",
            "source_revision",
        }
        if sources is not None:
            expected.add("delivery_sources")
        if (
            not isinstance(delivery, dict)
            or set(delivery) != expected
            or delivery.get("contract") != (CANDIDATE_TASK_CONTRACT if isinstance(sources, dict) and sources.get("contract_version") in CANDIDATE_CONTRACT_VERSIONS else ISSUE_DELIVERY_TASK_CONTRACT)
            or type(delivery.get("task_record_version")) is not int
            or delivery["task_record_version"] < 1
            or (delivery.get("contract") == CANDIDATE_TASK_CONTRACT and delivery["task_record_version"] != row["version"])
            or type(delivery.get("authority_epoch")) is not int
            or delivery["authority_epoch"] < 1
            or any(
                not isinstance(delivery.get(key), str) or not delivery[key]
                for key in ("approval_id", "operation_key", "issue_node_id")
            )
            or any(
                not isinstance(delivery.get(key), str)
                or re.fullmatch(r"[a-f0-9]{64}", delivery[key]) is None
                for key in (
                    "approval_manifest_hash", "issue_body_hash",
                    "acceptance_criteria_hash",
                )
            )
            or not isinstance(delivery.get("source_revision"), str)
            or _SHA.fullmatch(delivery["source_revision"]) is None
        ):
            raise SourceReadRefusal("issue_delivery_task_binding_invalid")
        result["issue_delivery"] = dict(delivery)
    return result


def _receipt_address(reference: Any, repository: str) -> tuple[str, str, str | None] | None:
    if not isinstance(reference, str) or not reference.startswith("/v1/receipts/"):
        return None
    parsed = urlsplit(reference)
    parts = parsed.path.split("/")
    query = parse_qs(parsed.query, strict_parsing=True)
    if (
        len(parts) != 5
        or parts[3] not in {"records", "attempts", "promotions"}
        or _ID.fullmatch(parts[4]) is None
        or parsed.fragment
        or query.get("repository") != [repository]
        or set(query) - {"repository", "task_id"}
    ):
        raise SourceReadRefusal("receipt_scope_mismatch")
    task_ids = query.get("task_id", [])
    if (
        (parts[3] == "attempts" and len(task_ids) != 1)
        or len(task_ids) > 1
        or (task_ids and _ID.fullmatch(task_ids[0]) is None)
    ):
        raise SourceReadRefusal("receipt_task_invalid")
    return parts[3], parts[4], task_ids[0] if task_ids else None


# The control-plane state and the native payload are one observation.
_RUN_FIELDS = frozenset(field.name for field in fields(VerificationRun))
_RUN_STATES = {
    "ready": ("queued", "backoff"),
    "claimed": ("claimed", "running"),
    "completed": ("completed", "failed", "needs_human", "superseded"),
}


def _verification_count(rows: list[dict[str, Any]], repository: str) -> int | None:
    """Inventory only. Validate the v1 run identity without importing the dispatcher."""
    count = 0
    for row in rows:
        payload = row["payload"]
        contract = payload.get("contract_version")
        task_id = row["task_id"]
        if not (task_id.startswith("vrun-")
                or (isinstance(contract, str) and contract.startswith("builderops_verification_run."))
                or (isinstance(payload.get("run"), dict) and "run_id" in payload["run"])):
            continue
        run = payload.get("run")
        if (contract != "builderops_verification_run.v1" or not isinstance(run, dict)
                or not isinstance(payload.get("exceptions"), list)
                or run.keys() != _RUN_FIELDS
                or not isinstance(run.get("request"), dict)):
            return None
        try:
            request = _canonical_request_projection(run["request"])
            _validate_request(request)
            validate_closing_authority(run["closing_authority"], request)
            validate_supporting_authority(run["supporting_authority"], request)
        except (ValueError, TypeError, KeyError):
            return None
        number = run.get("pr_number")
        stage = run.get("stage")
        repo = run.get("repository")
        if (not isinstance(repo, str) or repo.lower() != repository or not repo.isascii()
                or run.get("authority_state") != "canonical"
                or {"repo", "task_id", "issue_number", "title"}.issubset(payload)
                or type(number) is not int or number > 2**63 - 1 or stage != "verification"
                or request["repository"] != repo or request["pr_number"] != number
                or request["current_head_sha"] != run.get("requested_head_sha")
                or not isinstance(run.get("current_head_sha"), str)
                or not re.fullmatch(r"[a-fA-F0-9]{40}", run["current_head_sha"])
                or (run["verified_head_sha"] is not None
                    and (run["verified_head_sha"] != run["current_head_sha"] or run["status"] != "completed"))
                or (run["status"] == "completed") != (run["verified_head_sha"] is not None)
                or run["repair_budget_policy"] not in ("v1", "v2")
                or task_id != run.get("run_id")
                or task_id != verification_run_id_for_canary(repo, number, stage)
                or request["idempotency_key"] != run.get("idempotency_key")
                or run.get("status") not in _RUN_STATES.get(row["state"], ())):
            return None
        count += 1
    return count


def _api_reads(
    config: SourceConfiguration, sources: _Sources, transports: dict[str, Any]
) -> list[dict[str, Any]] | None:
    repo = config.repository
    work: dict[str, Any] = {
        "repository": repo,
        "authority_epoch": config.authority_epoch,
        "outcome": "unavailable",
        "source_refs": [],
        "projection_scope": "source-explicit-github-issue-tasks",
        "unprojected_task_refs": [],
    }
    receipts: dict[str, Any] = {
        "repository": repo, "authority_epoch": config.authority_epoch,
        "outcome": "unavailable", "source_refs": [],
    }
    transports["dispatcher-store"], transports["verification-runs"] = work, receipts
    tasks = None
    read_at = None
    api_read_complete = False
    inventory_ref = None
    observed_rows: list[dict[str, Any]] = []
    try:
        if (
            not repo
            or not config.authority_epoch
            or not config.api_environment.get("BUILDEROPS_API_URL")
            or not (
                config.api_environment.get("BUILDEROPS_API_TOKEN")
                or config.api_environment.get("BUILDEROPS_API_TOKEN_FILE")
            )
        ):
            raise SourceReadRefusal("source_not_configured")
        with BuilderOpsControlPlaneClient(
            ClientConfig.from_env(config.api_environment), max_retries=0
        ) as client:
            epoch = client.status().get("authority_epoch")
            if type(epoch) is not int or epoch != config.authority_epoch:
                raise StaleLeaseError("source epoch changed")
            rows = client.list_tasks(repository=repo)
            if len(rows) > _MAX_TASKS:
                raise SourceReadRefusal("task_collection_partial")
            current: list[dict[str, Any]] = []
            seen: set[str] = set()
            receipt_reads = 0
            receipt_targets: list[tuple[str, tuple[str, str, str | None]]] = []
            issue_delivery_reads = 0
            for listed in rows:
                _task(listed, repository=repo)
                task_id = listed["task_id"]
                if task_id in seen:
                    raise SourceReadRefusal("duplicate_task")
                seen.add(task_id)
                row = client.get_task(repository=repo, task_id=task_id)
                item = _task(row, repository=repo)
                if (row["task_id"] != task_id or row["version"] != listed["version"]
                        or row["state"] != listed["state"]
                        or json.dumps(row["payload"], sort_keys=True, allow_nan=False)
                        != json.dumps(listed["payload"], sort_keys=True, allow_nan=False)):
                    raise SourceReadRefusal("task_snapshot_changed")
                observed_rows.append(row)
                reference = f"/v1/tasks/{task_id}?repository={repo}#version={row['version']}"
                work["source_refs"].append(reference)
                if item is None:
                    work["unprojected_task_refs"].append(reference)
                else:
                    if "issue_delivery" in item:
                        issue_delivery_reads += 1
                        if issue_delivery_reads > _MAX_ISSUE_DELIVERY_READBACKS:
                            work["unprojected_task_refs"].append(reference + "#issue-delivery-cap")
                        else:
                            try:
                                item["issue_delivery_readback"] = read_issue_delivery_projection(
                                    client=client,
                                    task=row,
                                    github_reader=cockpit_github_plane.read_issue_delivery_github,
                                )
                            except Exception:
                                work["unprojected_task_refs"].append(reference + "#issue-delivery-unavailable")
                    current.append(item)
                for reference in _reference(row, repository=repo).get("source_refs", []):
                    address = _receipt_address(reference, repo)
                    if address is None:
                        continue
                    if receipt_reads >= _MAX_RECEIPTS:
                        receipts["outcome"] = "partial"
                        break
                    receipt_reads += 1
                    receipt_targets.append((reference, address))
            epoch = client.status().get("authority_epoch")
            if type(epoch) is not int or epoch != config.authority_epoch:
                raise StaleLeaseError("source epoch changed")
            read_at = _now()
            work["read_at"] = read_at
            # A fully read but unprojectable collection is an unknown work
            # view, never a complete empty set. Mixed collections retain only
            # the source-explicit Issue facts and name their partial scope.
            tasks = current if current or not rows else None
            work["source_refs"].append(
                f"builderops-api:{repo}@epoch={config.authority_epoch}#sha256="
                + hashlib.sha256(json.dumps(observed_rows, sort_keys=True).encode()).hexdigest()
            )
            work["outcome"] = "partial" if work["unprojected_task_refs"] else "available"

            inventory_ref = work["source_refs"][-1]
            api_read_complete = True
            # Receipt provenance is an independent read phase. The task
            # snapshot above is already epoch-bracketed and cannot be erased by
            # a receipt timeout or its subsequent final probe.
            for reference, address in receipt_targets:
                try:
                    value = client.get_receipt(
                        repository=repo,
                        object_kind=address[0],
                        object_id=address[1],
                        task_id=address[2],
                    )
                    _reference(value, repository=repo)
                    digest = hashlib.sha256(
                        json.dumps(value, sort_keys=True).encode()
                    ).hexdigest()
                    receipts["source_refs"].append(reference + "#sha256=" + digest)
                except Exception:
                    receipts["outcome"] = "partial"
            if receipt_targets:
                try:
                    receipt_epoch = client.status().get("authority_epoch")
                except Exception:
                    receipts["outcome"] = "partial"
                else:
                    if type(receipt_epoch) is not int or receipt_epoch != config.authority_epoch:
                        receipts["outcome"], receipts["source_refs"] = "mismatched", []
            if receipts["outcome"] == "unavailable" and receipts["source_refs"]:
                receipts["outcome"] = "available"
    except (ControlPlaneAuthError, ControlPlaneScopeError):
        work["outcome"] = "refused"
    except StaleLeaseError:
        work["outcome"] = "mismatched"
    except ControlPlaneUnavailableError:
        work["outcome"] = "unavailable"
    except SourceReadRefusal as exc:
        code = str(exc)
        work["outcome"] = (
            "unavailable"
            if code == "source_not_configured"
            else "mismatched"
            if "mismatch" in code
            else "partial"
            if code in {"task_collection_partial", "task_snapshot_changed"}
            else "refused"
        )
        work["code"] = code
    except Exception:
        work["outcome"] = "unavailable"
    if not api_read_complete:
        receipts["outcome"], receipts["source_refs"] = "unavailable", []
    sources.add(
        _SourceRead(
            "dispatcher-store",
            "fresh" if tasks is not None else "unavailable",
            read_at if tasks is not None else None,
            "BuilderOps API task read",
            configured=True,
        )
    )
    # Generic receipts remain separate provenance. A partial receipt phase
    # withdraws the inventory without erasing the admitted Issue snapshot.
    admitted = api_read_complete and receipts["outcome"] in {"available", "unavailable"}
    count = _verification_count(observed_rows, repo) if admitted and repo else None
    receipts["projection_scope"] = "repository-native-verification-inventory"
    receipts["receipt_outcome"] = receipts["outcome"]
    if count is not None:
        receipts.update(
            outcome="available", run_count=count, read_at=read_at,
            inventory_ref=inventory_ref,
        )
    elif admitted:
        receipts["outcome"] = "refused"
    sources.add(
        _SourceRead(
            "verification-runs",
            "unavailable" if count is None else "fresh" if count else "empty",
            read_at if count is not None else None,
            f"{count} native verification run{'s' if count != 1 else ''} in {repo}. Results assessed separately."
            if count is not None else "Repository verification inventory could not be confirmed.",
        )
    )
    return tasks


def _candidate_docs(
    config: SourceConfiguration,
) -> tuple[cockpit_docs_plane.DocsPlaneResult, list[str]]:
    root = config.candidate_root
    manifest = _manifest(root)
    if (
        manifest.get("repository") != config.repository
        or manifest.get("source_sha") != config.candidate_sha
    ):
        raise SourceReadRefusal("candidate_identity_mismatch")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise SourceReadRefusal("candidate_files_missing")
    actual = {
        str(p.relative_to(root))
        for p in root.rglob("*")
        if p.is_file() and p != root / "manifest.json"
    }
    if actual != set(files):
        raise SourceReadRefusal("candidate_files_mismatch")
    for name, digest in files.items():
        path = root / name
        if (
            not isinstance(name, str)
            or name.startswith("/")
            or ".." in Path(name).parts
            or any(p.is_symlink() for p in (path, *path.parents))
            or hashlib.sha256(path.read_bytes()).hexdigest() != digest
        ):
            raise SourceReadRefusal("candidate_content_mismatch")
    for key in ("capabilities", "matrix"):
        if manifest.get(key) not in files:
            raise SourceReadRefusal("candidate_input_missing")
    result = cockpit_docs_plane.read_docs_plane(
        docs_root=root / "docs",
        capabilities_yaml_path=root / manifest["capabilities"],
        matrix_path=root / manifest["matrix"],
    )
    return result, [
        f"https://github.com/{config.repository}/blob/{config.candidate_sha}/{name}#sha256={digest}"
        for name, digest in files.items()
        # The shell is copied under package aliases, not repository paths.
        # It remains in the fully checked inventory above, not document provenance.
        if not name.startswith("assets/")
    ]


def read_managed_cockpit(config: SourceConfiguration) -> dict[str, Any]:
    sources = _Sources()
    transports: dict[str, Any] = {}
    tasks = _api_reads(config, sources, transports)
    github = None
    meta: dict[str, Any] = {
        "repository": config.repository,
        "outcome": "unavailable",
        "source_refs": [],
    }
    try:
        if (
            config.repository
            and config.github_enabled
            and config.github_config_dir is not None
            and config.github_config_dir.is_dir()
        ):
            github = cockpit_github_plane.default_github_reader(config.repository)
            meta["unavailable_check_heads"] = sorted(github.check_read_failures)
            meta.update(
                outcome="partial" if github.check_read_failures else "available",
                source_refs=[
                    f"github-rest:{config.repository}@{github.read_at}#sha256="
                    + hashlib.sha256(repr(github).encode()).hexdigest(),
                    *[
                        f"https://github.com/{config.repository}/tree/{p.head_sha}"
                        for p in github.pulls.values()
                    ],
                ],
            )
    except Exception:
        # Never log gh stderr, token configuration, HTTP bodies or exceptions.
        pass
    transports["github-live"] = meta
    sources.add(
        _SourceRead(
            "github-live",
            "fresh" if github else "unavailable",
            github.read_at if github else None,
            "bounded GitHub REST read",
            configured=config.github_enabled,
        )
    )
    docs = None
    meta = {
        "repository": config.repository,
        "candidate_sha": config.candidate_sha,
        "outcome": "unavailable",
        "source_refs": [],
    }
    result = None
    try:
        if config.repository:
            result, refs = _candidate_docs(config)
            docs = result.snapshot
            meta.update(outcome="available" if docs else "unavailable", source_refs=refs)
    except SourceReadRefusal:
        meta["outcome"] = "mismatched"
    except Exception:
        pass
    transports["docs-frontmatter"] = meta
    watermark = result.last_successful_read if docs and result else None
    content_time = parse_timestamp(watermark) if watermark else None
    if watermark and (content_time is None or content_time > datetime.now(timezone.utc)):
        watermark = None
        docs = None
        meta.update(outcome="mismatched", source_refs=[])
    sources.add(
        _SourceRead(
            "docs-frontmatter",
            result.state if result and watermark else "unavailable",
            watermark,
            f"Image revision {config.candidate_sha[:12]} · latest document timestamp {watermark}. Seven-day limit."
            if watermark else "Candidate documents could not be verified.",
            configured=bool(config.repository),
        )
    )
    deployed_at = config.component_time()
    sources.add(
        _SourceRead(
            "deploy-receipts",
            "fresh" if deployed_at else "unavailable",
            _now() if deployed_at else None,
            f"BOB-1 DevUI {config.candidate_sha[:12]} · deployed {deployed_at}. Component only."
            if deployed_at else "Matching BOB-1 DevUI component evidence unavailable.",
        )
    )
    payload = compose_registry(
        tasks=tasks,
        verification={},
        verification_inventory_only=True,
        deployments=[],
        sources=sources,
        github_snapshot=github,
        docs_snapshot=docs,
        github_repo=config.repository,
    )
    for source in payload["sources"]:
        if source["name"] == "docs-frontmatter" and source["state"] == "stale":
            source["detail"] += " Capability lanes withdrawn."
        if source["name"] in transports:
            source["transport"] = transports[source["name"]]
            if source["state"] == "stale":
                source["transport"]["outcome"] = "stale"
    return payload


def read_managed_issue(config: SourceConfiguration, repository: str, number: str) -> dict[str, Any]:
    """Exact existing Issue REST boundary, shared by Focus and command revalidation."""
    if not (
        config.repository
        and canonical_repository(repository) == config.repository
        and re.fullmatch(r"[1-9][0-9]*", number)
        and config.github_enabled
        and config.github_config_dir
        and config.github_config_dir.is_dir()
    ):
        raise FocusInputError("selected Issue source is unavailable")

    issue = cockpit_github_plane._run_gh(["api", f"repos/{repository}/issues/{number}"])
    locator = issue.get("html_url") if isinstance(issue, dict) else None
    addressed_issue = (
        re.fullmatch(
            r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/([1-9][0-9]*)",
            locator,
        )
        if isinstance(locator, str)
        else None
    )
    if (
        not isinstance(issue, dict)
        or issue.get("pull_request")
        or type(issue.get("number")) is not int
        or issue.get("number") != int(number)
        or parse_timestamp(issue.get("updated_at")) is None
        or addressed_issue is None
        or canonical_repository(addressed_issue[1]) != canonical_repository(repository)
        or addressed_issue[2] != number
    ):
        raise FocusInputError("selected Issue response identity is invalid")
    return issue


def read_managed_focus(config: SourceConfiguration, subject: str) -> dict[str, Any]:
    """Read only the addressed Issue via the same admitted gh REST owner."""
    from app.builderops.devui_owner_facts import read_owner_fact_transport
    from app.builderops.devui_issue_work import read_issue_focus_results

    return read_focus_inputs(subject, repository=config.repository, issue_reader=lambda repository, number: read_managed_issue(config, repository, number),
        issue_result_reader=read_issue_focus_results,
        owner_fact_reader=lambda: read_owner_fact_transport(repository=config.repository, environment=config.api_environment, authority_epoch=config.authority_epoch))


def revalidate_inquiry_sources(config: SourceConfiguration, *, repository: str, context_pack: dict[str, Any]) -> dict[str, Any]:
    """Re-read only exact Issue/packaged owner-document sources; never discover."""
    if repository != config.repository:
        raise SourceReadRefusal("command repository is not configured")
    subject = context_pack["subject_ref"]
    issue: dict[str, Any] | None = None
    number: int | None = None
    if subject["kind"] == "issue":
        match = re.fullmatch(r"github:([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)#([1-9][0-9]*)", subject["stable_id"])
        if match is None or match[1].lower() != repository:
            raise SourceReadRefusal("exact Issue subject required")
        number = int(match[2])
        issue = read_managed_issue(config, repository, match[2])
        if not isinstance(issue.get("title"), str) or subject.get("title") != issue["title"]:
            raise SourceReadRefusal("Issue subject material changed")
    # A pre-ticket subject is a pack identity, never a capability reader.
    for state in context_pack["source_states"]:
        ref = state["source_ref"]
        if state["freshness"] != "fresh":
            raise SourceReadRefusal("source is not fresh")
        if ref["source_type"] == "github_issue":
            if issue is None or ref["source_id"].lower() != f"{repository}#{number}" or ref["locator"].lower() != issue["html_url"].lower():
                raise SourceReadRefusal("only the addressed Issue may be read")
            if ref.get("version") != issue["updated_at"]:
                raise SourceReadRefusal("exact current Issue version required")
            body = issue.get("body")
            if not isinstance(body, str) or (ref.get("content_hash") is not None and ref["content_hash"] != hashlib.sha256(body.encode()).hexdigest()):
                raise SourceReadRefusal("Issue source changed")
        elif ref["source_type"] == "owner_document":
            name = ref["source_id"]
            manifest = _manifest(config.candidate_root)
            if manifest.get("repository") != repository or manifest.get("source_sha") != config.candidate_sha or not isinstance(name, str) or not name.startswith("docs/") or ".." in Path(name).parts or not name.endswith(".md") or ref["locator"] != name:
                raise SourceReadRefusal("bounded owner document required")
            path = config.candidate_root / name
            if any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file():
                raise SourceReadRefusal("owner document unavailable")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if manifest.get("files", {}).get(name) != digest or ref.get("content_hash") != digest or (ref.get("version") is not None and ref["version"] != config.candidate_sha):
                raise SourceReadRefusal("owner document changed")
        else:
            raise SourceReadRefusal("command source kind is unsupported")
    if issue is None:
        return {"issue_number": None, "issue_body_hash": None, "acceptance_criteria_hash": None}
    body = issue.get("body")
    if not isinstance(body, str):
        raise SourceReadRefusal("Issue body unavailable")
    ac = re.search(r"^## Acceptance Criteria\s*\n(.*?)(?=^## |\Z)", body, re.MULTILINE | re.DOTALL)
    if ac is None:
        raise SourceReadRefusal("Issue acceptance criteria unavailable")
    return {"issue_number": number, "issue_body_hash": hashlib.sha256(body.encode()).hexdigest(), "acceptance_criteria_hash": hashlib.sha256(ac[1].encode()).hexdigest()}


def package_candidate(
    root: Path, *, repository: str, source_sha: str, capabilities: str, matrix: str
) -> None:
    """Image build only: record the finite copied candidate inputs."""
    repo = canonical_repository(repository)
    if not _SHA.fullmatch(source_sha) or set(source_sha) == {"0"}:
        raise SourceConfigurationError("immutable candidate SHA required")
    from app.builderops.devui_control import bind_managed_control_assets

    bind_managed_control_assets(root / "assets")
    files = {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p != root / "manifest.json"
    }
    if capabilities not in files or matrix not in files or not files:
        raise SourceConfigurationError("candidate inputs missing")
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "repository": repo,
                "source_sha": source_sha,
                "capabilities": capabilities,
                "matrix": matrix,
                "files": files,
            },
            sort_keys=True,
        )
    )

    validate_packaged_assets(root, source_sha=source_sha, repository=repo)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Package image-baked DevUI candidate documents")
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--capabilities", required=True)
    parser.add_argument("--matrix", required=True)
    args = parser.parse_args()
    package_candidate(
        args.root,
        repository=args.repository,
        source_sha=args.source_sha,
        capabilities=args.capabilities,
        matrix=args.matrix,
    )
