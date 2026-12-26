"""Coordinate fixed native observers without moving their credentials or files."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import stat
from time import time
from typing import Any, Iterator
from uuid import UUID, uuid4

from app.ops.operations_acceptance import (
    OperationsAcceptanceRefusal, digest, read_private, require_identity, write_private,
)
from tests.operations import module_boundary_acceptance as acceptance
from tests.operations.module_boundary_transport import native_transport, qualification_binding

CHECKPOINT = "module-boundary-split-progress.v1"


@contextmanager
def private_run_lock(path: Path) -> Iterator[None]:
    """Serialize runs in the existing private evidence directory."""
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise OperationsAcceptanceRefusal("private_output_required")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OperationsAcceptanceRefusal("private_run_already_active") from None
        yield
    finally:
        os.close(descriptor)


def qualified_response(response: dict[str, Any], channel: str, operation: str,
                       run: str, revision: str, stage: str, binding: str) -> dict[str, Any]:
    """Check all bindings again at the coordinator before using a response."""
    try:
        identity, pg, restart = response["identity"], response["pg"], response["restart"]
        require_identity(identity, channel=channel)
        if (response["channel"] != channel or response["operation"] != operation or response["run"] != run
            or response["revision"] != revision or response["stage"] != stage or response["binding"] != binding
            or response["status"] != "qualified" or identity["source_sha"] != revision
            or identity["operation_id"] != operation or identity["execution_kind"] != "deployed"
            or pg["source_sha"] != revision or pg["image_digest"] != identity["image_digest"]
            or pg["resource_tree"] != identity["resource_tree"] or pg["app_image_id"] != identity["api_image_id"]
            or re.fullmatch(r"[0-9a-f]{64}", response["observation_sha256"]) is None
            or (stage == "qualify" and response["proof"] is not None)
            or (stage in ("observe", "isolate") and not isinstance(response["proof"], dict))):
            raise ValueError()
        if restart is not None and (not isinstance(restart, dict)
            or restart.get("operation_id") != identity["restart_operation_id"]
            or re.fullmatch(r"[0-9a-f]{64}", restart.get("native_receipt_sha256", "")) is None
            or any(re.fullmatch(r"[0-9a-f]{64}", restart.get(key, "")) is None
                   for key in ("api_container_id", "ui_container_id"))):
            raise ValueError()
        if stage == "observe" and qualification_binding(
            identity, pg, restart, response["observation_sha256"]
        ) != binding:
            raise ValueError()
        if stage == "isolate" and (channel != "test" or qualification_binding(
            identity, pg, restart, response["observation_sha256"]
        ) != binding[:64]):
            raise ValueError()
        return response
    except (KeyError, TypeError, ValueError):
        raise OperationsAcceptanceRefusal("native_response_unqualified") from None


def run_split(test_operation: str, dev_operation: str, root: Path, output: Path, *,
              resume: bool = False) -> dict[str, Any]:
    """Restart at a completed boundary with fresh evidence; never retry an uncertain step."""
    acceptance.require_private_destination(output)
    progress = output.with_name(output.name + ".progress")
    revision = acceptance.git_read(root, "rev-parse", "HEAD")
    tree = acceptance.require_local_candidate(root, revision)
    operations = {"test": test_operation, "dev": dev_operation}
    try:
        if any(str(UUID(operation)) != operation for operation in operations.values()):
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise OperationsAcceptanceRefusal("native_route_arguments_invalid") from None
    with private_run_lock(output):
        acceptance.require_private_destination(output)
        predecessor = None
        if resume:
            previous = read_private(progress)
            if (previous.get("schema") != CHECKPOINT or previous.get("destination_sha256") != digest(str(output))
                or previous.get("revision") != revision or previous.get("tree") != tree
                or previous.get("operations") != operations or previous.get("in_flight") is not None
                or previous.get("phase") not in ("qualified", "isolated", "test_observed", "dev_observed", "complete")):
                raise OperationsAcceptanceRefusal("partial_run_requires_native_reconciliation")
            try:
                if str(UUID(previous["run"])) != previous["run"]:
                    raise ValueError()
            except (KeyError, ValueError, TypeError, AttributeError):
                raise OperationsAcceptanceRefusal("partial_run_requires_native_reconciliation") from None
            predecessor = {"run": previous["run"], "progress_sha256": digest(previous)}
        # A checkpoint is a recovery fence, never a source of proof. Start a
        # new correlated run so no file can supply isolated or native evidence.
        run = str(uuid4())
        state = {"schema": CHECKPOINT, "destination_sha256": digest(str(output)), "revision": revision,
                 "tree": tree, "operations": operations, "run": run, "in_flight": None,
                 "phase": "qualified", "qualifications": {}, "isolated": None, "live": {},
                 "predecessor": predecessor}
        started = time()
        qualifications = {}
        for channel, operation in operations.items():
            response = native_transport(channel, operation, run, revision, "qualify")
            qualifications[channel] = qualified_response(response, channel, operation, run, revision, "qualify", "none")
        acceptance.require_channel_pair(qualifications["test"]["identity"], qualifications["dev"]["identity"])
        bindings = {channel: qualification_binding(row["identity"], row["pg"], row["restart"],
                    row["observation_sha256"]) for channel, row in qualifications.items()}
        state["qualifications"] = qualifications
        write_private(progress, state, create=not resume)

        def transition(in_flight: str | None, phase: str | None = None) -> None:
            state["in_flight"] = in_flight
            if phase is not None:
                state["phase"] = phase
            write_private(progress, state)

        # Both originals qualify before the TEST-local isolated effects. The
        # coordinator has authenticated both replies before issuing this fixed
        # operation. No remote result file or command is supplied.
        transition("isolated")
        isolate_binding = bindings["test"] + bindings["dev"]
        response = native_transport("test", operations["test"], run, revision, "isolate", isolate_binding)
        response = qualified_response(response, "test", operations["test"], run, revision, "isolate", isolate_binding)
        isolated = response["proof"]
        acceptance.require_isolated_evidence(isolated, qualifications["test"]["identity"])
        state["isolated"] = isolated
        transition(None, "isolated")
        for channel, operation in operations.items():
            transition("observe:" + channel)
            response = native_transport(channel, operation, run, revision, "observe", bindings[channel])
            response = qualified_response(response, channel, operation, run, revision, "observe", bindings[channel])
            state["live"][channel] = response["proof"]
            transition(None, channel + "_observed")
        # A channel can change while the other one is being observed. Recheck
        # both authenticated bindings before accepting the combined result.
        for channel, operation in operations.items():
            response = native_transport(channel, operation, run, revision, "qualify")
            latest = qualified_response(response, channel, operation, run, revision, "qualify", "none")
            if qualification_binding(latest["identity"], latest["pg"], latest["restart"],
                                     latest["observation_sha256"]) != bindings[channel]:
                raise OperationsAcceptanceRefusal("native_qualification_changed")
        acceptance.require_local_candidate(root, revision, tree)
        identities = {c: row["identity"] for c, row in qualifications.items()}
        result = {"schema": "module-boundary-acceptance.v1", "status": "PASS", "run": run,
            "predecessor": predecessor,
            "acceptance_basis": "qualified_live_observations_and_same_candidate_isolated_contracts",
            "identities": identities, "existing_native_pg": {c: row["pg"] for c, row in qualifications.items()},
            "isolated": state["isolated"],
            "live": {c: {"status": "observed", "proof": state["live"][c]} for c in operations},
            "native_restart_bindings": {c: row["restart"] for c, row in qualifications.items()},
            "scenario_evidence": {
                "scoped_visibility_and_freshness": ["live:test", "isolated:two_scopes"],
                "rebind_or_drain_failure": ["isolated:rebind_or_drain_failure"],
                "retained_metadata_and_receipts": ["live:test", "isolated:retained_metadata_and_receipts"],
                "host_refusal_before_archive": ["isolated:host_refusal_before_archive"],
                "disabled_builder_tooling": ["isolated:disabled_builder_tooling"], "dev_smoke": ["live:dev"]},
            "deployed_unproven": ["second_binding", "rebind_or_drain_failure",
                                  "host_refusal_before_archive", "disabled_builder_tooling"],
            "started_at": started, "finished_at": time(), "source_replays": 0}
        transition(None, "complete")
        write_private(output, result, create=True)
        return result
