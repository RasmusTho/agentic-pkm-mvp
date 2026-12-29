"""BWS-only caller reservation for one public-source installation.

Supported RPC callers hold a shared reservation for the full request. The fixed
installation operation holds the exclusive reservation until its exact terminal
receipt is durable. A non-empty owner marker after interruption is a refusal;
it is never adopted, cleared, or replayed.

All BWS channels share the fence. PROD ownership also requires an independently
approved operation on a qualified host and a verified promotion.
It does not qualify a channel, prove the process census, or authorize effects.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from typing import Callable, Iterator, NoReturn, cast
from uuid import UUID, uuid4

_RECEIPT_DIRECTORY = Path("/var/lib/yggdrasil/bws-deploy-convergence")
# Keep the owner marker beside its durable receipt namespace. A reboot releases
# flock ownership but must not erase an unfinished transaction's refusal state.
_RUNTIME_DIRECTORY = _RECEIPT_DIRECTORY
_HOST_CONFIGURATION = Path("/etc/yggdrasil/bws-deploy")
_OWNER_SCHEMA = "bws-source-installation-owner.v2"
_START_AUTHORIZATION_SCHEMA = "bws-source-installation-start.v1"
_RECEIPT_SCHEMA = "agentic-pkm.bws-source-installation-receipt.v1"
_OWNER_UID = 0
_OWNER_GID = 0
_FIXED_LAUNCHER = Path("/usr/local/libexec/yggdrasil-bws-deploy")
_FIXED_RUNTIME = Path("/opt/yggdrasil/bws-deploy-runtime/bin/python3")
_GLOBAL_LOCK = "source-installation-global.lock"
_CANDIDATE_CLEAN_PATHS = ("app", "scripts", "docker-compose.yaml", "docker-compose.dev.yml",
                          "docker-compose.test.yml", "docker-compose.prod.yml", "config/secrets/host_secret_contract.json")
_VERIFIED_CANDIDATE_ENTRYPOINT = "_yggdrasil_bws_verified_candidate_entrypoint"
_PROC = Path("/proc")
_START_CONSUMPTION_TIMEOUT_SECONDS = 30.0
_START_CONSUMPTION_POLL_SECONDS = 0.1
_RECEIPT_STATUSES = frozenset({
    "installed",
    "compensated_restored",
    "compensated_stopped",
    "refused_before_backup",
    "refused_before_stop",
    "unknown",
})
# Closed static contexts; no native values participate in these combinations.
# Kept local at both existing receipt boundaries to preserve source-loader import
# order. The parity test binds both copies to the real producer guard matrix.
_ROOT_CONTROL_PROJECTION_GUARDS = (
    "mapping_type", "fields", "path_type", "path_absolute", "path_canonical",
    "path_backslash", "path_nul", "device_type", "inode_type", "uid_type",
    "gid_type", "mode_type", "device_range", "inode_range", "uid", "gid", "mode",
)
_ROOT_CONTROL_DIRECTORY_GUARDS = (
    "open_unknown", "fstat_unknown", "directory_type", "owner_pair",
    "directory_mode", "inheritable_unknown", "inheritable",
)
_ROOT_CONTROL_CONTEXTS = (
    (("unknown", "captured_empty", "anchored_discovery"), ("unknown",),
     ("application", "control"), _ROOT_CONTROL_PROJECTION_GUARDS),
    (("captured_empty",), ("unknown", "old", "proposed"),
     ("expected_empty",), _ROOT_CONTROL_PROJECTION_GUARDS),
    (("captured_empty", "anchored_discovery"), ("unknown",),
     ("roots",), ("separation", "fixed_subtree")),
    (("captured_empty",), ("unknown",), ("roots",), ("empty_fixed_root",)),
    (("unknown",), ("unknown", "old", "proposed"), ("discovery",),
     ("decode_unknown", "environment_unknown", "environment_files_unknown")),
    (("captured_empty",), ("unknown", "old", "proposed"), ("discovery",),
     ("empty_decode_unknown", "empty_environment_unknown", "empty_environment_files_unknown")),
    (("anchored_discovery",), ("unknown", "old", "proposed"),
     ("discovery",), ("candidates_unknown",)),
    (("captured_empty", "anchored_discovery"), ("unknown", "old", "proposed"),
     ("discovery",), ("control_parts_unknown",)),
    (("captured_empty",), ("unknown", "old", "proposed"),
     ("hints",), ("launcher_hint", "environment_hint", "environment_files_hint")),
    (("anchored_discovery",), ("unknown", "old", "proposed"),
     ("hints",), ("candidate_count",)),
    (("captured_empty", "anchored_discovery"), ("unknown", "old", "proposed"),
     ("fixed_origin", "fixed_ancestor", "fixed_root", "candidate", "anchor_app", "anchor_ops"),
     _ROOT_CONTROL_DIRECTORY_GUARDS),
    (("captured_empty",), ("unknown", "old", "proposed"),
     ("reopen_origin", "reopen_ancestor", "reopen_root"), _ROOT_CONTROL_DIRECTORY_GUARDS),
    (("captured_empty", "anchored_discovery"), ("unknown", "old", "proposed"),
     ("anchor_app", "anchor_ops"), ("stat_unknown", "loader_symlink")),
    (("captured_empty", "anchored_discovery"), ("unknown", "old", "proposed"),
     ("anchor_file",), ("stat_unknown", "file_type", "uid", "gid", "file_mode", "link_count")),
    (("captured_empty", "anchored_discovery"), ("unknown", "old", "proposed"),
     ("candidate_projection",), ("fstat_unknown", "directory_type", "construction_unknown")),
    (("captured_empty",), ("unknown", "old", "proposed"),
     ("fixed_projection", "reopen_projection"), ("fstat_unknown", "directory_type", "construction_unknown")),
    (("captured_empty", "anchored_discovery"), ("unknown", "old", "proposed"),
     ("candidate",), ("components_unknown", "component_count", "components_canonical", "stat_unknown", "symlink")),
    (("captured_empty", "anchored_discovery"), ("unknown", "old", "proposed"),
     ("anchor_root",), ("fstat_unknown", "directory_mode")),
    (("captured_empty",), ("unknown", "old", "proposed"),
     ("empty_root",), ("identity", "anchored_root_present", "reopen_identity")),
    (("captured_empty",), ("unknown", "old", "proposed"),
     ("app_slot", "scripts_slot"), ("stat_unknown", "present")),
    (("anchored_discovery",), ("unknown", "old", "proposed"),
     ("anchored_roots",), ("no_anchor", "multiple_anchors")),
    (("captured_empty", "anchored_discovery"), ("old", "proposed"),
     ("comparison",), ("identity",)),
    (("unknown",), ("unknown",), ("revalidation",), ("phase",)),
    (("anchored_discovery",), ("unknown",), ("revalidation",), ("empty_required",)),
    (("captured_empty",), ("unknown",), ("revalidation",), ("contract_missing", "configuration")),
    (("captured_empty", "anchored_discovery"), ("unknown", "old", "proposed"),
     ("discovery_close",), ("close_unknown",)),
)
_ROOT_CONTROL_REFINEMENTS = frozenset(
    (mode, side, role, guard)
    for modes, sides, roles, guards in _ROOT_CONTROL_CONTEXTS
    for mode in modes for side in sides for role in roles for guard in guards
)
_ROOT_CONTROL_REFINEMENT_GATES = frozenset(
    "old_kernel_" + stage + "_root_control__" + "__".join(context)
    for stage in ("initial", "empty_control") for context in _ROOT_CONTROL_REFINEMENTS
)
# The later retained-PATH vocabulary is initial-only. Do not cross-product it
# into the legacy initial/empty-control discovery vocabulary above.
_PATH_SLOT_GUARDS = (
    "path_population", "non_path_hint", "hint_bound", "path_absolute", "path_backslash",
    "path_nul", "path_canonical", "component_bound", "misleading_hint", "slot_absent",
    "duplicate_components",
)
_PATH_DIRECTORY_GUARDS = (
    "directory_fstat_unknown", "directory_type", "directory_mode", "directory_owner",
    "directory_inheritable_unknown", "directory_inheritable",
)
_PATH_FILE_GUARDS = (
    "file_fstat_unknown", "file_type", "file_link", "file_owner", "file_mode",
    "file_size_positive", "file_size_bound", "file_inheritable_unknown", "file_inheritable",
    "file_access_unknown", "file_access",
)
_PATH_MOUNT_GUARDS = (
    "mount_platform", "mount_libc_unknown", "mount_buffer_unknown", "mount_statx_unknown",
    "mount_statx", "mount_unpack_unknown", "mount_mask", "mount_identity",
)
_PATH_DIRECTORY_ROLES = (
    "ancestor", "control_root", "application_root", "launcher_root", "backup_root",
    "effect_parent", "selected_parent", "slot_descent", "slot_census",
)
_INITIAL_PATH_CONTEXTS = (
    (("path_environment",), ("unknown",), ("loaded_slots",), _PATH_SLOT_GUARDS),
    (("path_selected",), ("unknown",), ("parsed_slots",), _PATH_SLOT_GUARDS),
    (("path_environment",), ("unknown",), ("path_hints",), ("environment_files",)),
    (("path_environment",), ("old", "proposed"), ("path_hints",), ("launcher_hint",)),
    (("path_environment",), ("unknown",), ("binding",), ("branch_changed",)),
    (("path_absent", "path_selected"), ("unknown",), ("config_footprint",),
     ("population", "application", "launcher_parent", "construction_unknown")),
    (("path_absent", "path_selected"), ("unknown",), ("binding",),
     ("construction_unknown", "slots_changed", "selection_changed")),
    (("path_selected",), ("unknown",), ("binding",), ("loaded_assignment",)),
    (("path_absent", "path_selected"), ("unknown",), _PATH_DIRECTORY_ROLES,
     _PATH_DIRECTORY_GUARDS + _PATH_MOUNT_GUARDS
     + ("directory_absolute", "directory_component_bound", "directory_canonical",
        "descriptor_bound", "open_unknown", "mount_crossing")),
    (("path_absent", "path_selected"), ("unknown",),
     ("retained_directory", "current_directory", "fresh_directory"),
     _PATH_DIRECTORY_GUARDS + _PATH_MOUNT_GUARDS),
    (("path_selected",), ("unknown",),
     ("selected_input", "content_input", "retained_input", "current_input", "fresh_input"),
     _PATH_FILE_GUARDS + _PATH_MOUNT_GUARDS),
    (("path_absent", "path_selected"), ("unknown",), ("retained",), ("retained_version",)),
    (("path_absent", "path_selected"), ("unknown",), ("footprint",),
     ("tuple_type", "population", "member_mapping")),
    (("path_absent", "path_selected"), ("unknown",), ("roots",),
     ("equal", "below", "above", "recorded_identity")),
    (("path_absent", "path_selected"), ("unknown",),
     ("roots_application_control", "roots_launcher_control", "roots_launcher_application",
      "roots_backup_control", "roots_backup_application", "roots_backup_launcher"), ("below",)),
    (("path_absent", "path_selected"), ("unknown",), ("effect_parents",),
     ("tuple_type", "empty", "bound", "member_type", "duplicate", "outside_effect")),
    (("path_selected",), ("unknown",), ("selected_parent",),
     ("equal", "below", "above", "identity_alias")),
    (("path_selected",), ("unknown",), ("selected_file",),
     ("descriptor_bound", "open_unknown", "mount_crossing", "identity_alias", "aggregate_size")),
    (("path_selected",), ("unknown",), ("selected_content",),
     ("pread_unknown", "returned_length", "post_read_version", "grammar", "assignment_disagreement")),
    (("path_absent", "path_selected"), ("unknown",), ("loader_app", "loader_scripts"),
     ("stat_unknown", "present")),
    (("path_absent", "path_selected"), ("unknown",), ("slot_descent",),
     ("stat_unknown", "not_directory")),
    (("path_absent", "path_selected"), ("unknown",), ("slot_census",),
     ("before_fstat_unknown", "scandir_open_unknown", "scandir_iteration_unknown",
      "scandir_exit_unknown", "entry_stat_unknown", "entry_bound", "entry_owner",
      "entry_mode", "entry_type", "entry_executable", "entry_link", "after_fstat_unknown",
      "directory_time_drift")),
    (("path_absent", "path_selected"), ("unknown",), ("absent_edge",), ("stat_unknown", "appeared")),
    (("path_absent", "path_selected"), ("unknown",), ("current_edge",),
     ("stat_unknown", "held_version", "edge_identity")),
    (("path_absent", "path_selected"), ("unknown",), ("fresh_edge",), ("open_unknown", "version")),
    (("path_absent", "path_selected"), ("unknown",), ("snapshot",), ("disagreement",)),
    (("path_absent", "path_selected"), ("unknown",), ("walk",), ("unexpected_unknown",)),
)
_INITIAL_PATH_REFINEMENTS = frozenset(
    (mode, side, role, guard)
    for modes, sides, roles, guards in _INITIAL_PATH_CONTEXTS
    for mode in modes for side in sides for role in roles for guard in guards
)
_ROOT_CONTROL_REFINEMENT_GATES |= frozenset(
    "old_kernel_initial_root_control__" + "__".join(context)
    for context in _INITIAL_PATH_REFINEMENTS
)
# Source symbols only. Value cases are existing unit-property predicates;
# launcher/process/cleanup/root semantic refusals retain their own families.
_UNIT_PROPERTY_VALUE_SITES = frozenset(
    ('Unit_Id Unit_LoadState Unit_OnFailure Unit_OnSuccess Unit_TriggeredBy '
     'Service_Type Service_User Service_Group Service_KillMode Service_Restart '
     'Service_RootDirectory Service_RootImage Service_WorkingDirectory Service_BindPaths '
     'Service_BindReadOnlyPaths Service_TemporaryFileSystem Service_ReadOnlyPaths '
     'Service_ReadWritePaths Service_InaccessiblePaths Service_PassEnvironment '
     'Service_ExtensionDirectories Service_MountImages Service_ExtensionImages Service_PAMName '
     'Service_UnsetEnvironment Service_ExecSearchPath Service_PrivateMounts Service_PrivateTmp '
     'Service_PrivateDevices Service_PrivateUsers Service_DynamicUser Service_ProtectHome '
     'Service_ProtectSystem Unit_DropInPaths Unit_JoinsNamespaceOf').split()
)
_UNIT_PROPERTY_READ_SITES = _UNIT_PROPERTY_VALUE_SITES | frozenset(
    ('Manager_GetUnit Manager_GetUnitProcesses Service_ExecCondition Service_ExecStartPre '
     'Service_ExecStartPost Service_ExecStop Service_ExecReload Service_ExecStart '
     'Service_ExecStopPost Service_ExecStopPost_final Service_Environment Service_EnvironmentFiles '
     'Unit_ActiveState Unit_SubState Unit_Job Service_ControlPID Service_MainPID').split()
)
_DROPIN_SELECTOR_CATEGORIES = frozenset({
    'cardinality', 'allowed_parent', 'basename_length', 'basename_grammar',
})
_UNIT_PROPERTY_REFINEMENTS = frozenset(
    (site, kind) for site in _UNIT_PROPERTY_READ_SITES
    for kind in ('backend', 'decode', 'signature', 'shape')
) | frozenset((site, 'value') for site in _UNIT_PROPERTY_VALUE_SITES) | frozenset({
    ('Unit_DropInPaths', 'selection'), ('Unit_DropInPaths', 'unsupported'),
}) | frozenset(('Unit_DropInPaths', kind) for kind in _DROPIN_SELECTOR_CATEGORIES)
_UNIT_PROPERTY_REFINEMENT_GATES = frozenset(
    'old_kernel_initial_unit_properties__' + '__'.join(context)
    for context in _UNIT_PROPERTY_REFINEMENTS
)
_PREBACKUP_REFUSAL_GATES = frozenset({
    "channel_lock_entry",
    "channel_owner_check",
    "caller_census",
    "current_writer_snapshot",
    "source_pull_unresolved",
    "source_pull_complete_before_backup",
    "source_pull_not_started",
    "source_transaction_unrecorded",
    "authority_cutover",
    "candidate_verification",
    "old_disk_state",
    "owner_launcher_profile",
    "backup_roots",
    "source_manifest",
    "descriptor_capacity",
    "descriptor_capacity_unknown",
    "descriptor_capacity_insufficient",
    "descriptor_capacity_ineligible",
    "descriptor_capacity_admission_refused",
    "candidate_profile",
    "old_kernel_qualification",
    "old_kernel_initial_setup",
    "old_kernel_initial_retained_runtime",
    "old_kernel_initial_unit_properties",
    "old_kernel_initial_root_control",
    "old_kernel_initial_launcher",
    "old_kernel_initial_service_process",
    "old_kernel_initial_cleanup_contract",
    "old_kernel_empty_control_retained_runtime",
    "old_kernel_empty_control_unit_properties",
    "old_kernel_empty_control_root_control",
    "old_kernel_empty_control_launcher",
    "old_kernel_empty_control_cleanup_contract",
    "planned_writer_snapshot",
    "qualified_writer_snapshot",
    "generation_qualification",
}) | _ROOT_CONTROL_REFINEMENT_GATES | _UNIT_PROPERTY_REFINEMENT_GATES
# Keep finite cause detail when the early executed-source binding is unavailable.
_PREBACKUP_REFUSAL_GATES |= frozenset(
    gate + '__provenance_unavailable' for gate in _PREBACKUP_REFUSAL_GATES
    if gate.startswith('old_kernel_initial_')
)
_ADMISSION_TERMINAL_STATUSES = frozenset({
    "installed", "compensated_restored", "refused_before_backup", "refused_before_stop",
})
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


class InstallationAdmissionRefused(Exception):
    """The BWS reservation or its terminal evidence is unknown."""


_SOURCE_INSTALLATION_RECONCILE_ACTION = "source-installation-reconcile"
_RECOVERY_REFUSAL_REASONS = frozenset({
    "request_binding", "runtime_state_missing", "global_lock_active", "channel_lock_active",
    "owner_missing", "owner_mismatch", "owner_invalid", "receipt_missing", "receipt_invalid",
    "lock_recheck_failed", "retirement_unproven",
})


def _refuse() -> NoReturn:
    raise InstallationAdmissionRefused("bws_installation_admission_refused") from None


def _sha256(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _validate_image_store(store: object) -> None:
    if (type(store) is not dict
            or set(store) != {"daemon_id", "data_root", "device", "inode", "driver", "driver_type",
                              "daemon_pid", "daemon_start_ticks", "daemon_boot_id"}
            or type(store["daemon_id"]) is not str
            or re.fullmatch(r"[A-Za-z0-9:._-]{1,256}", store["daemon_id"]) is None
            or type(store["data_root"]) is not str
            or not Path(store["data_root"]).is_absolute()
            or str(Path(store["data_root"])) != store["data_root"]
            or any(part in {".", ".."} for part in Path(store["data_root"]).parts)
            or any(not isinstance(value, int) or isinstance(value, bool) or value < 0
                   for value in (store["device"], store["inode"]))
            or type(store["daemon_pid"]) is not int or store["daemon_pid"] <= 1
            or type(store["daemon_start_ticks"]) is not str or not store["daemon_start_ticks"].isdecimal()
            or type(store["daemon_boot_id"]) is not str
            or type(store["driver"]) is not str or type(store["driver_type"]) is not str
            or (store["driver"], store["driver_type"]) not in {
                ("overlay2", "legacy"), ("overlayfs", "io.containerd.snapshotter.v1"),
            }
            or store["inode"] == 0):
        _refuse()
    try:
        if str(UUID(store["daemon_boot_id"])) != store["daemon_boot_id"]:
            _refuse()
    except Exception:
        _refuse()


# Finite InstallationRefused reasons that `prepare` may raise before any service
# stop. A refused_before_stop receipt carries one of them (or `unclassified`) as
# `prepare_refusal`; no path, value or exception text enters the receipt.
_PREPARE_REFUSAL_REASONS = frozenset({
    "ancestor_drift", "backup_refused", "before_mismatch", "bundle_exists", "bundle_name_refused",
    "descriptor_capacity_admission_refused", "descriptor_capacity_ineligible",
    "descriptor_capacity_insufficient", "descriptor_capacity_unknown", "directory_refused",
    "file_alias_refused", "file_drift", "file_missing", "file_refused", "filesystem_refused",
    "installation_descriptor_refused", "manifest_refused", "path_refused", "root_alias_refused",
    "root_refused", "short_write", "temporary_drift", "unclassified",
})


# The checks after a new supervisor is running. An `unknown` receipt names the one
# that failed as `final_check`. Census drift also lists the differing field names.
_FINAL_CHECKS = frozenset({
    "final_profile_unreadable", "final_profile_mismatch", "final_census_unreadable",
    "final_census_drift", "new_kernel_changed",
})
_FINAL_CENSUS_FIELDS = frozenset({
    "terminal_revision", "terminal_image_digest", "terminal_operation_id", "terminal_stage",
    "installed_fingerprint", "execution_context_sha256", "compose_files", "running_writers",
    "existing_writers", "census_fingerprint", "retained_state_fingerprint", "container_root",
    "vault_overlay", "planned_installation",
})

_FINAL_RECEIPT_FIELDS = frozenset({"final_check", "final_census_drift"})


def _final_check_is_valid(status: object, receipt: dict[str, object]) -> bool:
    """Allow the optional final-check fields only in their bounded form."""
    if "final_check" not in receipt:
        return "final_census_drift" not in receipt
    check, drift = receipt["final_check"], receipt.get("final_census_drift")
    if status != "unknown" or type(check) is not str or check not in _FINAL_CHECKS:
        return False
    if check != "final_census_drift":
        return "final_census_drift" not in receipt
    return (type(drift) is list and bool(drift) and all(type(name) is str for name in drift)
            and set(drift) <= _FINAL_CENSUS_FIELDS and drift == sorted(set(drift)))


def _receipt_generations(
    status: object, old: object, new: object, backup: object, *,
    prebackup_gate_present: bool = False, prebackup_gate: object = None,
    prepare_refusal_present: bool = False, prepare_refusal: object = None,
) -> bool:
    if prepare_refusal_present and (
        status != "refused_before_stop" or type(prepare_refusal) is not str
        or prepare_refusal not in _PREPARE_REFUSAL_REASONS
    ):
        return False
    if prebackup_gate_present and (
        status != "refused_before_backup" or type(prebackup_gate) is not str
        or prebackup_gate not in _PREBACKUP_REFUSAL_GATES
    ):
        return False
    if status in {"installed", "compensated_restored", "compensated_stopped", "unknown"}:
        return (not prebackup_gate_present and _sha256(old) and _sha256(new)
                and _sha256(backup))
    if status == "refused_before_backup":
        return old is None and new is None and backup is None
    if status == "refused_before_stop":
        return (not prebackup_gate_present and _sha256(old) and _sha256(new)
                and (backup is None or _sha256(backup)))
    return False


def _open_directory(path: Path) -> tuple[int, os.stat_result]:
    """Open a fixed absolute directory through no-follow root-owned ancestors."""
    if not path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts[1:]):
        _refuse()
    descriptor = None
    try:
        descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC)
        info = os.fstat(descriptor)
        if (info.st_uid != _OWNER_UID or info.st_gid != _OWNER_GID or stat.S_IMODE(info.st_mode) & 0o022
                or os.get_inheritable(descriptor)):
            _refuse()
        for index, name in enumerate(path.parts[1:]):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC,
                            dir_fd=descriptor)
            child_info = os.fstat(child)
            named_info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if ((child_info.st_dev, child_info.st_ino) != (named_info.st_dev, named_info.st_ino)
                    or child_info.st_uid != _OWNER_UID or child_info.st_gid != _OWNER_GID
                    or stat.S_IMODE(child_info.st_mode) & 0o022
                    or os.get_inheritable(child)):
                os.close(child)
                _refuse()
            os.close(descriptor)
            descriptor = child
            info = child_info
        if stat.S_IMODE(info.st_mode) not in {0o700, 0o755}:
            _refuse()
        result, descriptor = descriptor, None
        return result, info
    except Exception:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        _refuse()


def _open_runtime_directory(*, create: bool) -> tuple[int, os.stat_result]:
    """Create only the fixed private state leaf on first admitted use."""
    path = _RUNTIME_DIRECTORY
    if not create:
        return _open_directory(path)
    if not path.is_absolute() or path.name in {"", ".", ".."}:
        _refuse()
    parent = child = None
    try:
        parent, _parent_info = _open_directory(path.parent)
        try:
            os.mkdir(path.name, 0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
        child = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC,
                        dir_fd=parent)
        info = os.fstat(child)
        named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if ((info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)
                or info.st_uid != _OWNER_UID or info.st_gid != _OWNER_GID
                or stat.S_IMODE(info.st_mode) not in {0o700, 0o755}
                or stat.S_IMODE(info.st_mode) & 0o022 or os.get_inheritable(child)):
            _refuse()
        result, child = child, None
        return result, info
    except Exception:
        _refuse()
    finally:
        for descriptor in (child, parent):
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    _refuse()


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _refuse()
        result[key] = value
    return result


def _owner_bytes(lease: InstallationAdmission) -> bytes:
    return (json.dumps({
        "schema": _OWNER_SCHEMA,
        "operation_id": lease.operation_id,
        "channel": lease.channel,
        "candidate_sha": lease.candidate_sha,
        "image_digest": lease.image_digest,
        "bundle_name": lease.bundle_name,
        "caller": lease.caller_identity,
        **({"approval_sha256": lease._approval_sha256, "host_sha256": lease._host_sha256}
           if lease.channel == "prod" else {}),
    }, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _start_authorization_name(channel: str) -> str:
    return f"{channel}.source-installation-start.json"


def _start_authorization_bytes(
    lease: InstallationAdmission, phase: str, generation_sha256: str,
) -> bytes:
    if (type(lease.operation_id) is not str or type(lease.candidate_sha) is not str
            or type(lease.image_digest) is not str or type(lease.caller_identity) is not dict):
        _refuse()
    return (json.dumps({
        "schema": _START_AUTHORIZATION_SCHEMA,
        "operation_id": lease.operation_id,
        "channel": lease.channel,
        "candidate_sha": lease.candidate_sha,
        "image_digest": lease.image_digest,
        "phase": phase,
        "generation_sha256": generation_sha256,
        **({"owner_sha256": _sha(_owner_bytes(lease))} if lease.channel == "prod" else {}),
        "caller": lease.caller_identity,
    }, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _stat_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read_proc_entry(directory_fd: int, name: str, limit: int) -> bytes:
    descriptor = None
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | _CLOEXEC, dir_fd=directory_fd)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or os.get_inheritable(descriptor):
            _refuse()
        chunks = bytearray()
        while len(chunks) <= limit:
            block = os.read(descriptor, min(4096, limit + 1 - len(chunks)))
            if not block:
                break
            chunks.extend(block)
        if len(chunks) > limit:
            _refuse()
        return bytes(chunks)
    except Exception:
        _refuse()
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                _refuse()


def _proc_stat_identity(raw: bytes) -> tuple[bytes, bytes]:
    """Return the run-invariant ``pid (comm)`` prefix and start time of one procfs stat read.

    State, CPU times and fault counters change whenever the process runs, so a raw
    byte comparison refuses any live, busy process.
    """
    closing = raw.rfind(b")")
    fields = raw[closing + 2:].split()
    if closing < 0 or len(fields) <= 19 or not fields[19].isdigit():
        _refuse()
    return raw[:closing + 1], fields[19]


def _proc_identity(pid: int) -> dict[str, object]:
    """Read a stable PID/start-time/argv/executable identity from procfs."""
    if type(pid) is not int or not 0 < pid < 2**31:
        _refuse()
    proc_root = process = None
    try:
        proc_root = os.open(_PROC, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC)
        process = os.open(str(pid), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC,
                          dir_fd=proc_root)
        initial = os.fstat(process)
        first_stat = _read_proc_entry(process, "stat", 8192)
        first_command = _read_proc_entry(process, "cmdline", 65536)
        first_executable = os.stat("exe", dir_fd=process)
        second_stat = _read_proc_entry(process, "stat", 8192)
        second_command = _read_proc_entry(process, "cmdline", 65536)
        second_executable = os.stat("exe", dir_fd=process)
        named = os.stat(str(pid), dir_fd=proc_root, follow_symlinks=False)
        if ((initial.st_dev, initial.st_ino) != (named.st_dev, named.st_ino)
                or _proc_stat_identity(first_stat) != _proc_stat_identity(second_stat)
                or first_command != second_command
                or _stat_identity(first_executable) != _stat_identity(second_executable)
                or not first_command or not first_command.endswith(b"\0")):
            _refuse()
        closing = first_stat.rfind(b")")
        fields = first_stat[closing + 2:].split()
        if closing < 0 or len(fields) <= 19 or not fields[19].isdigit():
            _refuse()
        return {
            "pid": pid,
            "start_time": int(fields[19]),
            "argv_sha256": _sha(first_command),
            "executable_sha256": _sha(json.dumps(
                _stat_identity(first_executable), separators=(",", ":"),
            ).encode("ascii")),
        }
    except Exception:
        _refuse()
    finally:
        for descriptor in (process, proc_root):
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    _refuse()


def _launcher_sha256() -> str:
    descriptor = None
    try:
        descriptor = os.open(_FIXED_LAUNCHER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC)
        before = os.fstat(descriptor)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != _OWNER_UID or before.st_gid != _OWNER_GID
                or stat.S_IMODE(before.st_mode) != 0o755 or before.st_nlink != 1
                or not 0 < before.st_size <= 65536 or os.get_inheritable(descriptor)):
            _refuse()
        raw = os.pread(descriptor, before.st_size + 1, 0)
        named = os.stat(_FIXED_LAUNCHER, follow_symlinks=False)
        if (len(raw) != before.st_size or _stat_identity(os.fstat(descriptor)) != _stat_identity(before)
                or _stat_identity(named) != _stat_identity(before)):
            _refuse()
        return _sha(raw)
    except Exception:
        _refuse()
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                _refuse()


def _fixed_caller_identity(channel: str) -> dict[str, object]:
    """Bind exclusive ownership to the fixed root launcher RPC process."""
    expected_argv = [str(_FIXED_LAUNCHER), "rpc", channel]
    if (channel not in {"dev", "test"} or os.geteuid() != _OWNER_UID or os.getegid() != _OWNER_GID
            or sys.argv != expected_argv):
        _refuse()
    process = _proc_identity(os.getpid())
    expected_process_argv = [str(_FIXED_RUNTIME), *expected_argv]
    expected_command = b"\0".join(os.fsencode(item) for item in expected_process_argv) + b"\0"
    if process["argv_sha256"] != _sha(expected_command):
        _refuse()
    try:
        executable = os.stat("/proc/self/exe")
        runtime = os.stat(_FIXED_RUNTIME)
        if (_stat_identity(executable) != _stat_identity(runtime)
                or not stat.S_ISREG(runtime.st_mode) or runtime.st_uid != _OWNER_UID
                or runtime.st_gid != _OWNER_GID or runtime.st_mode & 0o022
                or not runtime.st_mode & 0o111):
            _refuse()
    except Exception:
        _refuse()
    return {
        **process,
        "uid": os.geteuid(),
        "gid": os.getegid(),
        "launcher_sha256": _launcher_sha256(),
    }


def _checkout_binding(checkout: Path, candidate_sha: str) -> dict[str, object]:
    """Read the exact clean checkout identity and direct rpc script bytes."""
    descriptors: list[int] = []
    try:
        if (not checkout.is_absolute() or len(checkout.parts) < 2
                or str(checkout) != os.path.abspath(checkout)
                or type(candidate_sha) is not str
                or re.fullmatch(r"[0-9a-f]{40}", candidate_sha) is None
                or "\\" in str(checkout)
                or any(part in {"", ".", ".."} for part in checkout.parts[1:])):
            _refuse()
        current = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC)
        descriptors.append(current)
        root = os.fstat(current)
        path_parts = checkout.parts[1:]
        for index, part in enumerate(path_parts):
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC,
                            dir_fd=current)
            descriptors.append(child)
            root = os.fstat(child)
            named_root = os.stat(part, dir_fd=current, follow_symlinks=False)
            is_checkout = index == len(path_parts) - 1
            allowed_modes = {0o700, 0o755} if is_checkout else {0o700, 0o750, 0o755}
            if ((root.st_dev, root.st_ino) != (named_root.st_dev, named_root.st_ino)
                    or not stat.S_ISDIR(root.st_mode)
                    or (root.st_uid != _OWNER_UID if is_checkout else root.st_uid not in {0, _OWNER_UID})
                    or (root.st_gid != _OWNER_GID if is_checkout else root.st_mode & 0o022 != 0)
                    or stat.S_IMODE(root.st_mode) not in allowed_modes
                    or os.get_inheritable(child)):
                _refuse()
            current = child
        if (root.st_uid != _OWNER_UID or root.st_gid != _OWNER_GID
                or stat.S_IMODE(root.st_mode) not in {0o700, 0o755}):
            _refuse()
        scripts_fd = os.open("scripts", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC,
                             dir_fd=current)
        descriptors.append(scripts_fd)
        scripts_info = os.fstat(scripts_fd)
        scripts_named = os.stat("scripts", dir_fd=current, follow_symlinks=False)
        if ((scripts_info.st_dev, scripts_info.st_ino) != (scripts_named.st_dev, scripts_named.st_ino)
                or not stat.S_ISDIR(scripts_info.st_mode) or scripts_info.st_uid != _OWNER_UID
                or scripts_info.st_gid != _OWNER_GID
                or stat.S_IMODE(scripts_info.st_mode) not in {0o700, 0o755}
                or os.get_inheritable(scripts_fd)):
            _refuse()
        descriptor = os.open("postgres_deploy_service.py",
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC,
                             dir_fd=scripts_fd)
        descriptors.append(descriptor)
        info = os.fstat(descriptor)
        named = os.stat("postgres_deploy_service.py", dir_fd=scripts_fd, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID or info.st_gid != _OWNER_GID
                or info.st_mode & 0o022 or info.st_nlink != 1 or not 0 < info.st_size <= 2 * 1024 * 1024
                or os.get_inheritable(descriptor) or _stat_identity(info) != _stat_identity(named)):
            _refuse()
        raw = os.pread(descriptor, info.st_size + 1, 0)
        if len(raw) != info.st_size or _stat_identity(os.fstat(descriptor)) != _stat_identity(info):
            _refuse()
        environment = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0",
                       "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
        commands = (
            ["git", "-c", "safe.directory=" + str(checkout), "-C", str(checkout), "rev-parse", "--show-toplevel"],
            ["git", "-c", "safe.directory=" + str(checkout), "-C", str(checkout), "rev-parse", "HEAD"],
            ["git", "-c", "safe.directory=" + str(checkout), "-C", str(checkout), "status", "--porcelain=v1",
             "--untracked-files=all", "--", *_CANDIDATE_CLEAN_PATHS],
        )
        results = [subprocess.run(command, env=environment, stdin=subprocess.DEVNULL,
                                  capture_output=True, check=False, timeout=20)
                   for command in commands]
        if (any(result.returncode != 0 or result.stderr for result in results)
                or Path(os.fsdecode(results[0].stdout.rstrip(b"\n"))) != checkout
                or results[1].stdout.rstrip(b"\n").decode("ascii") != candidate_sha
                or results[2].stdout):
            _refuse()
        return {"path": str(checkout), "device": root.st_dev, "inode": root.st_ino,
                "mode": stat.S_IMODE(root.st_mode), "revision": candidate_sha,
                "script_sha256": _sha(raw)}
    except Exception:
        _refuse()
    finally:
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                _refuse()


def require_verified_candidate_entrypoint(checkout: Path, candidate_sha: str) -> None:
    """Require the app transaction to run under the exact Git-bound candidate launcher."""
    binding = getattr(sys, _VERIFIED_CANDIDATE_ENTRYPOINT, None)
    if (not isinstance(checkout, Path) or not checkout.is_absolute()
            or type(candidate_sha) is not str or re.fullmatch(r"[0-9a-f]{40}", candidate_sha) is None
            or type(binding) is not dict or set(binding) != {"candidate_sha", "checkout", "script_sha256"}
            or binding.get("candidate_sha") != candidate_sha
            or binding.get("checkout") != str(checkout)
            or not _sha256(binding.get("script_sha256"))):
        _refuse()
    try:
        environment = {
            "PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
        }
        safe = "safe.directory=" + str(checkout)
        listing = subprocess.run(
            ["git", "-c", safe, "-C", str(checkout), "ls-tree", "-z", candidate_sha,
             "--", "scripts/postgres_deploy_service.py"],
            env=environment, stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=20,
        )
        records = listing.stdout.split(b"\0") if listing.stdout.endswith(b"\0") else []
        if listing.returncode != 0 or listing.stderr or len(records) != 2 or records[1] != b"":
            _refuse()
        header, separator, path = records[0].partition(b"\t")
        fields = header.split()
        if (not separator or path != b"scripts/postgres_deploy_service.py" or len(fields) != 3
                or fields[0] != b"100755" or fields[1] != b"blob"
                or re.fullmatch(rb"[0-9a-f]{40}", fields[2]) is None):
            _refuse()
        blob = subprocess.run(
            ["git", "-c", safe, "-C", str(checkout), "cat-file", "blob", fields[2].decode("ascii")],
            env=environment, stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=20,
        )
        source = blob.stdout
        if (blob.returncode != 0 or blob.stderr or not 0 < len(source) <= 2 * 1024 * 1024
                or _sha(source) != binding["script_sha256"]):
            _refuse()
    except Exception:
        _refuse()


def _candidate_checkout_caller_identity(channel: str, checkout: Path, candidate_sha: str) -> dict[str, object]:
    """Bind a direct rpc from the exact candidate checkout to its live process."""
    expected_script = checkout / "scripts" / "postgres_deploy_service.py"
    if (channel not in {"dev", "test", "prod"} or os.geteuid() != _OWNER_UID or os.getegid() != _OWNER_GID
            or sys.argv != [str(expected_script), "rpc", channel]):
        _refuse()
    require_verified_candidate_entrypoint(checkout, candidate_sha)
    process = _proc_identity(os.getpid())
    expected_command = b"\0".join(os.fsencode(item) for item in (
        str(_FIXED_RUNTIME), str(expected_script), "rpc", channel,
    )) + b"\0"
    if process["argv_sha256"] != _sha(expected_command):
        _refuse()
    try:
        executable = os.stat("/proc/self/exe")
        runtime = os.stat(_FIXED_RUNTIME)
        if (_stat_identity(executable) != _stat_identity(runtime)
                or not stat.S_ISREG(runtime.st_mode) or runtime.st_uid != _OWNER_UID
                or runtime.st_gid != _OWNER_GID or runtime.st_mode & 0o022 or not runtime.st_mode & 0o111):
            _refuse()
    except Exception:
        _refuse()
    return {**process, "uid": os.geteuid(), "gid": os.getegid(),
            "launcher_sha256": _launcher_sha256(),
            "candidate_sha": candidate_sha,
            "source_checkout": _checkout_binding(checkout, candidate_sha)}


def _checkout_caller_binding(caller: dict[str, object]) -> dict[str, object] | None:
    binding = caller.get("source_checkout")
    if binding is None:
        return None
    if (type(binding) is not dict or set(binding) != {
            "path", "device", "inode", "mode", "revision", "script_sha256",
    } or any(type(binding[key]) is not int for key in ("device", "inode", "mode"))
            or binding["device"] < 0 or binding["inode"] <= 0
            or binding["mode"] not in {0o700, 0o755}
            or type(binding["path"]) is not str or not Path(binding["path"]).is_absolute()
            or type(binding["revision"]) is not str
            or binding["revision"] != caller.get("candidate_sha")
            or type(binding["script_sha256"]) is not str
            or re.fullmatch(r"[0-9a-f]{64}", binding["script_sha256"]) is None):
        _refuse()
    return binding


def _verify_checkout_caller(caller: dict[str, object]) -> None:
    binding = _checkout_caller_binding(caller)
    if binding is None:
        return
    selected = _checkout_binding(Path(cast(str, binding["path"])), cast(str, binding["revision"]))
    if selected != binding:
        _refuse()


def _verify_live_caller(caller: dict[str, object]) -> None:
    try:
        if (os.getpid() != caller["pid"] or os.geteuid() != caller["uid"]
                or os.getegid() != caller["gid"]):
            _refuse()
        current = _proc_identity(os.getpid())
        if any(current[key] != caller[key] for key in (
                "pid", "start_time", "argv_sha256", "executable_sha256")):
            _refuse()
        _verify_checkout_caller(caller)
    except Exception:
        _refuse()


def _verify_peer_caller(caller: dict[str, object], credentials: tuple[int, int, int]) -> None:
    if (type(credentials) is not tuple or len(credentials) != 3
            or any(type(value) is not int for value in credentials)):
        _refuse()
    pid, uid, gid = credentials
    if (pid != caller["pid"] or uid != caller["uid"] or gid != caller["gid"]):
        _refuse()
    current = _proc_identity(pid)
    if any(current[key] != caller[key] for key in (
            "pid", "start_time", "argv_sha256", "executable_sha256")):
        _refuse()
    _verify_checkout_caller(caller)


def _owner_record(raw: bytes, channel: str) -> dict[str, object]:
    try:
        record = json.loads(raw, object_pairs_hook=_unique)
    except Exception:
        _refuse()
    if (type(record) is not dict
            or set(record) != {
                "schema", "operation_id", "channel", "candidate_sha", "image_digest", "bundle_name", "caller",
            } | ({"approval_sha256", "host_sha256"} if channel == "prod" else set())
            or (channel == "prod" and (
                not _sha256(record["approval_sha256"]) or not _sha256(record["host_sha256"])))
            or record["schema"] != _OWNER_SCHEMA or record["channel"] != channel
            or type(record["operation_id"]) is not str
            or type(record["candidate_sha"]) is not str
            or type(record["image_digest"]) is not str
            or type(record["bundle_name"]) is not str
            or type(record["caller"]) is not dict):
        _refuse()
    try:
        if (str(UUID(record["operation_id"])) != record["operation_id"]
                or re.fullmatch(r"[0-9a-f]{40}", record["candidate_sha"]) is None
                or re.fullmatch(r"sha256:[0-9a-f]{64}", record["image_digest"]) is None
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", record["bundle_name"]) is None):
            _refuse()
    except Exception:
        _refuse()
    caller = record["caller"]
    fixed_fields = {
        "pid", "uid", "gid", "start_time", "argv_sha256", "executable_sha256", "launcher_sha256",
    }
    checkout_fields = fixed_fields | {"candidate_sha", "source_checkout"}
    if (set(caller) not in (fixed_fields, checkout_fields)
            or (channel == "prod" and (set(caller) != checkout_fields or caller["uid"] != _OWNER_UID
                or caller["gid"] != _OWNER_GID or _owner_digest(record) != _sha(raw)))
            or any(type(caller[key]) is not int for key in ("pid", "uid", "gid", "start_time"))
            or not 0 < caller["pid"] < 2**31 or caller["uid"] < 0 or caller["gid"] < 0
            or caller["start_time"] <= 0
            or any(type(caller[key]) is not str or re.fullmatch(r"[0-9a-f]{64}", caller[key]) is None
                   for key in ("argv_sha256", "executable_sha256", "launcher_sha256"))
            or (set(caller) == checkout_fields and (
                type(caller["candidate_sha"]) is not str
                or caller["candidate_sha"] != record["candidate_sha"]
                or type(caller["source_checkout"]) is not dict))):
        _refuse()
    if set(caller) == checkout_fields:
        _checkout_caller_binding(caller)
    return record


def _owner_digest(owner: dict[str, object]) -> str:
    return _sha((json.dumps(owner, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"))


def _terminal_receipt(owner: dict[str, object]) -> dict[str, object]:
    parent = descriptor = None
    name = f"bws-source-installation-{owner['operation_id']}.receipt.json"
    try:
        parent, _ = _open_directory(_RECEIPT_DIRECTORY)
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC,
                             dir_fd=parent)
        info = os.fstat(descriptor)
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID or info.st_gid != _OWNER_GID
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or not 0 < info.st_size <= 4096 or os.get_inheritable(descriptor)
                or (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)):
            _refuse()
        raw = os.pread(descriptor, info.st_size + 1, 0)
        if len(raw) != info.st_size:
            _refuse()
        receipt = json.loads(raw, object_pairs_hook=_unique)
        expected = {
            "schema": _RECEIPT_SCHEMA,
            "operation_id": owner["operation_id"],
            "channel": owner["channel"],
            "candidate_sha": owner["candidate_sha"],
            "image_digest": owner["image_digest"],
        }
        receipt_fields = {
            "schema", "operation_id", "channel", "candidate_sha", "image_digest",
            "old_generation_sha256", "new_generation_sha256", "backup_manifest_sha256", "status",
        }
        if owner["channel"] == "prod":
            expected["owner_sha256"] = _owner_digest(owner)
            receipt_fields.add("owner_sha256")
        gate_present = type(receipt) is dict and "prebackup_gate" in receipt
        refusal_present = type(receipt) is dict and "prepare_refusal" in receipt
        if (type(receipt) is not dict or any(receipt.get(key) != value for key, value in expected.items())
                or not _final_check_is_valid(receipt.get("status"), receipt)
                or receipt.get("status") not in _RECEIPT_STATUSES
                or not _receipt_generations(receipt.get("status"), receipt.get("old_generation_sha256"),
                                            receipt.get("new_generation_sha256"),
                                            receipt.get("backup_manifest_sha256"),
                                            prebackup_gate_present=gate_present,
                                            prebackup_gate=receipt.get("prebackup_gate"),
                                            prepare_refusal_present=refusal_present,
                                            prepare_refusal=receipt.get("prepare_refusal"))
                or set(receipt) - _FINAL_RECEIPT_FIELDS not in (
                    receipt_fields, receipt_fields | {"prebackup_gate"},
                    receipt_fields | {"prepare_refusal"})):
            _refuse()
        return receipt
    except Exception:
        _refuse()
    finally:
        for fd in (descriptor, parent):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _require_unused_receipt_slot(operation_id: str) -> None:
    """Never reuse an operation with a receipt or an earlier cache binding."""
    parent = binding_parent = None
    try:
        parent, _ = _open_directory(_RECEIPT_DIRECTORY)
        name = f"bws-source-installation-{operation_id}.receipt.json"
        binding_parent, _ = _open_directory(_RUNTIME_DIRECTORY)
        for descriptor, selected in (
            (parent, name),
            (binding_parent, f"bws-source-installation-{operation_id}.terminal-owner.json"),
            (binding_parent, f"bws-source-installation-{operation_id}.image-intent.json"),
            (binding_parent, f"bws-source-installation-{operation_id}.image-binding.json"),
            (binding_parent, f"bws-source-installation-{operation_id}.image-pull-finished.json"),
        ):
            try:
                os.stat(selected, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                continue
            _refuse()
    except Exception:
        _refuse()
    finally:
        for opened in (binding_parent, parent):
            if opened is not None:
                try:
                    os.close(opened)
                except OSError:
                    _refuse()


def _open_lock(parent_fd: int, name: str, *, create: bool) -> tuple[int, os.stat_result]:
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC
    if create:
        flags |= os.O_CREAT
    try:
        descriptor = os.open(name, flags, 0o600, dir_fd=parent_fd)
        info = os.fstat(descriptor)
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if ((info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)
                or not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID
                or info.st_gid != _OWNER_GID or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1 or os.get_inheritable(descriptor)):
            _refuse()
        return descriptor, info
    except FileNotFoundError:
        if not create:
            raise
        _refuse()
    except Exception:
        _refuse()


def _owner_marker(parent_fd: int, channel: str) -> bytes | None:
    descriptor = None
    name = f"{channel}.source-installation.lock"
    try:
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC,
                                 dir_fd=parent_fd)
        except FileNotFoundError:
            return None
        info = os.fstat(descriptor)
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if ((info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)
                or not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID
                or info.st_gid != _OWNER_GID or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1 or os.get_inheritable(descriptor)):
            _refuse()
        raw = os.pread(descriptor, 4097, 0)
        if len(raw) > 4096:
            _refuse()
        return raw
    except Exception:
        _refuse()
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                _refuse()


def _require_exclusive_lock(parent_fd: int, name: str, identity: tuple[int, int]) -> None:
    descriptor = None
    try:
        descriptor, info = _open_lock(parent_fd, name, create=False)
        if (info.st_dev, info.st_ino) != identity:
            _refuse()
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                _refuse()
        else:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            _refuse()
    except Exception:
        _refuse()
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                _refuse()


def _require_terminal_channel_owners(parent_fd: int, *, require_prod: bool = False) -> None:
    """Reject a crashed owner even after its flock was released."""
    # All generations see the same hold until exact terminal retirement.
    prod = _owner_marker(parent_fd, "prod")
    if prod or (require_prod and prod is None):
        _refuse()
    for channel in ("dev", "test"):
        raw = _owner_marker(parent_fd, channel)
        if not raw:
            continue
        owner = _owner_record(raw, channel)
        receipt = _terminal_receipt(owner)
        if receipt["status"] not in _ADMISSION_TERMINAL_STATUSES:
            _refuse()


def _recovery_request(channel: str, request: object) -> dict[str, str]:
    """Validate the immutable binding used by same-operation recovery."""
    fields = {"action", "operation_id", "candidate_sha", "image_digest", "bundle_name"}
    if channel not in {"dev", "test", "prod"} or type(request) is not dict or set(request) != fields:
        _refuse()
    operation_id = request.get("operation_id")
    candidate_sha = request.get("candidate_sha")
    image_digest = request.get("image_digest")
    bundle_name = request.get("bundle_name")
    try:
        if (request.get("action") != _SOURCE_INSTALLATION_RECONCILE_ACTION
                or type(operation_id) is not str or str(UUID(operation_id)) != operation_id
                or type(candidate_sha) is not str
                or re.fullmatch(r"[0-9a-f]{40}", candidate_sha) is None
                or type(image_digest) is not str
                or re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest) is None
                or type(bundle_name) is not str
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", bundle_name) is None):
            _refuse()
    except Exception:
        _refuse()
    return {
        "operation_id": operation_id,
        "candidate_sha": candidate_sha,
        "image_digest": image_digest,
        "bundle_name": bundle_name,
    }


def _recovery_unresolved(reason: str) -> dict[str, object]:
    if reason not in _RECOVERY_REFUSAL_REASONS:
        reason = "lock_recheck_failed"
    return {"source_installation": {"status": "unresolved", "reason": reason}}


def _write_operation_receipt(operation_id: str, raw: bytes) -> None:
    if len(raw) > 4096:
        _refuse()
    parent = None
    name = f"bws-source-installation-{operation_id}.receipt.json"
    try:
        parent, _ = _open_directory(_RECEIPT_DIRECTORY)
        _publish_private_operation_record(parent, name, raw)
    except Exception:
        _refuse()
    finally:
        if parent is not None:
            os.close(parent)



def _read_private_record(parent: int, name: str, limit: int = 4096) -> bytes | None:
    descriptor = None
    try:
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC, dir_fd=parent)
        except FileNotFoundError:
            return None
        info = os.fstat(descriptor)
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID or info.st_gid != _OWNER_GID
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or not 0 < info.st_size <= limit or os.get_inheritable(descriptor)
                or (named.st_dev, named.st_ino) != (info.st_dev, info.st_ino)):
            _refuse()
        raw = os.pread(descriptor, info.st_size + 1, 0)
        if (len(raw) != info.st_size or _stat_identity(os.fstat(descriptor)) != _stat_identity(info)
                or _stat_identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _stat_identity(info)):
            _refuse()
        return raw
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _private_input(path: Path, limit: int = 4096) -> bytes:
    parent, _ = _open_directory(path.parent)
    try:
        raw = _read_private_record(parent, path.name, limit)
        if raw is None:
            _refuse()
        return raw
    finally:
        os.close(parent)


def _prod_host() -> tuple[bytes, Path, str]:
    """Bind the no-follow transaction lock namespace even after the grant expires."""
    config = _private_input(_HOST_CONFIGURATION / "prod.json", 65536)
    installed = json.loads(config, object_pairs_hook=_unique)
    if type(installed) is not dict or type(installed.get("root")) is not str:
        _refuse()
    root = Path(installed["root"])
    if not root.is_absolute() or ".." in root.parts:
        _refuse()
    identities = []
    for path in (root, root / "config/deploy"):
        fd, info = _open_directory(path)
        os.close(fd)
        identities.append((info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode))
    binding = [os.uname().nodename, _sha(config), identities]
    return config, root, _sha(json.dumps(binding, separators=(",", ":")).encode("ascii"))


def require_prod_installation_host(owner: dict[str, object], root: Path) -> None:
    _, configured, digest = _prod_host()
    if configured != root or digest != owner.get("host_sha256"):
        _refuse()


def _require_prod_channel_idle(expected_host: str | None) -> None:
    """A retained deployment needs its own recovery, which a source hold would block."""
    _, root, host = _prod_host()
    if host != expected_host:
        _refuse()
    parent, _ = _open_directory(root / "config/deploy")
    try:
        try:
            os.stat("prod.env.lock", dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        _refuse()
    finally:
        os.close(parent)


def _prod_inputs(request: dict[str, str], launcher: str) -> tuple[bytes, Path, Path, str]:
    """The host operator supplies both records outside the candidate and RPC."""
    directory = _HOST_CONFIGURATION
    approval = _private_input(directory / "prod.source-installation.json")
    qualification = _private_input(directory / "prod.source-qualification.json")
    config, root, host_sha256 = _prod_host()
    approved, qualified = (json.loads(raw, object_pairs_hook=_unique) for raw in (approval, qualification))
    for record in (approved, qualified):
        if (type(record) is not dict or type(record.get("operator")) is not str
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._@-]{0,127}", record["operator"])
                or type(record.get("valid_from")) is not int or type(record.get("valid_until")) is not int
                or not record["valid_from"] <= time.time() < record["valid_until"]):
            _refuse()
    if qualified != {
        "schema": "bws-prod-source-qualification.v1", "channel": "prod",
        "procedure": "source-installation-and-recovery.v1", "host": os.uname().nodename,
        "config_sha256": _sha(config), "launcher_sha256": launcher,
        "candidate_sha": request["candidate_sha"], "operator": qualified["operator"],
        "valid_from": qualified["valid_from"], "valid_until": qualified["valid_until"],
    }:
        _refuse()
    if (set(approved) != set(request) | {
            "schema", "operator", "valid_from", "valid_until", "qualification_sha256",
            "promotion_plan", "approved_plan_digest", "stable_sha", "release_operator",
            "functional_receipt_id", "plan_sha256",
    } or approved["schema"] != "bws-prod-source-installation.v1"
            or any(approved[key] != value for key, value in request.items())
            or approved["qualification_sha256"] != _sha(qualification)
            or not isinstance(approved["promotion_plan"], str)):
        _refuse()
    plan = Path(approved["promotion_plan"])
    if not plan.is_absolute() or str(plan) != approved["promotion_plan"] or ".." in plan.parts:
        _refuse()
    if _sha(_private_input(plan, 262144)) != approved["plan_sha256"]:
        _refuse()
    return approval, plan, root, host_sha256


def _authorize_prod_installation(request: dict[str, str], launcher: str) -> tuple[str, str]:
    """Authenticate the protected transition independently of the local operation grant."""
    from app.release_channels.stable_promotion import authorize_promotion

    inputs = _prod_inputs(request, launcher)
    approval, plan, root, host_sha256 = inputs
    approved = json.loads(approval, object_pairs_hook=_unique)
    release = authorize_promotion(plan, phase="deploy", source_repo=root,
                                  candidate_sha=request["candidate_sha"], image_digest=request["image_digest"])
    if (release["candidate"]["sha"] != request["candidate_sha"]
            or release["image_digest"] != request["image_digest"]
            or release["operator"] != approved["release_operator"]
            or any(release[key] != approved[key] for key in (
                "stable_sha", "approved_plan_digest", "functional_receipt_id"))
            or _prod_inputs(request, launcher) != inputs):
        _refuse()
    return _sha(approval), host_sha256


def _source_pull_recovery_gate(
    parent: int, owner: dict[str, object],
) -> tuple[str, bytes | None, bytes | None, bytes | None]:
    """Validate this owner's immutable image binding and optional completion.

    A pull-mode owner always publishes its image intent before the owner marker,
    so an owner with no image companion at all is a cached-image (non-pull)
    installation whose transaction never recorded a receipt.  Any partial
    companion set without the intent stays unresolved.
    """
    from app.ops.pg_acceptance import IMAGE_REPOSITORY

    prefix = f"bws-source-installation-{owner['operation_id']}"
    intent_raw = _read_private_record(parent, prefix + ".image-intent.json")
    if intent_raw is None:
        if (_read_private_record(parent, prefix + ".image-binding.json") is not None
                or _read_private_record(parent, prefix + ".image-pull-finished.json") is not None):
            _refuse()
        return "source_transaction_unrecorded", None, None, None
    try:
        intent = json.loads(intent_raw, object_pairs_hook=_unique)
        if (type(intent) is not dict
                or set(intent) != {"schema", "operation_id", "channel", "candidate_sha", "image_digest", "repository"}
                or intent["schema"] != "bws-source-image-intent.v1"
                or intent["repository"] != IMAGE_REPOSITORY
                or any(intent[key] != owner[key] for key in ("operation_id", "channel", "candidate_sha", "image_digest"))):
            _refuse()
    except Exception:
        _refuse()
    binding_raw = _read_private_record(parent, prefix + ".image-binding.json")
    if binding_raw is None:
        if _read_private_record(parent, prefix + ".image-pull-finished.json") is not None:
            _refuse()
        return "source_pull_not_started", intent_raw, None, None
    try:
        binding = json.loads(binding_raw, object_pairs_hook=_unique)
        if (type(binding) is not dict
                or set(binding) != {"schema", "operation_id", "channel", "candidate_sha", "image_digest",
                                    "repository", "store"}
                or binding["schema"] != "bws-source-image-binding.v1"
                or binding["repository"] != IMAGE_REPOSITORY
                or any(binding[key] != owner[key] for key in ("operation_id", "channel", "candidate_sha", "image_digest"))):
            _refuse()
        _validate_image_store(binding["store"])
        finished_raw = _read_private_record(parent, prefix + ".image-pull-finished.json")
        if finished_raw is None:
            return "source_pull_unresolved", intent_raw, binding_raw, None
        finished = json.loads(finished_raw, object_pairs_hook=_unique)
        if (type(finished) is not dict
                or finished != {"schema": "bws-source-image-pull-finished.v1",
                                "operation_id": owner["operation_id"],
                                "image_binding_sha256": hashlib.sha256(binding_raw).hexdigest()}):
            _refuse()
        return "source_pull_complete_before_backup", intent_raw, binding_raw, finished_raw
    except Exception:
        _refuse()


def _receipt_absent(operation_id: str) -> bool:
    parent = None
    try:
        parent, _ = _open_directory(_RECEIPT_DIRECTORY)
        try:
            os.stat(f"bws-source-installation-{operation_id}.receipt.json", dir_fd=parent,
                    follow_symlinks=False)
        except FileNotFoundError:
            return True
        return False
    finally:
        if parent is not None:
            os.close(parent)


def _archive_prod_owner(parent: int, descriptor: int, owner_raw: bytes) -> None:
    """Preserve the exact owner before clearing a terminal operation's active slot.

    The first fenced generation rejects every nonempty PROD marker. Both generations
    stay blocked until the receipt is durable and the deployment lock is retired.
    """
    owner = _owner_record(owner_raw, "prod")
    if (_terminal_receipt(owner)["status"] not in _ADMISSION_TERMINAL_STATUSES
            or _prod_host()[2] != owner["host_sha256"]):
        _refuse()
    name = f"bws-source-installation-{owner['operation_id']}.terminal-owner.json"
    if _read_private_record(parent, name) is None:
        _publish_private_operation_record(parent, name, owner_raw)
    if (_read_private_record(parent, name) != owner_raw or os.pread(descriptor, 4097, 0) != owner_raw
            or _stat_identity(os.fstat(descriptor)) != _stat_identity(
                os.stat("prod.source-installation.lock", dir_fd=parent, follow_symlinks=False))):
        _refuse()
    os.ftruncate(descriptor, 0)
    os.fsync(descriptor)


def reconcile_installation_operation(
    channel: str,
    request: object,
    *,
    retire: Callable[[dict[str, object], dict[str, object]], None] | None = None,
    prove_before_backup: Callable[[dict[str, object]], None] | None = None,
) -> dict[str, object]:
    """Recover one lost source-install response without adopting or replaying it.

    The runtime and channel locks are acquired exclusively before the owner and
    receipt are read.  ``retire`` is invoked while those locks remain held so a
    caller can prove/retire its second, source-side lock atomically.  Unknown
    and compensated-stopped receipts are returned but never retired.
    """
    try:
        selected = _recovery_request(channel, request)
    except InstallationAdmissionRefused:
        return _recovery_unresolved("request_binding")

    parent = global_fd = channel_fd = None
    global_identity = channel_identity = None
    try:
        try:
            parent, _ = _open_runtime_directory(create=False)
        except Exception:
            return _recovery_unresolved("runtime_state_missing")
        try:
            global_fd, global_info = _open_lock(parent, _GLOBAL_LOCK, create=False)
        except Exception:
            return _recovery_unresolved("runtime_state_missing")
        global_identity = (global_info.st_dev, global_info.st_ino)
        try:
            fcntl.flock(global_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                return _recovery_unresolved("global_lock_active")
            return _recovery_unresolved("lock_recheck_failed")
        try:
            channel_fd, channel_info = _open_lock(
                parent, f"{channel}.source-installation.lock", create=False,
            )
        except Exception:
            return _recovery_unresolved("runtime_state_missing")
        channel_identity = (channel_info.st_dev, channel_info.st_ino)
        try:
            fcntl.flock(channel_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                return _recovery_unresolved("channel_lock_active")
            return _recovery_unresolved("lock_recheck_failed")

        # Verify both named lock inodes before using them as recovery authority.
        named_global = os.stat(_GLOBAL_LOCK, dir_fd=parent, follow_symlinks=False)
        named_channel = os.stat(f"{channel}.source-installation.lock", dir_fd=parent, follow_symlinks=False)
        if ((named_global.st_dev, named_global.st_ino) != global_identity
                or (named_channel.st_dev, named_channel.st_ino) != channel_identity):
            return _recovery_unresolved("lock_recheck_failed")

        owner_raw = os.pread(channel_fd, 4097, 0)
        if os.pread(global_fd, 1, 0) or len(owner_raw) > 4096:
            return _recovery_unresolved("owner_missing")
        retained = owner_raw
        if not retained and channel == "prod":
            retained = _read_private_record(
                parent, f"bws-source-installation-{selected['operation_id']}.terminal-owner.json",
            ) or b""
        if not retained:
            return _recovery_unresolved("owner_missing")
        try:
            owner = _owner_record(retained, channel)
        except InstallationAdmissionRefused:
            return _recovery_unresolved("owner_invalid")
        if any(owner.get(key) != selected[key] for key in (
                "operation_id", "candidate_sha", "image_digest", "bundle_name",
        )):
            return _recovery_unresolved("owner_mismatch")
        try:
            receipt = _terminal_receipt(owner)
        except InstallationAdmissionRefused:
            # A missing production receipt is never proof of a no-effect refusal.
            if channel == "prod" or prove_before_backup is None or not _receipt_absent(cast(str, owner["operation_id"])):
                return _recovery_unresolved("receipt_invalid")
            try:
                image_evidence = _source_pull_recovery_gate(parent, owner)
                if os.pread(channel_fd, 4097, 0) != owner_raw or os.pread(global_fd, 1, 0):
                    return _recovery_unresolved("lock_recheck_failed")
                prove_before_backup(owner)
                if (_source_pull_recovery_gate(parent, owner) != image_evidence
                        or os.pread(channel_fd, 4097, 0) != owner_raw or os.pread(global_fd, 1, 0)):
                    return _recovery_unresolved("lock_recheck_failed")
                receipt = {
                    "schema": _RECEIPT_SCHEMA, "operation_id": owner["operation_id"],
                    "channel": owner["channel"], "candidate_sha": owner["candidate_sha"],
                    "image_digest": owner["image_digest"], "old_generation_sha256": None,
                    "new_generation_sha256": None, "backup_manifest_sha256": None,
                    "status": "refused_before_backup", "prebackup_gate": image_evidence[0],
                }
                raw = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
                _write_operation_receipt(cast(str, owner["operation_id"]), raw)
                receipt = _terminal_receipt(owner)
            except Exception:
                return _recovery_unresolved("receipt_invalid")

        # Re-read every identity and marker after receipt validation.  A
        # replacement pathname or changed owner is not evidence for recovery.
        global_after = os.fstat(global_fd)
        channel_after = os.fstat(channel_fd)
        global_named = os.stat(_GLOBAL_LOCK, dir_fd=parent, follow_symlinks=False)
        channel_named = os.stat(
            f"{channel}.source-installation.lock", dir_fd=parent, follow_symlinks=False,
        )
        if (os.pread(global_fd, 1, 0)
                or (global_after.st_dev, global_after.st_ino) != global_identity
                or (channel_after.st_dev, channel_after.st_ino) != channel_identity
                or (global_named.st_dev, global_named.st_ino) != global_identity
                or (channel_named.st_dev, channel_named.st_ino) != channel_identity
                or os.pread(channel_fd, 4097, 0) != owner_raw):
            return _recovery_unresolved("lock_recheck_failed")
        prod_terminal = channel == "prod" and receipt["status"] in _ADMISSION_TERMINAL_STATUSES
        if not owner_raw and not prod_terminal:
            return _recovery_unresolved("owner_invalid")
        if retire is not None:
            try:
                retire(owner, receipt)
            except Exception:
                return _recovery_unresolved("retirement_unproven")
        if os.pread(channel_fd, 4097, 0) != owner_raw:
            return _recovery_unresolved("lock_recheck_failed")
        if prod_terminal and owner_raw and retire is not None:
            _archive_prod_owner(parent, channel_fd, owner_raw)
        return {"source_installation": dict(receipt)}
    except InstallationAdmissionRefused:
        return _recovery_unresolved("lock_recheck_failed")
    except Exception:
        return _recovery_unresolved("lock_recheck_failed")
    finally:
        for descriptor in (channel_fd, global_fd, parent):
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass


def cleanup_must_skip(channel: str) -> bool:
    """Skip ExecStopPost writes unless the installation state is proven safe."""
    if channel not in {"dev", "test", "prod"}:
        _refuse()
    parent = descriptor = None
    exclusive_acquired = False
    try:
        parent, _ = _open_directory(_RUNTIME_DIRECTORY)
        try:
            descriptor, info = _open_lock(parent, _GLOBAL_LOCK, create=False)
        except FileNotFoundError:
            # Without the persistent cross-channel lock, absence of a writer is
            # unproven. The stop hook fails closed without creating files.
            return True
        if os.pread(descriptor, 1, 0):
            return True
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            exclusive_acquired = True
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                _refuse()
        if not exclusive_acquired:
            # A global shared reservation can still cover either channel.
            return True
        try:
            current = os.fstat(descriptor)
            named = os.stat(_GLOBAL_LOCK, dir_fd=parent, follow_symlinks=False)
            if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                    or (named.st_dev, named.st_ino) != (info.st_dev, info.st_ino)
                    or os.pread(descriptor, 1, 0)):
                return True
            _require_terminal_channel_owners(parent, require_prod=channel == "prod")
        except InstallationAdmissionRefused:
            # Missing/ambiguous evidence retains ownership; it never allows the
            # stop hook to perform its ordinary source cleanup.
            return True
        return False
    except Exception:
        # The stop hook is a no-write boundary. Missing or malformed admission
        # state is not evidence that source cleanup may proceed.
        return True
    finally:
        for fd in (descriptor, parent):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


def require_active_installation_owner(
    channel: str, operation_id: str, candidate_sha: str, image_digest: str,
    *, peer_credentials: tuple[int, int, int],
) -> dict[str, object]:
    """Authenticate the exact fixed launcher peer for an in-transaction callback."""
    if (channel not in {"dev", "test", "prod"} or type(operation_id) is not str
            or type(candidate_sha) is not str or type(image_digest) is not str):
        _refuse()
    parent = descriptor = global_descriptor = None
    try:
        parent, _ = _open_directory(_RUNTIME_DIRECTORY)
        global_descriptor, global_info = _open_lock(parent, _GLOBAL_LOCK, create=False)
        if os.pread(global_descriptor, 1, 0):
            _refuse()
        try:
            fcntl.flock(global_descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                _refuse()
        else:
            fcntl.flock(global_descriptor, fcntl.LOCK_UN)
            _refuse()
        name = f"{channel}.source-installation.lock"
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC,
                             dir_fd=parent)
        info = os.fstat(descriptor)
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if ((info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)
                or not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID
                or info.st_gid != _OWNER_GID or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1 or os.get_inheritable(descriptor)):
            _refuse()
        raw = os.pread(descriptor, 4097, 0)
        owner = _owner_record(raw, channel)
        if (owner["operation_id"] != operation_id or owner["candidate_sha"] != candidate_sha
                or owner["image_digest"] != image_digest):
            _refuse()
        caller = owner["caller"]
        if type(caller) is not dict:
            _refuse()
        _verify_peer_caller(caller, peer_credentials)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                _refuse()
        else:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            _refuse()
        global_named = os.stat(_GLOBAL_LOCK, dir_fd=parent, follow_symlinks=False)
        channel_named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if ((global_info.st_dev, global_info.st_ino) != (global_named.st_dev, global_named.st_ino)
                or (info.st_dev, info.st_ino) != (channel_named.st_dev, channel_named.st_ino)
                or os.pread(descriptor, 4097, 0) != raw
                or os.pread(global_descriptor, 1, 0)
                or not _receipt_absent(operation_id)):
            _refuse()
        return owner
    except Exception:
        _refuse()
    finally:
        for fd in (descriptor, global_descriptor, parent):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _publish_private_operation_record(parent: int, name: str, raw: bytes) -> None:
    """Publish a complete record under the already-held exclusive source locks."""
    descriptor = readback = None
    temporary = f".{name}.{uuid4().hex}.tmp"
    created = published = False
    try:
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            _refuse()
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
                             0o600, dir_fd=parent)
        created = True
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID or info.st_gid != _OWNER_GID
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or os.get_inheritable(descriptor) or os.write(descriptor, raw) != len(raw)):
            _refuse()
        os.fsync(descriptor)
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            _refuse()
        # Every cooperating publisher holds both source EX locks throughout;
        # no other publisher can create this name between the check and rename.
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        published = True
        readback = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC, dir_fd=parent)
        actual = os.fstat(readback)
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if ((actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino)
                or (named.st_dev, named.st_ino) != (info.st_dev, info.st_ino)
                or os.pread(readback, len(raw) + 1, 0) != raw):
            _refuse()
        os.fsync(parent)
    except Exception:
        _refuse()
    finally:
        for fd in (readback, descriptor):
            if fd is not None:
                os.close(fd)
        if created and not published:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass


def _publish_source_owner(lease: InstallationAdmission, name: str, raw: bytes) -> None:
    """Replace the channel inode atomically while the global EX lock fences readers."""
    temporary = f".{lease.channel}.source-owner-{uuid4().hex}.tmp"
    descriptor = None
    created = False
    renamed = False
    try:
        descriptor = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
                             0o600, dir_fd=lease._parent_fd)
        created = True
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID or info.st_gid != _OWNER_GID
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or os.get_inheritable(descriptor)):
            _refuse()
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.write(descriptor, raw) != len(raw):
            _refuse()
        os.fsync(descriptor)
        if os.pread(descriptor, len(raw) + 1, 0) != raw:
            _refuse()
        lease._verify_lock(owner=False)
        _require_exclusive_lock(lease._parent_fd, _GLOBAL_LOCK, lease._global_identity)
        _require_exclusive_lock(lease._parent_fd, name, lease._lock_identity)
        os.replace(temporary, name, src_dir_fd=lease._parent_fd, dst_dir_fd=lease._parent_fd)
        renamed = True
        old_fd = lease._lock_fd
        lease._lock_fd = descriptor
        lease._lock_identity = (info.st_dev, info.st_ino)
        descriptor = None
        os.close(old_fd)
        os.fsync(lease._parent_fd)
        lease._verify_lock(owner=True)
    except Exception:
        _refuse()
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if created and not renamed:
            try:
                os.unlink(temporary, dir_fd=lease._parent_fd)
            except FileNotFoundError:
                pass


@dataclass
class InstallationAdmission:
    channel: str
    mode: str
    operation_id: str | None
    candidate_sha: str | None
    image_digest: str | None
    bundle_name: str | None
    caller_identity: dict[str, object] | None
    _parent_fd: int
    _global_fd: int
    _lock_fd: int
    _parent_identity: tuple[int, int]
    _global_identity: tuple[int, int]
    _lock_identity: tuple[int, int]
    _completed: bool = False
    _closed: bool = False
    _start_authorization: bytes | None = None
    _image_binding_sha256: str | None = None
    _image_pull: bool = False
    _approval_sha256: str | None = None
    _host_sha256: str | None = None

    def require_prod_owner(self, *, revalidate: bool = False, check_window: bool = False) -> None:
        if (self.channel != "prod" or self.mode != "exclusive" or self._completed
                or not _sha256(self._approval_sha256) or self.caller_identity is None
                or self.operation_id is None or not _receipt_absent(self.operation_id)):
            _refuse()
        self._verify_lock(owner=True)
        if revalidate or check_window:
            request = {"action": "source-installation", "channel": "prod", "operation_id": self.operation_id,
                       "candidate_sha": cast(str, self.candidate_sha), "image_digest": cast(str, self.image_digest),
                       "bundle_name": cast(str, self.bundle_name)}
            launcher = cast(str, self.caller_identity["launcher_sha256"])
            if revalidate:
                digest, host = _authorize_prod_installation(request, launcher)
            else:
                approval, _, _, host = _prod_inputs(request, launcher)
                digest = _sha(approval)
            if digest != self._approval_sha256 or host != self._host_sha256:
                _refuse()
            self._verify_lock(owner=True)

    def require_prod_start(self, phase: str) -> None:
        self.require_prod_owner(check_window=True)
        name = _start_authorization_name(self.channel)
        if (self._start_authorization is None
                or json.loads(self._start_authorization)["phase"] != phase
                or _read_private_record(self._parent_fd, name) != self._start_authorization):
            _refuse()

    def bind_image_cache(self, store: dict[str, object]) -> None:
        """Durably bind this source owner to one Docker store before a pull.

        The existing owner wire format is also read by the installed launcher.
        Keep it unchanged; the immutable per-operation companion is retained in
        the same source-operation directory and is never an independent owner.
        """
        from app.ops.pg_acceptance import IMAGE_REPOSITORY

        if self.mode != "exclusive" or self._completed or not self._image_pull:
            _refuse()
        _validate_image_store(store)
        self._verify_lock(owner=True)
        intent_raw = _read_private_record(
            self._parent_fd, f"bws-source-installation-{self.operation_id}.image-intent.json",
        )
        try:
            intent = json.loads(cast(bytes, intent_raw), object_pairs_hook=_unique)
            if intent != {
                "schema": "bws-source-image-intent.v1", "operation_id": self.operation_id,
                "channel": self.channel, "candidate_sha": self.candidate_sha, "image_digest": self.image_digest,
                "repository": IMAGE_REPOSITORY,
            }:
                _refuse()
        except Exception:
            _refuse()
        raw = (json.dumps({
            "schema": "bws-source-image-binding.v1",
            "operation_id": self.operation_id,
            "channel": self.channel,
            "candidate_sha": self.candidate_sha,
            "image_digest": self.image_digest,
            "repository": IMAGE_REPOSITORY,
            "store": store,
        }, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
        name = f"bws-source-installation-{self.operation_id}.image-binding.json"
        self._write_image_companion(name, raw)
        self._image_binding_sha256 = hashlib.sha256(raw).hexdigest()

    def finish_image_pull(self) -> None:
        """Record that this exact pull was observed before source mutation starts."""
        if self._image_binding_sha256 is None:
            _refuse()
        raw = (json.dumps({
            "schema": "bws-source-image-pull-finished.v1",
            "operation_id": self.operation_id,
            "image_binding_sha256": self._image_binding_sha256,
        }, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
        name = f"bws-source-installation-{self.operation_id}.image-pull-finished.json"
        self._write_image_companion(name, raw)

    def _write_image_companion(self, name: str, raw: bytes) -> None:
        self._verify_lock(owner=True)
        _publish_private_operation_record(self._parent_fd, name, raw)
        self._verify_lock(owner=True)

    def _verify_lock(self, *, owner: bool) -> None:
        if (self._closed or os.get_inheritable(self._parent_fd)
                or os.get_inheritable(self._global_fd) or os.get_inheritable(self._lock_fd)):
            _refuse()
        parent = os.fstat(self._parent_fd)
        global_lock = os.fstat(self._global_fd)
        lock = os.fstat(self._lock_fd)
        try:
            global_named = os.stat(_GLOBAL_LOCK, dir_fd=self._parent_fd, follow_symlinks=False)
            named = os.stat(f"{self.channel}.source-installation.lock", dir_fd=self._parent_fd,
                            follow_symlinks=False)
        except Exception:
            _refuse()
        if ((parent.st_dev, parent.st_ino) != self._parent_identity
                or (global_lock.st_dev, global_lock.st_ino) != self._global_identity
                or (global_named.st_dev, global_named.st_ino) != self._global_identity
                or not stat.S_ISREG(global_lock.st_mode) or global_lock.st_uid != _OWNER_UID
                or global_lock.st_gid != _OWNER_GID or stat.S_IMODE(global_lock.st_mode) != 0o600
                or global_lock.st_nlink != 1 or os.pread(self._global_fd, 1, 0)
                or (lock.st_dev, lock.st_ino) != self._lock_identity
                or (named.st_dev, named.st_ino) != self._lock_identity
                or not stat.S_ISREG(lock.st_mode) or lock.st_uid != _OWNER_UID or lock.st_gid != _OWNER_GID
                or stat.S_IMODE(lock.st_mode) != 0o600 or lock.st_nlink != 1):
            _refuse()
        content = os.pread(self._lock_fd, 4097, 0)
        if len(content) > 4096:
            _refuse()
        if owner:
            if content != _owner_bytes(self):
                _refuse()
            if self.caller_identity is None:
                _refuse()
            _require_exclusive_lock(self._parent_fd, _GLOBAL_LOCK, self._global_identity)
            _require_exclusive_lock(
                self._parent_fd, f"{self.channel}.source-installation.lock", self._lock_identity,
            )
            _verify_live_caller(self.caller_identity)
        elif content:
            if self.channel == "prod":
                _refuse()
            receipt = _terminal_receipt(_owner_record(content, self.channel))
            if receipt["status"] not in _ADMISSION_TERMINAL_STATUSES:
                _refuse()

    def authorize_service_start(self, phase: str, generation_sha256: str) -> None:
        """Publish one exact start permit while this process owns both exclusive locks."""
        if (self.mode != "exclusive" or self._completed or self._start_authorization is not None
                or phase not in {"candidate", "restored-old"}
                or type(generation_sha256) is not str
                or re.fullmatch(r"[0-9a-f]{64}", generation_sha256) is None):
            _refuse()
        if self.channel == "prod":
            self.require_prod_owner(check_window=True)
        raw = _start_authorization_bytes(self, phase, generation_sha256)
        self._verify_lock(owner=True)
        name = _start_authorization_name(self.channel)
        descriptor = readback = None
        try:
            descriptor = os.open(
                name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
                0o600, dir_fd=self._parent_fd,
            )
            self._start_authorization = raw
            before = os.fstat(descriptor)
            named = os.stat(name, dir_fd=self._parent_fd, follow_symlinks=False)
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != _OWNER_UID or before.st_gid != _OWNER_GID
                    or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1
                    or (before.st_dev, before.st_ino) != (named.st_dev, named.st_ino)
                    or os.get_inheritable(descriptor)):
                _refuse()
            offset = 0
            while offset < len(raw):
                count = os.write(descriptor, raw[offset:])
                if count <= 0:
                    _refuse()
                offset += count
            os.fsync(descriptor)
            readback = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC,
                               dir_fd=self._parent_fd)
            actual = os.fstat(readback)
            current = os.stat(name, dir_fd=self._parent_fd, follow_symlinks=False)
            if ((actual.st_dev, actual.st_ino) != (before.st_dev, before.st_ino)
                    or (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino)
                    or os.pread(readback, len(raw) + 1, 0) != raw
                    or os.get_inheritable(readback)):
                _refuse()
            os.fsync(self._parent_fd)
        except Exception:
            _refuse()
        finally:
            for fd in (readback, descriptor):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        _refuse()
        self._verify_lock(owner=True)

    def confirm_service_start_consumed(self, phase: str, generation_sha256: str) -> None:
        if (self._start_authorization != _start_authorization_bytes(self, phase, generation_sha256)
                or self.mode != "exclusive"):
            _refuse()
        name = _start_authorization_name(self.channel)
        expected = self._start_authorization
        deadline = time.monotonic() + _START_CONSUMPTION_TIMEOUT_SECONDS
        while True:
            self._verify_lock(owner=True)
            descriptor = None
            try:
                descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC,
                                     dir_fd=self._parent_fd)
            except FileNotFoundError:
                self._start_authorization = None
                self._verify_lock(owner=True)
                return
            except Exception:
                _refuse()
            try:
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID or info.st_gid != _OWNER_GID
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink not in {0, 1}
                        or os.get_inheritable(descriptor) or os.pread(descriptor, 4097, 0) != expected):
                    _refuse()
                try:
                    named = os.stat(name, dir_fd=self._parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    # The fixed launcher consumed and unlinked the one-use grant
                    # after authenticating the exact owner and global lock.
                    self._start_authorization = None
                    self._verify_lock(owner=True)
                    return
                if (info.st_nlink != 1 or (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)):
                    _refuse()
            except Exception:
                _refuse()
            finally:
                try:
                    os.close(descriptor)
                except OSError:
                    _refuse()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _refuse()
            time.sleep(min(_START_CONSUMPTION_POLL_SECONDS, remaining))

    def revoke_service_start(self) -> None:
        """Remove only this operation's unused one-shot start permit."""
        if self._start_authorization is None:
            return
        if self.mode != "exclusive":
            _refuse()
        self._verify_lock(owner=True)
        name = _start_authorization_name(self.channel)
        descriptor = None
        try:
            try:
                descriptor = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC,
                                     dir_fd=self._parent_fd)
            except FileNotFoundError:
                self._start_authorization = None
                return
            info = os.fstat(descriptor)
            named = os.stat(name, dir_fd=self._parent_fd, follow_symlinks=False)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != _OWNER_UID or info.st_gid != _OWNER_GID
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                    or (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)
                    or os.get_inheritable(descriptor)
                    or os.pread(descriptor, 4097, 0) != self._start_authorization):
                _refuse()
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                _refuse()
            current = os.fstat(descriptor)
            named_after = os.stat(name, dir_fd=self._parent_fd, follow_symlinks=False)
            if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                    or (named_after.st_dev, named_after.st_ino) != (info.st_dev, info.st_ino)
                    or os.pread(descriptor, 4097, 0) != self._start_authorization):
                _refuse()
            os.unlink(name, dir_fd=self._parent_fd)
            os.fsync(self._parent_fd)
            try:
                os.stat(name, dir_fd=self._parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                self._start_authorization = None
                return
            _refuse()
        except Exception:
            _refuse()
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    _refuse()

    def _validate_receipt(self, receipt: object) -> dict[str, object]:
        fields = {
            "schema", "operation_id", "channel", "candidate_sha", "image_digest",
            "old_generation_sha256", "new_generation_sha256", "backup_manifest_sha256", "status",
        }
        gate_present = type(receipt) is dict and "prebackup_gate" in receipt
        refusal_present = type(receipt) is dict and "prepare_refusal" in receipt
        if (type(receipt) is not dict
                or set(receipt) - _FINAL_RECEIPT_FIELDS not in (
                    fields, fields | {"prebackup_gate"}, fields | {"prepare_refusal"})
                or not _final_check_is_valid(receipt.get("status"), receipt)
                or receipt["schema"] != _RECEIPT_SCHEMA
                or receipt["operation_id"] != self.operation_id
                or receipt["channel"] != self.channel
                or receipt["candidate_sha"] != self.candidate_sha
                or receipt["image_digest"] != self.image_digest
                or receipt["status"] not in _RECEIPT_STATUSES
                or not _receipt_generations(receipt["status"], receipt["old_generation_sha256"],
                                            receipt["new_generation_sha256"],
                                            receipt["backup_manifest_sha256"],
                                            prebackup_gate_present=gate_present,
                                            prebackup_gate=receipt.get("prebackup_gate"),
                                            prepare_refusal_present=refusal_present,
                                            prepare_refusal=receipt.get("prepare_refusal"))):
            _refuse()
        return dict(receipt)

    def _write_receipt(self, raw: bytes) -> None:
        _write_operation_receipt(cast(str, self.operation_id), raw)

    def complete(self, receipt: dict[str, object]) -> dict[str, object]:
        """Publish one operation-bound receipt before clearing the owner marker."""
        if self.mode != "exclusive" or self._completed or self._start_authorization is not None:
            _refuse()
        try:
            os.stat(_start_authorization_name(self.channel), dir_fd=self._parent_fd,
                    follow_symlinks=False)
        except FileNotFoundError:
            pass
        except Exception:
            _refuse()
        else:
            _refuse()
        selected = self._validate_receipt(receipt)
        if self.channel == "prod":
            self.require_prod_owner()
            selected["owner_sha256"] = _sha(_owner_bytes(self))
        self._verify_lock(owner=True)
        raw = (json.dumps(selected, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
        self._write_receipt(raw)
        # The durable owner marker remains as a receipt pointer. Future shared
        # callers proceed only after matching terminal evidence verifies; a
        # later exclusive transaction may replace it only under the same lock.
        self._verify_lock(owner=True)
        self._completed = True
        return selected

    def archive_prod_owner(self) -> None:
        if self.channel != "prod" or self.mode != "exclusive" or not self._completed:
            _refuse()
        self._verify_lock(owner=True)
        _archive_prod_owner(self._parent_fd, self._lock_fd, _owner_bytes(self))

    def close(self) -> None:
        if self._closed:
            _refuse()
        self._closed = True
        errors = False
        for descriptor in (self._lock_fd, self._global_fd, self._parent_fd):
            try:
                os.close(descriptor)
            except OSError:
                errors = True
        if errors:
            _refuse()


@contextmanager
def installation_admission(
    channel: str,
    *,
    mode: str,
    operation_id: str | None = None,
    candidate_sha: str | None = None,
    image_digest: str | None = None,
    bundle_name: str | None = None,
    caller_checkout: Path | None = None,
    image_pull: bool = False,
    cleanup: bool = False,
) -> Iterator[InstallationAdmission]:
    """Hold a caller reservation without adopting old state or authorizing a pull in PROD."""
    if (channel not in {"dev", "test", "prod"} or mode not in {"shared", "exclusive"}
            or (channel == "prod" and mode == "exclusive" and (
                image_pull or caller_checkout is None
                or getattr(sys, "_yggdrasil_bws_source_rpc_process", None) != os.getpid()))
            or type(cleanup) is not bool or (cleanup and mode != "shared")
            or type(image_pull) is not bool or (image_pull and mode != "exclusive")):
        _refuse()
    if mode == "exclusive":
        try:
            if (type(operation_id) is not str or str(UUID(operation_id)) != operation_id
                    or type(candidate_sha) is not str
                    or re.fullmatch(r"[0-9a-f]{40}", candidate_sha) is None
                    or type(image_digest) is not str
                    or re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest) is None
                    or type(bundle_name) is not str
                    or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", bundle_name) is None):
                _refuse()
        except Exception:
            _refuse()
    elif any(value is not None for value in (operation_id, candidate_sha, image_digest, bundle_name)):
        _refuse()

    if mode == "shared" and caller_checkout is not None:
        _refuse()
    caller_identity = (
        _fixed_caller_identity(channel) if caller_checkout is None else
        _candidate_checkout_caller_identity(channel, caller_checkout, cast(str, candidate_sha))
    ) if mode == "exclusive" else None
    prod_request = None
    approval_sha256 = host_sha256 = None
    if mode == "exclusive" and channel == "prod":
        if caller_identity is None:
            _refuse()
        prod_request = {"action": "source-installation", "channel": channel,
                        "operation_id": cast(str, operation_id), "candidate_sha": cast(str, candidate_sha),
                        "image_digest": cast(str, image_digest), "bundle_name": cast(str, bundle_name)}
        try:
            approval_sha256, host_sha256 = _authorize_prod_installation(
                prod_request, cast(str, caller_identity["launcher_sha256"]),
            )
        except Exception:
            _refuse()
    parent = global_fd = lock_fd = None
    lease = None
    admitted = False
    try:
        parent, parent_info = _open_runtime_directory(create=not cleanup)
        global_fd, global_info = _open_lock(parent, _GLOBAL_LOCK, create=not cleanup)
        operation = fcntl.LOCK_SH if mode == "shared" else fcntl.LOCK_EX
        # A PROD stop hook must still exclude ordinary readers after its idle
        # probe. Keep shared channel admission and never claim an install owner.
        global_operation = fcntl.LOCK_EX if cleanup and channel == "prod" else operation
        fcntl.flock(global_fd, global_operation | fcntl.LOCK_NB)
        if prod_request is not None:
            _require_prod_channel_idle(host_sha256)
        name = f"{channel}.source-installation.lock"
        lock_fd, lock_info = _open_lock(parent, name, create=not cleanup)
        fcntl.flock(lock_fd, operation | fcntl.LOCK_NB)
        lease = InstallationAdmission(
            channel, mode, operation_id, candidate_sha, image_digest, bundle_name,
            caller_identity, parent, global_fd, lock_fd, (parent_info.st_dev, parent_info.st_ino),
            (global_info.st_dev, global_info.st_ino), (lock_info.st_dev, lock_info.st_ino),
            _image_pull=image_pull, _approval_sha256=approval_sha256, _host_sha256=host_sha256,
        )
        parent = global_fd = lock_fd = None
        if mode == "shared":
            _require_terminal_channel_owners(lease._parent_fd)
            lease._verify_lock(owner=False)
        else:
            _require_terminal_channel_owners(lease._parent_fd)
            _require_unused_receipt_slot(cast(str, operation_id))
            if prod_request is not None:
                if caller_identity is None:
                    _refuse()
                launcher = cast(str, caller_identity["launcher_sha256"])
                approval, _, _, current_host = _prod_inputs(prod_request, launcher)
                if _launcher_sha256() != launcher or _sha(approval) != approval_sha256 or current_host != host_sha256:
                    _refuse()
                try:
                    os.stat(_start_authorization_name(channel), dir_fd=lease._parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    _refuse()
            current = os.pread(lease._lock_fd, 4097, 0)
            if len(current) > 4096:
                _refuse()
            if current:
                prior_owner = _owner_record(current, channel)
                prior_receipt = _terminal_receipt(prior_owner)
                if (prior_receipt["status"] not in _ADMISSION_TERMINAL_STATUSES
                        or prior_owner["operation_id"] == operation_id):
                    _refuse()
                os.ftruncate(lease._lock_fd, 0)
                os.fsync(lease._lock_fd)
                if os.pread(lease._lock_fd, 1, 0) != b"":
                    _refuse()
        if mode == "exclusive":
            if image_pull:
                from app.ops.pg_acceptance import IMAGE_REPOSITORY
                lease._verify_lock(owner=False)
                _require_exclusive_lock(lease._parent_fd, _GLOBAL_LOCK, lease._global_identity)
                _require_exclusive_lock(lease._parent_fd, name, lease._lock_identity)
                if lease.caller_identity is None:
                    _refuse()
                _verify_live_caller(lease.caller_identity)
                intent = (json.dumps({
                    "schema": "bws-source-image-intent.v1", "operation_id": operation_id,
                    "channel": channel, "candidate_sha": candidate_sha, "image_digest": image_digest,
                    "repository": IMAGE_REPOSITORY,
                }, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
                _publish_private_operation_record(lease._parent_fd,
                    f"bws-source-installation-{operation_id}.image-intent.json", intent)
                _require_exclusive_lock(lease._parent_fd, _GLOBAL_LOCK, lease._global_identity)
                _require_exclusive_lock(lease._parent_fd, name, lease._lock_identity)
            raw = _owner_bytes(lease)
            if image_pull or channel == "prod":
                _publish_source_owner(lease, name, raw)
            else:
                if os.lseek(lease._lock_fd, 0, os.SEEK_SET) != 0:
                    _refuse()
                if os.write(lease._lock_fd, raw) != len(raw):
                    _refuse()
                os.fsync(lease._lock_fd)
                lease._verify_lock(owner=True)
        admitted = True
        yield lease
        if mode == "exclusive" and not lease._completed:
            _refuse()
    except Exception:
        # Keep the existing PROD caller error contract (including the finite
        # reconcile-unknown refusal). Admission failures still fail closed.
        if admitted and channel == "prod":
            raise
        if lease is not None:
            try:
                lease.close()
            except Exception:
                pass
            parent = global_fd = lock_fd = None
        _refuse()
    finally:
        if lease is not None and not lease._closed:
            lease.close()
        else:
            for descriptor in (lock_fd, global_fd, parent):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass


@contextmanager
def shared_caller_reservation(channel: str, *, cleanup: bool = False) -> Iterator[None]:
    """Reserve ordinary BWS work. A stop hook must never create missing state."""
    with installation_admission(channel, mode="shared", cleanup=cleanup):
        yield
