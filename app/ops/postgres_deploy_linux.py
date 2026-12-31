"""Linux effects for BWS-04. The supervised server owns worker lifetime, not SSH.

All command output is captured and discarded unless it is a validated identifier,
status, or finite advisory deploy failure stage. The root-owned configuration and
Unix socket are operator-installed;
there is no credential-valued environment, command argument, or status response.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import itertools
import json
import logging
import os
from pathlib import Path
import pwd
import re
import selectors
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, BinaryIO, Callable, Iterator, Mapping, NoReturn, cast
from uuid import UUID, uuid4
from urllib.parse import urlencode, quote

from app.config.database import (
    DatabaseCredentialError,
    credential_free_database_fields,
    host_database_fields,
)
from app.ops.bws_secret_reader import BwsReaderConfig, BwsSecretReader
from app.ops import channel_boot
from app.ops.bws_source_image_cache import SourceImageCapacityUnavailable
from app.ops.host_secret_contract import (
    DATABASE_CONSUMERS,
    is_legacy_youtube_consumer_upgrade,
    youtube_runtime_consumers,
)
from app.ops.host_secret_controller import PreserveJournalBodyError
from app.ops.native_web_acceptance import NativeWebRefusal, WEB_PROFILE
from app.ops.postgres_deploy import (
    AuthorityCutover, DeployJournal, DeployPlan, DeployReceipt, DeployWorker, PostgresDeployError,
    TestRecoveryRequest,
    open_replaced_file, password_authenticate, vm_selected_values,
)

_ONE_SHOT_COMPOSE_SERVICES = frozenset({'instance-state-init', 'migrate'})
_CUTOVER_ENV = ('MVR01C_ROLLBACK_VAULT_BINDING_ID', 'MVR01C_ROLLBACK_VAULT_ROOT')
_DEPLOY_JOURNAL_SOCKET = '/run/systemd/journal/socket'
_UNKNOWN_DEPLOY_FENCE_PREDICATES = frozenset({
    'current_configuration_matches',
    'request_scope_is_allowed',
    'supplied_plan_is_valid',
    'host_pending_operation_matches_requested_id',
    'host_operation_is_sent_or_reconciled_unknown',
    'unknown_tombstone_matches_supplied_plan',
    'unknown_tombstone_is_valid',
    'original_plan_matches_retained_request',
    'operation_has_no_terminal_receipt',
    'worker_is_quiescent',
    'worker_thread_is_absent',
    'channel_lock_is_acquired',
    'channel_lock_identity_is_verifiable',
    'compose_and_owned_one_offs_are_quiescent',
    'durable_replay_fence_is_written',
    'channel_lock_is_retired',
    'native_rpc_returns_fence_evidence',
})
_IMAGE_CLEANUP_TIMEOUT_SECONDS = 60
_DEPLOY_FAILURE_STAGES = frozenset({
    'preflight', 'runtime_identity', 'model_access', 'migration_inventory',
    'migration_ack', 'runtime_prepare', 'pin_write', 'image_pull',
    'scalar_retirement', 'instance_prepare', 'migration_apply', 'source_projection', 'service_recreate',
    'scalar_runtime', 'embedding_configuration', 'health', 'version',
    'fleet_fitness', 'ui_smoke', 'capture_watch', 'remote_mcp_restore', 'receipt',
})
# Bounded step reasons for every stage other than source_projection (#6823). The
# instance-state producer names its own step (scripts/lib/instance_state_deployment.sh);
# the remote MCP fence/restore names its own failure, and so does a refused set of the
# target's Compose files (#7153). Anything else is command_failed.
_DEPLOY_STEP_FAILURE_REASONS = frozenset({
    'configuration', 'owner_inventory', 'instance_state_init', 'controller_identity',
    'deployment_begin', 'fence_config', 'fence_plan', 'writer_stop', 'db_session_fence',
    'writer_inventory', 'quiescence_delivery', 'deployment_prove', 'owner_inventory_recheck',
    'owner_proof_binding', 'principal_cutover', 'scalar_roll_forward', 'authority_cutover',
    'floor_record', 'settings_rebind_floor', 'background_cutover', 'deployment_finish',
    'remote_mcp_capture_failed', 'remote_mcp_retire_failed', 'remote_mcp_restore_failed',
    'compose_files_refused',
})


class UnknownDeployFenceRefused(PostgresDeployError, PreserveJournalBodyError):
    """A value-free, finite explanation for a refused unknown-outcome fence."""

    def __init__(self, missing_predicate: str) -> None:
        if (type(missing_predicate) is not str
            or missing_predicate not in _UNKNOWN_DEPLOY_FENCE_PREDICATES):
            missing_predicate = 'durable_replay_fence_is_written'
        self.missing_predicate = missing_predicate
        super().__init__()
_SOURCE_PROJECTION_FAILURE_REASONS = frozenset({
    'legacy_producer_policy_refused', 'legacy_source_refused', 'legacy_admission_refused',
    'legacy_identity_refused', 'legacy_race_refused', 'legacy_write_failed',
    'legacy_identity_persistence_refused', 'legacy_identity_mismatch_refused',
    'legacy_identity_ambiguous_refused', 'legacy_identity_producer_refused',
    'legacy_identity_canonical_refused',
    'legacy_candidate_refused', 'legacy_authority_refused', 'legacy_trust_refused',
    'legacy_origin_refused', 'legacy_payload_shape_refused', 'legacy_system_path_refused',
    'legacy_profile_refused', 'legacy_dependency_shape_refused',
    'legacy_retained_history_refused', 'legacy_relation_retention_refused',
    'vector_projection_failed', 'embedding_generation_failed', 'vector_index_write_failed',
    'source_preflight_failed', 'source_readiness_failed', 'source_command_failed',
    'source_summary_invalid', 'source_post_rebuild_failed', 'source_doctor_failed',
    'source_settings_failed', 'source_worker_failed', 'source_quiescence_failed',
    'source_writer_stop_failed', 'embedding_context_invalid',
    'embedding_identity_unavailable', 'embedding_identity_invalid',
    'embedding_service_unavailable', 'embedding_service_not_ready',
    'embedding_model_unavailable', 'embedding_model_not_ready', 'embedding_probe_failed',
    'embedding_guard_refused',
    'embedding_probe_client_failed', 'embedding_probe_identity_mismatch',
    'embedding_probe_generation_failed', 'embedding_probe_vector_invalid',
    'embedding_probe_cleanup_failed', 'embedding_probe_executor_busy',
    'source_worker_timeout', 'source_worker_terminated', 'source_worker_oom',
})
# The embedding identity/model gate runs before the native source gate drains
# application writers.  Those refusals prove only that the candidate is not
# admitted; they never authorize destructive TEST projection reset.  The
# post-drain projection failures remain eligible for the exact recovery path.
_TEST_RECOVERY_SOURCE_FAILURE_REASONS = _SOURCE_PROJECTION_FAILURE_REASONS - frozenset({
    'embedding_context_invalid', 'embedding_identity_unavailable', 'embedding_guard_refused',
    'embedding_identity_invalid', 'embedding_service_unavailable', 'embedding_service_not_ready',
    'embedding_model_unavailable', 'embedding_model_not_ready', 'embedding_probe_failed',
    'embedding_probe_client_failed', 'embedding_probe_identity_mismatch',
    'embedding_probe_generation_failed', 'embedding_probe_vector_invalid',
    'embedding_probe_cleanup_failed', 'embedding_probe_executor_busy',
})
_GUARD_FAILURE_CHECKPOINTS = frozenset({
    'config_runtime_file_binding', 'inherited_owner_fd_inode_flock',
    'active_journal_operation', 'selector_shape_capture_raw_migration',
    'selected_image_file_protocol', 'database_target_binding',
    'password_source_read', 'credential_free_database_input',
    'selected_bws_consumer_scope', 'password_equality',
    'authority_request_binding',
})


def _deploy_failure_stage(stderr: str) -> str:
    prefix = 'YGGDRASIL_DEPLOY_FAILURE_STAGE='
    markers = [line.removeprefix(prefix) for line in stderr.splitlines() if prefix in line]
    # Ambiguous, malformed, or injected markers never produce free text.
    if len(markers) == 1 and markers[0] in _DEPLOY_FAILURE_STAGES:
        return markers[0]
    return 'unknown'


def _emit_native_diagnostic(payload: bytes) -> None:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as journal:
            journal.setblocking(False)
            journal.sendto(payload, _DEPLOY_JOURNAL_SOCKET)
    except OSError:
        # Diagnostics are advisory; absence, refusal or queue pressure must not
        # delay recovery or replace the original deployment failure/authority.
        pass


def _deploy_failure_reason(stderr: str, stage: str) -> str:
    prefix = 'YGGDRASIL_DEPLOY_FAILURE_REASON='
    markers = [line.removeprefix(prefix) for line in stderr.splitlines() if prefix in line]
    if len(markers) != 1:
        return 'command_failed'
    if stage == 'source_projection':
        return markers[0] if markers[0] in _SOURCE_PROJECTION_FAILURE_REASONS else 'command_failed'
    if stage in _DEPLOY_FAILURE_STAGES and markers[0] in _DEPLOY_STEP_FAILURE_REASONS:
        return markers[0]
    return 'command_failed'


def record_source_terminal(channel: str, name: str, status: int) -> int:
    """Retain exact operation evidence before destructive one-shot cleanup."""
    from app.ops.native_source_bootstrap import (
        SOURCE_PROJECTION_FAILURE_CODES, quiesce_owned_container, source_terminal_reason,
    )
    inherited_worker_guard(channel)
    cfg = LinuxConfig.load(channel)
    operation = os.environ['BWS_DEPLOY_OPERATION_ID']
    revision = os.environ['BWS_DEPLOY_TARGET_REVISION']
    if type(status) is not int or not 0 <= status <= 255:
        raise PostgresDeployError()
    observed = False
    reason = source_terminal_reason(status)

    def retain(exit_status: int, oom: bool) -> None:
        nonlocal reason, observed
        # The supervisor's timeout/signal is authoritative even when Docker's
        # child acknowledged TERM with zero. OOM is admitted only from Docker.
        effective = status if status in {124, 130, 143} else exit_status or status
        reason = source_terminal_reason(effective, oom_killed=oom)
        if reason is not None:
            cfg.journal.record_source_failure(operation, revision, reason)
        observed = True

    if not quiesce_owned_container(channel, name, operation, revision, observe_terminal=retain):
        raise PostgresDeployError()
    if not observed:
        # No container was created (or it is already absent). Retain only the
        # supervised fixed status; absence alone is not proof of success.
        if status == 0:
            raise PostgresDeployError()
        retain(status, False)
    return SOURCE_PROJECTION_FAILURE_CODES[reason] if reason else 0


def _emit_deploy_failure(stage: str, reason: str = 'command_failed') -> None:
    # The service deliberately nulls both raw streams. Only these fixed fields
    # reach the existing native journal; no captured text or caller metadata does.
    if stage not in _DEPLOY_FAILURE_STAGES:
        stage = 'unknown'
    if stage == 'source_projection':
        if reason not in _SOURCE_PROJECTION_FAILURE_REASONS:
            reason = 'command_failed'
    elif stage == 'unknown' or reason not in _DEPLOY_STEP_FAILURE_REASONS:
        reason = 'command_failed'
    payload = (
        'PRIORITY=3\nSYSLOG_IDENTIFIER=yggdrasil-bws-deploy\n'
        f'MESSAGE=native deployment failure: stage={stage} class={reason}\n'
    ).encode('ascii')
    _emit_native_diagnostic(payload)


_DEPLOY_NOTICES = frozenset({'remote_mcp_restore_failed'})


def _emit_deploy_notice(stderr: str) -> None:
    """Journal one fixed notice of a deploy (#6823, #6879); never captured text."""
    prefix = 'YGGDRASIL_DEPLOY_NOTICE='
    markers = [line.removeprefix(prefix) for line in (stderr or '').splitlines() if prefix in line]
    if len(markers) != 1 or markers[0] not in _DEPLOY_NOTICES:
        return
    _emit_native_diagnostic((
        'PRIORITY=4\nSYSLOG_IDENTIFIER=yggdrasil-bws-deploy\n'
        f'MESSAGE=native deployment notice: class={markers[0]}\n'
    ).encode('ascii'))


def _retire_stale_consumer_handle(path: Path) -> None:
    """Remove a per-operation env handle left by an activation that never reached cleanup.

    Handles exist only between creation and the activation's ``finally`` unlink.
    The caller holds the exclusive channel lock, so no live activation can own
    one. A supervisor stopped mid-activation skips that ``finally`` and its
    ``ExecStopPost`` cleanup removes only the password file; without this, every
    later activation fails on ``O_EXCL`` before any deploy stage is recorded.
    Only a plain, single-link, root-owned file is retired; anything else refuses.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        raise PostgresDeployError()
    path.unlink()
    _emit_native_diagnostic(
        b'PRIORITY=4\nSYSLOG_IDENTIFIER=yggdrasil-bws-deploy\n'
        b'MESSAGE=stale consumer handle retired before activation\n'
    )


def _emit_pg_deadline() -> None:
    _emit_native_diagnostic(
        b'PRIORITY=3\nSYSLOG_IDENTIFIER=yggdrasil-bws-deploy\n'
        b'MESSAGE=native PG acceptance failure: reason=profile_deadline_exceeded\n'
    )


def _emit_pg_failures(report: dict[str, Any]) -> None:
    """Journal the bounded facts of one failed PG acceptance (#6829); never captured text."""
    from app.ops.acceptance_failures import journal_messages
    for message in journal_messages(report):
        _emit_native_diagnostic(
            b'PRIORITY=3\nSYSLOG_IDENTIFIER=yggdrasil-bws-deploy\nMESSAGE=' + message.encode('ascii') + b'\n')


def _guard_failure_checkpoint(value: object) -> str:
    if isinstance(value, str) and value in _GUARD_FAILURE_CHECKPOINTS:
        return value
    return 'unknown'


def _emit_guard_failure(checkpoint: object) -> None:
    # Only fixed checkpoint names reach the existing native journal. The guard
    # exception, traceback, locals, and caller inputs never enter this payload.
    safe_checkpoint = _guard_failure_checkpoint(checkpoint)
    payload = (
        'PRIORITY=3\nSYSLOG_IDENTIFIER=yggdrasil-bws-deploy\n'
        f'MESSAGE=native deployment failure: checkpoint={safe_checkpoint} class=guard_refused\n'
    ).encode('ascii')
    _emit_native_diagnostic(payload)


@contextmanager
def _guard_failure_boundary() -> Iterator[dict[str, str]]:
    checkpoint = {'name': 'config_runtime_file_binding'}
    try:
        yield checkpoint
    except Exception:
        _emit_guard_failure(checkpoint.get('name'))
        raise


def _helper_image_pull_failure(stdout: object, stderr: object) -> str:
    """Classify only complete public Docker/Compose shapes, never host causes.

    Captured child data stays private. Unknown lines (including private details),
    conflicting/duplicate errors, malformed text and oversized evidence refuse
    classification instead of searching for a suggestive substring.
    """
    if (type(stdout) is not str or type(stderr) is not str
        or len(stdout) + len(stderr) > 16384 or stdout or not stderr.isascii()):
        return 'unclassified'
    messages = {
        'unauthorized: authentication required': 'registry_unauthorized',
        'denied: requested access to the resource is denied': 'registry_denied',
        'manifest unknown: manifest unknown': 'registry_manifest_unknown',
        'toomanyrequests: too many requests': 'registry_rate_limited',
    }
    lines = stderr.removesuffix('\n').split('\n')
    prefix = 'Error response from daemon: '
    if not lines[-1].startswith(prefix):
        return 'unclassified'
    message = lines[-1].removeprefix(prefix)
    classification = messages.get(message)
    progress = [' api Pulling', ' api Error ' + message]
    if classification is None or lines[:-1] not in ([], progress[:1], progress[1:], progress):
        return 'unclassified'
    return classification


def _command(argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None,
             pass_fds: tuple[int, ...] = (), deploy_diagnostics: bool = False,
             timeout: int | None = None,
             retain_source_failure: Callable[[str], None] | None = None,
             retain_deploy_failure: Callable[[str, str], None] | None = None,
             retain_deploy_output: Callable[[list[str]], None] | None = None,
             input_text: str | None = None, helper_image_pull: bool = False) -> str:
    try:
        result = subprocess.run(argv, cwd=cwd, env=env, pass_fds=pass_fds, capture_output=True,
                                text=True, errors='replace' if deploy_diagnostics or helper_image_pull else 'strict',
                                check=False, timeout=timeout, input=input_text)
    except subprocess.TimeoutExpired:
        raise PostgresDeployError() from None
    if deploy_diagnostics:
        # Also on failure: a rolled-back deploy that left remote MCP down says so (#6879).
        _emit_deploy_notice(result.stderr)
    if result.returncode:
        if helper_image_pull:
            raise PostgresDeployError(image_pull_failure=_helper_image_pull_failure(result.stdout, result.stderr))
        if deploy_diagnostics:
            stage = _deploy_failure_stage(result.stderr)
            reason = _deploy_failure_reason(result.stderr, stage)
            _emit_deploy_failure(stage, reason)
            if retain_deploy_failure is not None:
                try:
                    retain_deploy_failure(stage, reason)
                except Exception:
                    # Advisory for this deploy. Without it, a later boot start
                    # treats the stage as unproven and stays down (#6784).
                    pass
            if retain_deploy_output is not None:
                try:
                    from app.ops.deploy_output_evidence import redacted_tail
                    retain_deploy_output(redacted_tail(result.stderr))
                except Exception:
                    # Evidence only (#6878): never replaces the failure itself.
                    pass
            from app.ops.native_source_bootstrap import SOURCE_PROJECTION_FAILURE_REASONS
            if retain_source_failure is not None and reason in SOURCE_PROJECTION_FAILURE_REASONS:
                retain_source_failure(reason)
        raise PostgresDeployError()
    return result.stdout


def _channel_values(path: Path, keys: set[str], *, syntax: str = "assignment") -> dict[str, str]:
    from scripts.compose_env import channel_selected_values

    try:
        return channel_selected_values(path.read_bytes().decode("utf-8"), keys, syntax=syntax)
    except (OSError, UnicodeError, ValueError, LookupError):
        raise PostgresDeployError() from None


def _runtime_values(path: Path, keys: set[str]) -> dict[str, str]:
    """Read generated runtime settings with the existing bounded decoder."""
    from scripts.compose_env import compose_env_value

    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeError):
        raise PostgresDeployError() from None
    for line in lines:
        match = re.match(r'^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$', line.strip())
        if match and match.group(1) in keys:
            key, raw = match.groups()
            if key in values:
                raise PostgresDeployError()
            values[key] = compose_env_value(raw)
    return values


def validate_database_inputs(environment: Any, paths: list[Path], *, channel_pin: bool = False) -> None:
    keys = {'DATABASE_URL', 'DB_DSN', 'POSTGRES_PASSWORD', 'PGPASSWORD',
            'PGPASSFILE', 'PGSERVICE', 'PGSERVICEFILE'}
    sources = [dict(environment)]
    for index, path in enumerate(paths):
        if path.exists():
            if channel_pin and index == 0:
                sources.append(_channel_values(path, keys))
            else:
                sources.append(_runtime_values(path, keys))
    for source in sources:
        for key in ('POSTGRES_PASSWORD', 'PGPASSWORD', 'PGPASSFILE', 'PGSERVICE', 'PGSERVICEFILE'):
            if source.get(key):
                raise PostgresDeployError()
        for key in ('DATABASE_URL', 'DB_DSN'):
            if source.get(key):
                credential_free_database_fields(source[key])


def _runtime_env_file_path(value: Any) -> Path:
    """Validate the configured BWS runtime env as an absolute regular file."""
    try:
        raw_path = os.fspath(value)
    except TypeError:
        raise PostgresDeployError() from None
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise PostgresDeployError()
    path = Path(raw_path)
    if not path.is_absolute():
        raise PostgresDeployError()
    descriptor = None
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise PostgresDeployError()
    except (OSError, ValueError):
        raise PostgresDeployError() from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return path


def database_input_files(cfg: LinuxConfig) -> list[Path]:
    from scripts.compose_env import validate_channel_pin

    pin = cfg.root / 'config/deploy' / (cfg.channel + '.env')
    previous_pin = cfg.root / 'config/deploy' / (cfg.channel + '.previous.env')
    # Native preparation can start the database before the shell deploy preflight.
    # Refuse the same protected declarations and rollback selectors at that boundary.
    try:
        for path in (pin, previous_pin):
            if path.is_symlink() or path.exists():
                if path.is_symlink() or not path.is_file():
                    raise ValueError('invalid channel pin source')
                validate_channel_pin(path.read_bytes().decode('utf-8'))
    except (OSError, UnicodeError, ValueError, LookupError):
        raise PostgresDeployError() from None
    configured_runtime = getattr(cfg, 'runtime_env_file', None)
    if configured_runtime is not None:
        return [pin, _runtime_env_file_path(configured_runtime)]
    runtime = './tmp-test/runtime.env' if cfg.channel == 'test' else './tmp/runtime.env'
    if pin.exists():
        runtime = _channel_values(pin, {'WATCHER_RUNTIME_ENV_FILE'}, syntax='plain').get('WATCHER_RUNTIME_ENV_FILE') or runtime
    path = Path(runtime)
    return [pin, path if path.is_absolute() else cfg.root / path]


def _validate_deploy_channel_settings(config: LinuxConfig, *, principal_cutover: bool) -> None:
    """Apply the shell's channel selections before native preparation has effects."""
    from app.config.activation_scope import validate_activation_scope

    pin = config.root / 'config/deploy' / (config.channel + '.env')
    values = _channel_values(pin, {'DEPLOY_ACTIVATION_SCOPE'}, syntax='plain-raw') if pin.exists() else {}
    if pin.exists():
        # Match the shell's literal selector reads before the worker can
        # materialize credentials or start PostgreSQL. Only the runtime
        # provider takes precedence over its channel value.
        runtime = database_input_files(config)[1]
        runtime_provider = b''
        if runtime.is_file():
            try:
                with runtime.open('rb') as stream:
                    runtime_provider = next(
                        (line[len(b'LLM_PROVIDER='):].removesuffix(b'\n')
                         for line in stream if line.startswith(b'LLM_PROVIDER=')),
                        b'',
                    )
            except OSError:
                raise PostgresDeployError() from None
        selectors = {'VAULT_HOST_ROOT', 'DEVUI_VM102_RECEIPT_HOST_DIR'}
        if not runtime_provider:
            selectors.add('LLM_PROVIDER')
        _channel_values(pin, selectors, syntax='plain-raw')
    if principal_cutover and pin.exists():
        values.update(_channel_values(pin, {'MVR03_PRINCIPAL_LOOPBACK_LISTENER'}, syntax='plain-raw'))
    if pin.exists():
        values.update(_channel_values(pin, {'DESIGN_HANDOFF_APP_LOCAL_SETTINGS'}))
    if config.channel == 'prod' and pin.exists():
        aliases = _channel_values(pin, {'YOUTUBE_RUNTIME_ENV_FILE_API', 'YOUTUBE_RUNTIME_ENV_FILE_WATCHER'}, syntax='assignment-raw')
        if any(value not in {'', '/dev/null'} for value in aliases.values()):
            raise PostgresDeployError()
    try:
        validate_activation_scope(values.get('DEPLOY_ACTIVATION_SCOPE', 'full'), config.channel)
    except ValueError:
        raise PostgresDeployError() from None
    canonical = '/app/tmp-test/agentic-pkm/app-local.md' if config.channel == 'test' else '/app/tmp/agentic-pkm/app-local.md'
    legacy = os.environ.get('DESIGN_HANDOFF_APP_LOCAL_SETTINGS', values.get('DESIGN_HANDOFF_APP_LOCAL_SETTINGS', ''))
    if (legacy or canonical) != canonical:
        raise PostgresDeployError()
    if 'DESIGN_HANDOFF_APP_LOCAL_SETTINGS' in values:
        # The shell retains its locale-dependent legacy value handling. Run
        # that same read-only preflight before native preparation has effects.
        _command(
            ['bash', '-c',
             'source "$1"; preflight_instance_state_deployment_legacy_settings "$2" "$3" logical',
             '_', str(config.root / 'scripts/lib/instance_state_deployment.sh'), config.channel, str(pin)],
            cwd=config.root, env={**os.environ, 'PYTHON': sys.executable},
        )
    if principal_cutover and values.get('MVR03_PRINCIPAL_LOOPBACK_LISTENER') not in {'0', '1'}:
        raise PostgresDeployError()


def effective_database_fields(config: LinuxConfig, environment: Any) -> dict[str, str]:
    """One alias/producer precedence for validation, authentication and Compose.

    Explicit process overrides precede the pin and generated runtime file; within
    each source DATABASE_URL precedes DB_DSN. Both aliases are validated first.
    """
    paths = database_input_files(config)
    validate_database_inputs(environment, paths, channel_pin=True)
    sources = [dict(environment)]
    for index, path in enumerate(paths):
        if not path.exists():
            sources.append({})
        elif index == 0:
            sources.append(_channel_values(path, {'DATABASE_URL', 'DB_DSN'}))
        else:
            sources.append(_runtime_values(path, {'DATABASE_URL', 'DB_DSN'}))
    explicit = next((source.get('DATABASE_URL') or source.get('DB_DSN')
                     for source in sources if source.get('DATABASE_URL') or source.get('DB_DSN')), None)
    fields = credential_free_database_fields(explicit) if explicit else {}
    fields.setdefault('user', 'app')
    # Only the no-override path owns the managed-db default. Explicit libpq
    # DSNs without a host must reach the host-probe refusal, never gain proof
    # for a silently substituted target. Empty hosts are preserved likewise.
    if explicit is None:
        fields.setdefault('host', 'db')
    fields.setdefault('port', '5432')
    fields.setdefault('dbname', {'dev': 'app_dev', 'test': 'app_test', 'prod': 'app'}[config.channel])
    return fields


def database_target(fields: dict[str, str]) -> str:
    return 'local' if fields.get('host') == 'db' and fields.get('port') == '5432' and not fields.get('hostaddr') else 'external'


def _database_url(fields: dict[str, str]) -> str:
    return 'postgresql+psycopg:///?' + urlencode(fields, quote_via=quote)


def require_file_protocol(root: Path, revision: str) -> None:
    import ast
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise PostgresDeployError()
    tree = ast.parse(_command(['git', '-C', str(root), 'show', revision + ':app/config/database.py']))
    if not any(isinstance(node, ast.Assign) and len(node.targets) == 1
               and isinstance(node.targets[0], ast.Name)
               and node.targets[0].id == 'DATABASE_FILE_CREDENTIAL_PROTOCOL'
               and isinstance(node.value, ast.Constant) and node.value.value == 1 for node in tree.body):
        raise PostgresDeployError()


def compose_selected_revision(pin: Path, environ: Mapping[str, str]) -> str:
    """Return the app image revision Compose will select for this invocation.

    Compose gives the caller environment precedence over the pin's env-file, so a
    caller ``APP_IMAGE_TAG`` (the migration token probe runs the candidate this way
    before the pin is written) is the image that runs. A set override must be one
    exact revision; without one the pin must carry exactly one tag.
    """
    if 'APP_IMAGE_TAG' in environ:
        revision = environ['APP_IMAGE_TAG']
        if not re.fullmatch(r'[0-9a-f]{40}', revision):
            raise PostgresDeployError()
        return revision
    revision = _channel_values(pin, {'APP_IMAGE_TAG'}, syntax='plain').get('APP_IMAGE_TAG', '')
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise PostgresDeployError()
    return revision


def inherited_worker_guard(channel: str, compose_command: str | None = None) -> None:
    import fcntl
    with _guard_failure_boundary() as checkpoint:
        checkpoint['name'] = 'config_runtime_file_binding'
        cfg = LinuxConfig.load(channel)
        runtime_env_file = _runtime_env_file_path(cfg.runtime_env_file)
        if os.environ.get('BWS_DEPLOY_RUNTIME_ENV_FILE') != str(runtime_env_file):
            raise PostgresDeployError()
        checkpoint['name'] = 'inherited_owner_fd_inode_flock'
        descriptor = int(os.environ['BWS_DEPLOY_LOCK_FD'])
        expected = cfg.root / 'config/deploy' / (channel + '.env.lock') / 'bws-owner'
        info, held = expected.lstat(), os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or (held.st_dev, held.st_ino) != (info.st_dev, info.st_ino):
            raise PostgresDeployError()
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checkpoint['name'] = 'active_journal_operation'
        receipt = cfg.journal.read()
        if receipt is None or receipt.stage != 'activating' or receipt.operation_id != os.environ.get('BWS_DEPLOY_OPERATION_ID'):
            raise PostgresDeployError()
        checkpoint['name'] = 'authority_request_binding'
        current_request = cfg.journal._bound_request(None)
        if current_request.get('operation_id') != receipt.operation_id:
            raise PostgresDeployError()
        bound_plan = cfg.journal.bound_plan(receipt.operation_id)
        if os.environ.get('BWS_DEPLOY_ACTIVATION_SCOPE', 'full') != bound_plan.activation_scope:
            raise PostgresDeployError()
        if os.environ.get('DEPLOY_ACTIVATION_SCOPE', 'full') != bound_plan.activation_scope:
            raise PostgresDeployError()
        expected_principal = '1' if bound_plan.principal_cutover else None
        if os.environ.get('MVR03_PRINCIPAL_CUTOVER') != expected_principal:
            raise PostgresDeployError()
        cutover = bound_plan.authority_cutover
        expected_cutover = (cutover.binding_id, cutover.root) if cutover else ('', '')
        if tuple(os.environ.get(key, '') for key in _CUTOVER_ENV) != expected_cutover:
            raise PostgresDeployError()
        if cutover and os.environ.get('INSTANCE_OWNERSHIP_HOST_STATE_DIR') != cutover.ownership_root:
            raise PostgresDeployError()
        if cutover:
            require_cutover_target_config(cfg, cutover)
        checkpoint['name'] = 'selector_shape_capture_raw_migration'
        expected_capture = os.environ.get('BWS_EXPECTED_CAPTURE_WATCH_CONFIGURED')
        expected_migration = os.environ.get('BWS_EXPECTED_RAW_MIGRATION_PENDING')
        target_revision = os.environ.get('BWS_DEPLOY_TARGET_REVISION', '')
        if (expected_capture not in {'0', '1'} or expected_migration not in {'0', '1'}
            or not re.fullmatch(r'[0-9a-f]{40}', target_revision)):
            raise PostgresDeployError()
        if (cutover or bound_plan.principal_cutover or bound_plan.activation_scope != 'full') and target_revision != bound_plan.revision:
            raise PostgresDeployError()
        # The worker selected these consumers before any deployment mutation. Check
        # capture config again for every Compose call. Before the shell runs its
        # migration gate, independently derive HAR-02 from the current pin/marker;
        # afterward, require the shell's gate result to match the immutable choice.
        if _capture_watch_configured(cfg) != (expected_capture == '1'):
            raise PostgresDeployError()
        actual_capture = os.environ.get('DEPLOY_CAPTURE_WATCH_CONFIGURED')
        if actual_capture is not None and actual_capture != expected_capture:
            raise PostgresDeployError()
        actual_migration = os.environ.get('DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING')
        if actual_migration is None:
            migration_pending = _raw_representation_migration_pending(cfg, target_revision)
        elif actual_migration in {'0', '1'}:
            migration_pending = actual_migration == '1'
        else:
            raise PostgresDeployError()
        if migration_pending != (expected_migration == '1'):
            raise PostgresDeployError()
        if compose_command in {'up', 'run', 'start', 'restart'}:
            checkpoint['name'] = 'selected_image_file_protocol'
            # Automatic rollback may restore an older pin. It cannot recreate clients
            # from a legacy image that bypasses the file-aware resolver.
            pin = cfg.root / 'config/deploy' / (channel + '.env')
            require_file_protocol(cfg.root, compose_selected_revision(pin, os.environ))
        checkpoint['name'] = 'database_target_binding'
        target = database_target(effective_database_fields(cfg, os.environ))
        if os.environ.get('BWS_DATABASE_TARGET') != target or (target == 'external' and os.environ.get('COMPOSE_PROFILES')):
            raise PostgresDeployError()
        checkpoint['name'] = 'password_source_read'
        PasswordSource(cfg).verify()
        checkpoint['name'] = 'credential_free_database_input'
        validate_database_inputs(os.environ, database_input_files(cfg), channel_pin=True)
        checkpoint['name'] = 'selected_bws_consumer_scope'
        # Recheck the same selected scope before every Compose call, including
        # calls made by the preserved migration/pin/rollback machinery.
        # Recheck the exact consumer set authenticated by the bound request.
        # Historical terminal plans predating YouTube remain readable and
        # supersedable; they must not be silently upgraded or made to resolve
        # a new secret group during readback.
        consumers = list(bound_plan.consumers)
        if expected_capture == '1':
            consumers.append('heimdal-capture-watch')
        if expected_migration == '1':
            consumers.append('heimdal-raw-migrate')
        plan = DeployPlan(channel, target_revision, tuple(DATABASE_CONSUMERS.values()), tuple(consumers))
        values = vm_selected_values(plan, cfg.reader())
        checkpoint['name'] = 'password_equality'
        if values['postgres-db']['postgres.password'].encode() != cfg.password_file.read_bytes():
            raise PostgresDeployError()


def _private_json(path: Path) -> dict[str, Any]:
    descriptor, info = open_replaced_file(path)
    with os.fdopen(descriptor, 'r') as stream:
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size > 65536):
            raise PostgresDeployError()
        result = json.load(stream)
        if not isinstance(result, dict):
            raise PostgresDeployError()
        return result


def _source_absence_binding(source_request: dict[str, Any] | None) -> dict[str, Any]:
    """Closed optional extension of the existing source absence protocol."""
    if source_request is None:
        return {}
    if not isinstance(source_request, dict):
        raise PostgresDeployError()
    kind = source_request.get('source_kind')
    if kind not in {'source-diagnostic', 'source-persistence'}:
        raise PostgresDeployError()
    fields = {'source_kind', 'source_mode', 'revision', 'image_digest', 'authority_cutover'}
    if kind == 'source-persistence':
        fields.add('producer_kind')
    if (set(source_request) != fields or source_request['source_mode'] != 'current-state'
        or (kind == 'source-persistence' and source_request['producer_kind'] != 'registry')
        or not isinstance(source_request['revision'], str)
        or re.fullmatch(r'[0-9a-f]{40}', source_request['revision']) is None
        or not isinstance(source_request['image_digest'], str)
        or re.fullmatch(r'sha256:[0-9a-f]{64}', source_request['image_digest']) is None):
        raise PostgresDeployError()
    AuthorityCutover(**source_request['authority_cutover']).validate()
    return json.loads(json.dumps(source_request))


def _source_absence_retirement(operation_id: str, channel: str, binding: dict[str, Any]) -> dict[str, Any]:
    return {'contract': 'native-source-identity-absence.v1', 'operation_id': operation_id,
            'channel': channel, 'source_request': binding}


def source_identity_request_fingerprint(source_request: dict[str, Any] | None) -> str:
    binding = _source_absence_binding(source_request)
    if not binding:
        raise PostgresDeployError()
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


def _source_absence_proof_binding(retirement: dict[str, Any]) -> dict[str, Any]:
    binding = retirement['source_request']
    return {key: binding[key] for key in ('source_kind', 'source_mode', 'producer_kind') if key in binding} | {
        'native_attempt_retired': True,
        'request_fingerprint': source_identity_request_fingerprint(binding),
    }


def _atomic_private_json(path: Path, payload: dict[str, Any]) -> None:
    """Write one root-private durable JSON receipt with atomic replacement."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp-" + uuid4().hex)
    descriptor = None
    try:
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
        )
        raw = (json.dumps(payload, sort_keys=True) + "\n").encode()
        if os.write(descriptor, raw) != len(raw):
            raise PostgresDeployError()
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def _private_recovery_json(path: Path, runtime_uid: int) -> dict[str, Any]:
    """Read a recovery checkpoint across the root-to-runtime ownership handoff."""
    descriptor, info = open_replaced_file(path)
    with os.fdopen(descriptor, 'r') as stream:
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, runtime_uid}
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size > 65536):
            raise PostgresDeployError()
        result = json.load(stream)
        if not isinstance(result, dict):
            raise PostgresDeployError()
        return result


def _root_directory(path: Path) -> None:
    if not path.is_absolute():
        raise PostgresDeployError()
    for parent in reversed((path, *path.parents)):
        if parent.is_symlink():
            raise PostgresDeployError()
        if not parent.exists():
            parent.mkdir(mode=0o700)
        if parent.stat().st_uid != 0:
            raise PostgresDeployError()
    if stat.S_IMODE(path.stat().st_mode) != 0o700:
        raise PostgresDeployError()


@dataclass(frozen=True)
class LinuxConfig:
    channel: str
    root: Path
    data_directory: Path
    uid: int
    gid: int
    organization_id: str
    project_id: str
    runtime_env_file: Path | None = None

    @classmethod
    def load(cls, channel: str, *, require_runtime_env: bool = True) -> LinuxConfig:
        if channel not in {'dev', 'test', 'prod'}:
            raise PostgresDeployError()
        data = _private_json(Path('/etc/yggdrasil/bws-deploy') / (channel + '.json'))
        base_keys = {'root', 'data_directory', 'uid', 'gid', 'organization_id', 'project_id'}
        runtime_env_key = 'runtime_env_file'
        data_keys = frozenset(data)
        if data_keys not in {frozenset(base_keys), frozenset((*base_keys, runtime_env_key))}:
            raise PostgresDeployError()
        if require_runtime_env and runtime_env_key not in data:
            raise PostgresDeployError()
        runtime_env_file = None
        if require_runtime_env:
            runtime_env_file = _runtime_env_file_path(data[runtime_env_key])
        cfg = cls(
            channel,
            Path(data['root']),
            Path(data['data_directory']),
            data['uid'],
            data['gid'],
            data['organization_id'],
            data['project_id'],
            runtime_env_file,
        )
        if (not cfg.root.is_absolute() or not cfg.data_directory.is_absolute()
            or cfg.root.is_symlink() or cfg.data_directory.is_symlink()
            or type(cfg.uid) is not int or type(cfg.gid) is not int or min(cfg.uid, cfg.gid) < 1
            or str(UUID(cfg.organization_id)) != cfg.organization_id or str(UUID(cfg.project_id)) != cfg.project_id):
            raise PostgresDeployError()
        return cfg

    @property
    def source_directory(self) -> Path:
        return Path('/run/yggdrasil/postgres') / self.channel

    @property
    def password_file(self) -> Path:
        return self.source_directory / 'password'

    @property
    def socket_path(self) -> Path:
        return Path('/run/yggdrasil/bws-deploy') / (self.channel + '.sock')

    @property
    def journal(self) -> DeployJournal:
        return DeployJournal(Path('/var/lib/yggdrasil/bws-deploy'), self.channel)

    def reader(self) -> BwsSecretReader:
        return BwsSecretReader(BwsReaderConfig.from_environment({
            **os.environ, 'BWS_READER_PROJECT': 'prod' if self.channel == 'prod' else 'non-prod',
            'BWS_ORGANIZATION_ID': self.organization_id, 'BWS_PROJECT_ID': self.project_id,
        }))


@dataclass(frozen=True)
class SourceIdentityRuntimeSnapshot:
    """Private installed authority plus the exact child inputs it permits."""

    installed_fingerprint: str
    execution_fingerprint: str
    running_writers: tuple[str, ...]
    existing_writers: tuple[str, ...]
    container_root: str
    vault_overlay: str
    child_environment: tuple[tuple[str, str], ...]
    unset_environment: tuple[str, ...] = ()
    observed_installed_fingerprint: str | None = None
    legacy_installed_fingerprints: frozenset[str] = frozenset()
    census_fingerprint: str = ''
    retained_state_fingerprint: str = ''
    # Private observation only; ordinary deployments need not export the host
    # interpolation selector into their installed container environment.
    host_root: str | None = None
    # Private source-installation evidence. The ordinary execution digest
    # remains unchanged, including both Compose hashes.
    installation_context_sha256: str = ''
    installation_compose: tuple[tuple[str, str], ...] = ()
    # (execution context, census) that the planned Compose files would give.
    planned_installation: tuple[str, ...] = ()


_MAX_LEGACY_MOUNT_ORDER_CANDIDATES = 4096


def _installed_payload_fingerprint(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
    ).hexdigest()


def _canonical_mount_records(mounts: object) -> list[dict[str, Any]]:
    """Canonicalize only the order of complete Docker mount records."""
    if not isinstance(mounts, list) or any(not isinstance(item, dict) for item in mounts):
        raise PostgresDeployError()
    for item in mounts:
        if (
            any(not isinstance(key, str) for key in item)
            or item.get('Type') not in {'bind', 'volume'}
            or not isinstance(item.get('Source'), str)
            or not item['Source']
            or not isinstance(item.get('Destination'), str)
            or not item['Destination'].startswith('/')
            or not isinstance(item.get('Mode'), str)
            or not isinstance(item.get('RW'), bool)
            or not isinstance(item.get('Propagation'), str)
            or (
                item['Type'] == 'volume'
                and (
                    not isinstance(item.get('Name'), str)
                    or not item['Name']
                    or not isinstance(item.get('Driver'), str)
                    or not item['Driver']
                )
            )
        ):
            raise PostgresDeployError()
    encoded = [
        json.dumps(item, sort_keys=True, separators=(',', ':'))
        for item in mounts
    ]
    if len(set(encoded)) != len(encoded):
        raise PostgresDeployError()
    return [item for _encoded, item in sorted(zip(encoded, mounts), key=lambda row: row[0])]


def _legacy_mount_order_fingerprints(
    snapshots: dict[str, dict[str, Any]],
    *,
    container_root: str,
    vault_overlay: str,
) -> frozenset[str]:
    """Enumerate one bounded legacy order space without changing any record."""
    services = sorted(snapshots)
    observed_mounts: list[list[dict[str, Any]]] = []
    combinations = 1
    for service in services:
        mounts = snapshots[service].get('mounts')
        if not isinstance(mounts, list):
            raise PostgresDeployError()
        _canonical_mount_records(mounts)
        observed = list(mounts)
        combinations *= max(1, len(observed))
        if combinations > _MAX_LEGACY_MOUNT_ORDER_CANDIDATES:
            return frozenset()
        observed_mounts.append(observed)
    mount_orders = [
        tuple(
            tuple(observed[offset:] + observed[:offset])
            for offset in range(len(observed) or 1)
        )
        for observed in observed_mounts
    ]
    fingerprints: set[str] = set()
    for ordered_mounts in itertools.product(*mount_orders):
        candidate = {
            service: {**snapshots[service], 'mounts': list(mounts)}
            for service, mounts in zip(services, ordered_mounts)
        }
        fingerprints.add(_installed_payload_fingerprint({
            'containers': candidate,
            'container_root': container_root,
            'vault_overlay': vault_overlay,
        }))
    return frozenset(fingerprints)


def _installed_fingerprint_matches(
    snapshot: SourceIdentityRuntimeSnapshot, retained: str,
) -> bool:
    return (
        retained == snapshot.installed_fingerprint
        or retained == snapshot.observed_installed_fingerprint
        or retained in snapshot.legacy_installed_fingerprints
    )


def _legacy_mount_cleanup_allowed(
    receipt: dict[str, Any] | None,
    *,
    producer_exists: bool,
    owns_lock: bool,
) -> bool:
    """Fence legacy mount-order compatibility to retained failed cleanup."""
    return bool(
        receipt is not None
        and receipt.get('terminal_state') == 'failed'
        and receipt.get('eligible') is False
        and not producer_exists
        and owns_lock
    )


_SOURCE_HELPER_IMAGE_OWNED_ENV = frozenset({'VCS_REF', 'BUILT_AT'})
_SOURCE_REQUIRED_ASSIGNED_ENV = frozenset({
    'LLM_PROVIDER', 'EMBED_PROVIDER', 'EMBED_MODEL', 'STORE_BACKEND',
    'PKM_ENVIRONMENT', 'VAULT_ROOT', 'WATCHER_VAULT_PATH',
})


def _installed_container_environment(
    entries: object,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Normalize Docker's installed env while preserving semantic unsets.

    Docker records an unset as a bare ``NAME`` and an explicit empty value as
    ``NAME=``. Bare optional names are therefore omitted from the child
    environment; they never acquire values from the host, Compose defaults, or
    the candidate image. Duplicate names remain ambiguous across both forms.
    """
    if not isinstance(entries, list):
        raise PostgresDeployError()
    parsed: dict[str, str] = {}
    seen: set[str] = set()
    unset: set[str] = set()
    for entry in entries:
        if not isinstance(entry, str) or '\x00' in entry:
            raise PostgresDeployError()
        key, separator, value = entry.partition('=')
        if (
            re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) is None
            or key in seen
            or key == 'BWS_ACCESS_TOKEN'
            or (not separator and key in _SOURCE_REQUIRED_ASSIGNED_ENV)
        ):
            raise PostgresDeployError()
        seen.add(key)
        if separator:
            parsed[key] = value
        elif key not in _SOURCE_HELPER_IMAGE_OWNED_ENV:
            unset.add(key)
    return parsed, tuple(sorted(unset))


def _source_identity_execution_payload(
    *, files: list[tuple[str, str]],
    child_environment: tuple[tuple[str, str], ...],
    resolved_environment: dict[str, str],
    container_root: str,
    vault_overlay: str,
    unset_environment: tuple[str, ...],
) -> dict[str, Any]:
    """Keep the pre-unset fingerprint shape for previously admitted requests."""
    payload: dict[str, Any] = {
        'files': files,
        'child_environment': list(child_environment),
        'resolved_service_environment': sorted(resolved_environment.items()),
        'container_root': container_root,
        'vault_overlay': vault_overlay,
    }
    if unset_environment:
        payload['unset_environment'] = list(unset_environment)
    return payload


def _closed_source_helper_environment(
    installed: dict[str, str], resolved_service: dict[str, str],
) -> tuple[tuple[str, str], ...]:
    """Return installed authority without replacing helper image identity.

    Every resolved service value must equal the accepted installed API
    container.  This closes env-file and interpolation inputs which were absent
    when that container was created.  The candidate's baked revision/build
    values are the one deliberate difference: they must come from the
    separately authenticated helper image so real bootstrap preflight can bind
    to the reviewed helper revision.
    """
    if _SOURCE_HELPER_IMAGE_OWNED_ENV & resolved_service.keys():
        raise PostgresDeployError()
    for key, value in resolved_service.items():
        if key in {'DATABASE_URL', 'DB_DSN'}:
            if key not in installed:
                raise PostgresDeployError()
            try:
                installed_fields = credential_free_database_fields(installed[key])
                resolved_fields = credential_free_database_fields(value)
            except DatabaseCredentialError:
                raise PostgresDeployError() from None
            if installed_fields != resolved_fields:
                raise PostgresDeployError()
        elif installed.get(key) != value:
            raise PostgresDeployError()
    return tuple(sorted(
        (key, value)
        for key, value in installed.items()
        if key not in _SOURCE_HELPER_IMAGE_OWNED_ENV
    ))


_PROJECT_ENVIRONMENT_PRESENCE_EXTENSION = (
    'x-pkm-source-project-environment-presence'
)
_PROJECT_ENVIRONMENT_PRESENT = 'present'


def _reject_duplicate_project_environment_keys(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for key, value in pairs:
        if key in values:
            raise PostgresDeployError()
        values[key] = value
    return values


def _compose_project_environment_probe(keys: tuple[str, ...]) -> str:
    """Build a value-free Compose interpolation probe for exact environment names."""
    if (
        not keys
        or any(
            not isinstance(key, str)
            or re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) is None
            for key in keys
        )
        or len(set(keys)) != len(keys)
    ):
        raise PostgresDeployError()
    return json.dumps({
        'services': {},
        _PROJECT_ENVIRONMENT_PRESENCE_EXTENSION: {
            key: '${' + key + '+' + _PROJECT_ENVIRONMENT_PRESENT + '}'
            for key in sorted(keys)
        },
    }, sort_keys=True, separators=(',', ':'))


def _compose_project_environment_keys(
    rendered: str, expected_keys: tuple[str, ...],
) -> frozenset[str]:
    """Read only exact presence sentinels from Compose's evaluated JSON probe."""
    try:
        payload = json.loads(
            rendered,
            object_pairs_hook=_reject_duplicate_project_environment_keys,
        )
        values = payload[_PROJECT_ENVIRONMENT_PRESENCE_EXTENSION]
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise PostgresDeployError() from None
    if (
        not isinstance(payload, dict)
        or not isinstance(values, dict)
        or not expected_keys
        or any(
            not isinstance(key, str)
            or re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) is None
            for key in expected_keys
        )
        or len(set(expected_keys)) != len(expected_keys)
        or set(values) != set(expected_keys)
        or any(
            not isinstance(value, str)
            or value not in {'', _PROJECT_ENVIRONMENT_PRESENT}
            for value in values.values()
        )
    ):
        raise PostgresDeployError()
    return frozenset(
        key for key, value in values.items()
        if value == _PROJECT_ENVIRONMENT_PRESENT
    )


def _runtime_user_ownership_state_dir(runtime_uid: int, xdg_state_home: str | None = None) -> Path:
    """Return the canonical host-global state default for the Compose user.

    The root BWS supervisor cannot use its own HOME for state owned by the
    non-root Compose identity, so it derives that path from the runtime UID.
    Non-root callers keep their own HOME default. An explicitly configured XDG
    state root takes precedence for either caller.
    """
    if xdg_state_home:
        return Path(xdg_state_home) / 'agentic-pkm' / 'instance-ownership'
    if type(runtime_uid) is not int or runtime_uid < 0:
        raise PostgresDeployError()
    if os.geteuid() == 0:
        try:
            home = Path(pwd.getpwuid(runtime_uid).pw_dir)
        except (KeyError, OSError):
            raise PostgresDeployError() from None
    else:
        home = Path(os.environ.get('HOME', ''))
    if not home.is_absolute() or home == Path('/'):
        raise PostgresDeployError()
    return home / '.local' / 'state' / 'agentic-pkm' / 'instance-ownership'


def _base_deploy_consumers(channel: str) -> frozenset[str]:
    del channel
    return frozenset((*DATABASE_CONSUMERS, 'heimdal-api-ingress'))


def _full_deploy_consumers(channel: str) -> frozenset[str]:
    return _base_deploy_consumers(channel) | set(youtube_runtime_consumers(channel))


def _compatible_retained_plan(
    retained: tuple[dict[str, Any], object] | None,
    requested: DeployPlan,
    bootstrap: bool,
) -> DeployPlan | None:
    """Return an authenticated pre-YouTube plan for read-only recovery."""
    if retained is None or not isinstance(retained[1], DeployPlan):
        return None
    historical = retained[1]
    if historical == requested:
        return None
    if retained[0].get('bootstrap') is not bootstrap:
        return None
    return _historical_consumer_profile(historical, requested)


def _historical_consumer_profile(historical: DeployPlan, requested: DeployPlan) -> DeployPlan | None:
    """Check the same consumer-only transition on the VM and on host readback."""
    # A retained legacy profile is read-only evidence. It can never be
    # adopted as the current requested plan for reconciliation or cleanup;
    # doing so would turn an old terminal ID into a new acceptance path.
    if historical.verification_profile is not None:
        return None
    if (not is_legacy_youtube_consumer_upgrade(
            requested.channel, historical.consumers, requested.consumers
        )
        or any(
            getattr(historical, field) != getattr(requested, field)
            for field in (
                'channel', 'revision', 'services', 'ack_forward_only', 'image_digest',
                'automatic', 'authority_cutover', 'promotion_plan',
                'principal_cutover', 'activation_scope',
            )
        )):
        return None
    return historical


def _compose_env_value(value: str) -> str:
    """Validate the bounded unquoted env-file grammar used by Compose."""
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 512
        or any(
            not char.isprintable()
            or char.isspace()
            or char in {'\x00', '\r', '\n', "'", '"', '\\', '$', '#', '`'}
            for char in value
        )
    ):
        raise PostgresDeployError()
    return value


def _is_authenticated_historical_terminal_plan(
    effects: "LinuxEffects", plan: DeployPlan,
) -> bool:
    """Return true only for an exact retained terminal pre-YouTube request."""
    operation_id = effects.operation_id
    if not operation_id:
        return False
    try:
        request = effects.config.journal.operation_request(operation_id)
        receipt = effects.config.journal.operation_receipt(operation_id)
    except Exception:
        return False
    return bool(
        receipt is not None
        and receipt.terminal_result in {"committed", "aborted", "failed"}
        and request is not None
        and isinstance(request[1], DeployPlan)
        and request[1] == plan
        and set(plan.consumers) == _base_deploy_consumers(plan.channel)
    )


def require_existing_authority_binding(data: dict[str, Any]) -> None:
    """Runtime-UID read-only proof; never restore, initialize or select a vault."""
    from app.instance.runtime import require_existing_authority_cutover_ready

    selected = AuthorityCutover(**data['selection'])
    selected.validate()
    require_existing_authority_cutover_ready(
        channel_id=data['channel'],
        registry_path=Path(data['registry_path']),
        host_global_root=Path(selected.ownership_root),
        vault_binding_id=selected.binding_id,
        vault_root=Path(selected.root),
    )


def require_cutover_target_config(config: LinuxConfig, selected: AuthorityCutover) -> None:
    """Match the shell's pin-before-runtime selected source, without selecting it."""
    keys = {'VAULT_HOST_ROOT', 'VAULT_ROOT', 'VAULT_ROOT_' + config.channel.upper(),
            'WATCHER_VAULT_PATH', 'INSTANCE_OWNERSHIP_HOST_STATE_DIR'}
    from scripts.compose_env import compose_env_value

    pin, runtime = database_input_files(config)
    runtime_values: dict[str, str] = {}
    try:
        lines = runtime.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeError):
        raise PostgresDeployError() from None
    for line in lines:
        key, separator, value = line.partition('=')
        if separator and key in keys:
            if key in runtime_values:
                raise PostgresDeployError()
            runtime_values[key] = compose_env_value(value)
    sources = [_channel_values(pin, keys, syntax='plain'), runtime_values]
    root = sources[0].get('VAULT_HOST_ROOT') or sources[1].get('VAULT_HOST_ROOT')
    if root != selected.root:
        raise PostgresDeployError()
    for values in sources:
        if any(value and value not in {selected.root, '/app/vault'} for key, value in values.items()
               if key in {'VAULT_ROOT', 'VAULT_ROOT_' + config.channel.upper(), 'WATCHER_VAULT_PATH'}):
            raise PostgresDeployError()
        owner = values.get('INSTANCE_OWNERSHIP_HOST_STATE_DIR')
        if owner and owner != selected.ownership_root:
            raise PostgresDeployError()


def _git_bytes(root: Path, *args: str) -> bytes:
    result = subprocess.run(['git', '-C', str(root), *args], capture_output=True, check=False)
    if result.returncode:
        raise PostgresDeployError()
    return result.stdout


def _capture_watch_configured(config: LinuxConfig) -> bool:
    """Mirror deploy_channel.sh's fail-closed runtime-file selection."""
    from scripts.compose_env import compose_env_value

    runtime_path = database_input_files(config)[1]
    try:
        runtime_path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        raise PostgresDeployError() from None
    if not runtime_path.is_file() or not os.access(runtime_path, os.R_OK):
        raise PostgresDeployError()
    try:
        lines = runtime_path.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeError):
        raise PostgresDeployError() from None
    values = [line[len('HEIMDAL_CAPTURE_WATCH_DIR='):]
              for line in lines if line.startswith('HEIMDAL_CAPTURE_WATCH_DIR=')]
    if len(values) > 1:
        raise PostgresDeployError()
    return bool(values and compose_env_value(values[0]).strip())


def _pin_value(config: LinuxConfig, key: str) -> str:
    pin = config.root / 'config/deploy' / (config.channel + '.env')
    return _channel_values(pin, {key}, syntax='image-tag' if key == 'APP_IMAGE_TAG' else 'plain-line').get(key, '') if pin.exists() else ''


def _migration_baseline(config: LinuxConfig, target_revision: str, *, automatic: bool = False) -> str:
    """Use the deploy script's pending marker or current pin as migration base."""
    pending = config.root / 'config/deploy' / (config.channel + '.migration-pending.env')
    try:
        info = pending.lstat()
        if not stat.S_ISREG(info.st_mode) or pending.is_symlink():
            raise PostgresDeployError()
    except FileNotFoundError:
        current = _pin_value(config, 'APP_IMAGE_TAG')
        return current
    except OSError:
        raise PostgresDeployError() from None
    try:
        lines = pending.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeError):
        raise PostgresDeployError() from None
    fields: dict[str, str] = {}
    for line in lines:
        if '=' not in line:
            raise PostgresDeployError()
        key, value = line.split('=', 1)
        if key not in {'FROM_SHA', 'TARGET_SHA', 'ACK_FORWARD_ONLY'} or key in fields:
            raise PostgresDeployError()
        fields[key] = value
    if set(fields) != {'FROM_SHA', 'TARGET_SHA', 'ACK_FORWARD_ONLY'}:
        raise PostgresDeployError()
    if fields['TARGET_SHA'] != target_revision or fields['ACK_FORWARD_ONLY'] not in {'0', '1'}:
        raise PostgresDeployError()
    if automatic and fields['ACK_FORWARD_ONLY'] == '1':
        raise PostgresDeployError()
    if fields['FROM_SHA'] == '__NO_BASELINE__':
        return ''
    return fields['FROM_SHA']


def _raw_representation_migration_pending(config: LinuxConfig, target_revision: str,
                                         *, automatic: bool = False) -> bool:
    """Select the same changed migration set and HAR-02 predicate as deploy_channel.sh."""
    from app.release_channels.reversibility import (
        HEIMDAL_RAW_REPRESENTATION_MIGRATION,
        check_migration_snapshots,
        heimdal_raw_representation_migration_pending,
    )

    baseline = (_migration_baseline(config, target_revision, automatic=True)
                if automatic else _migration_baseline(config, target_revision))
    has_baseline = bool(baseline) and subprocess.run(
        ['git', '-C', str(config.root), 'rev-parse', '--verify', baseline + '^{commit}'],
        capture_output=True, check=False,
    ).returncode == 0
    if has_baseline:
        paths = _git_bytes(config.root, 'diff', '--diff-filter=AMCR', '--name-only',
                           baseline + '..' + target_revision, '--', 'app/alembic/versions')
    else:
        paths = _git_bytes(config.root, 'ls-tree', '-r', '--name-only', target_revision,
                           '--', 'app/alembic/versions')
    snapshots = []
    for raw_path in paths.decode('utf-8').splitlines():
        if not raw_path.endswith('.py'):
            continue
        name = Path(raw_path).name
        snapshots.append((name, _git_bytes(config.root, 'show', target_revision + ':' + raw_path)))
    receipt = check_migration_snapshots(snapshots)
    pending = heimdal_raw_representation_migration_pending(receipt)
    if pending and HEIMDAL_RAW_REPRESENTATION_MIGRATION not in {
        name for name, _content in snapshots
    }:
        raise PostgresDeployError()
    return pending


class PasswordSource:
    def __init__(self, config: LinuxConfig) -> None:
        self.config = config

    def materialize(self, value: str) -> None:
        cfg = self.config
        if os.geteuid() != 0:
            raise PostgresDeployError()
        # /run must really be tmpfs; never substitute a persistent temporary dir.
        _root_directory(cfg.source_directory)
        if _command(['stat', '-f', '-c', '%T', str(cfg.source_directory)]).strip() != 'tmpfs':
            raise PostgresDeployError()
        path = cfg.password_file
        if path.exists():
            self.verify()
            if path.read_bytes() != value.encode():
                # Replacing a bind mount's inode would strand running consumers
                # on a prior value. Rotation is deliberately not this operation.
                raise PostgresDeployError()
            return
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o440)
        try:
            os.fchown(fd, 0, cfg.gid)
            os.fchmod(fd, 0o440)
            raw = value.encode()
            if os.write(fd, raw) != len(raw):
                raise PostgresDeployError()
            os.fsync(fd)
        finally:
            os.close(fd)
        self.verify()

    def verify(self) -> None:
        self._read_verified()

    def read_for_source_witness(self) -> str:
        from app.ops.host_secret_contract import load_host_secret_contract, SOURCE_WITNESS_CONSUMER

        contract = load_host_secret_contract(self.config.root / 'config/secrets/host_secret_contract.json')
        contract.file_binding(channel=self.config.channel, consumer=SOURCE_WITNESS_CONSUMER,
                              secret='postgres.password')
        return self._read_verified()

    def _read_verified(self) -> str:
        cfg = self.config
        descriptor = os.open(cfg.password_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(descriptor)
            directory = cfg.source_directory.stat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != cfg.gid
                or stat.S_IMODE(info.st_mode) != 0o440 or info.st_nlink != 1
                or directory.st_uid != 0 or stat.S_IMODE(directory.st_mode) != 0o700):
                raise PostgresDeployError()
            # The inode is opened by root just as Docker opens the bind source.
            # Test read access using the actual service IDs on that inherited fd.
            result = subprocess.run([sys.executable, '-c',
                'import os,sys; f=os.open("/proc/self/fd/"+sys.argv[1],os.O_RDONLY); '
                'b=os.read(f,65537); sys.exit(0 if b and len(b)<=65536 else 1)', str(descriptor)],
                pass_fds=(descriptor,), user=cfg.uid, group=cfg.gid, extra_groups=[], capture_output=True, check=False)
            if result.returncode:
                raise PostgresDeployError()
            raw = os.read(descriptor, 65537)
            value = raw.decode('utf-8', errors='strict')
            if not raw or len(raw) > 65536 or not all(char.isprintable() for char in value):
                raise PostgresDeployError()
            return value
        except Exception:
            raise PostgresDeployError() from None
        finally:
            os.close(descriptor)

    def cleanup(self, *, all_consumers_stopped: bool) -> None:
        if not all_consumers_stopped:
            raise PostgresDeployError()
        self.verify()
        self.config.password_file.unlink()


def ensure_candidate_object(config: LinuxConfig, revision: str) -> None:
    """Fetch only missing public candidate objects; never switch host tooling.

    The native channel lock is already held. Candidate SHA admission remains
    upstream; Git's content identity supplies the exact code/migration snapshots.
    No deployment or GitHub credential is inherited by this public fetch.
    """
    environment = {key: os.environ[key] for key in ('HOME', 'USER', 'LOGNAME', 'PATH') if key in os.environ}
    environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
    command = ['git', '-c', 'safe.directory=' + str(config.root), '-C', str(config.root),
               'cat-file', '-e', revision + '^{commit}']
    if subprocess.run(command, env=environment, capture_output=True, check=False).returncode == 0:
        return
    fetched = subprocess.run([
        'git', '-c', 'credential.helper=', '-c', 'safe.directory=' + str(config.root),
        '-C', str(config.root), 'fetch',
        '--no-tags', '--no-write-fetch-head', 'https://github.com/RasmusTho/agentic-pkm-mvp.git', revision,
    ], env=environment, capture_output=True, timeout=60, check=False)
    if fetched.returncode or subprocess.run(command, env=environment, capture_output=True, check=False).returncode:
        raise PostgresDeployError()


def _source_worker_user(config: LinuxConfig) -> str:
    """Return the exact non-root UID:GID admitted for the source worker."""
    return f"{config.uid}:{config.gid}"


def _bind_nonproduction_image_endpoint(env: dict[str, str]) -> None:
    """Keep governed image selection on the official local Docker endpoint."""
    from app.ops.pg_acceptance import IMAGE_REPOSITORY

    if (env.get('APP_IMAGE_REPOSITORY', '') not in {'', IMAGE_REPOSITORY}
            or env.get('DOCKER_HOST', 'unix:///var/run/docker.sock') not in {
                '', 'unix:///var/run/docker.sock', 'unix:///run/docker.sock',
            }
            or env.get('DOCKER_CONTEXT', '') not in {'', 'default'}
            or any(env.get(key) for key in ('DOCKER_TLS', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'))):
        raise PostgresDeployError()
    env.pop('DOCKER_CONTEXT', None)
    env['DOCKER_HOST'] = 'unix:///var/run/docker.sock'
    env['APP_IMAGE_REPOSITORY'] = IMAGE_REPOSITORY


class LinuxEffects:
    def __init__(self, config: LinuxConfig) -> None:
        self.config = config
        self.source = PasswordSource(config)
        self.password: str | None = None
        self.consumer_values: dict[str, dict[str, str]] = {}
        self.lock_fd: int | None = None
        self.operation_id: str | None = None
        self.database_fields: dict[str, str] | None = None
        self.active_consumers: tuple[str, ...] | None = None
        self.active_revision: str | None = None
        self.capture_watch_configured: bool | None = None
        self.raw_migration_pending: bool | None = None
        self.activation_scope: str | None = None

    def environment(
        self, cutover: AuthorityCutover | None = None,
        candidate: DeployPlan | None = None,
        installed_environment: tuple[tuple[str, str], ...] | None = None,
    ) -> dict[str, str]:
        cfg = self.config
        runtime_env_file = database_input_files(cfg)[1]
        env = dict(os.environ)
        for key in ('PKM_ACTIVATION_SCOPE', 'DEPLOY_ACTIVATION_SCOPE', 'BWS_DEPLOY_ACTIVATION_SCOPE'):
            env.pop(key, None)
        if self.activation_scope == 'text-capture':
            env['BWS_DEPLOY_ACTIVATION_SCOPE'] = self.activation_scope
        if candidate is not None:
            candidate.validate()
            source_persistence_candidate = (
                not candidate.automatic
                and candidate.authority_cutover is not None
                and candidate.image_digest is not None
            )
            if (
                candidate.channel != cfg.channel
                or candidate.image_digest is None
                or not (candidate.automatic or source_persistence_candidate)
            ):
                raise PostgresDeployError()
            # Compose image selection is an execution boundary.  The
            # authenticated candidate overrides both the deploy env-file and
            # any ambient host selector for this exact invocation.
            env['APP_IMAGE_TAG'] = candidate.revision
            env['APP_IMAGE_DIGEST_SUFFIX'] = '@' + candidate.image_digest
            if cfg.channel in {'dev', 'test'}:
                _bind_nonproduction_image_endpoint(env)
        # Native authority is never inherited from the supervisor or shell.
        env.pop('MVR03_PRINCIPAL_CUTOVER', None)
        for key in _CUTOVER_ENV:
            env.pop(key, None)
        if cutover is not None:
            if env.get('DOCKER_HOST', 'unix:///var/run/docker.sock') != 'unix:///var/run/docker.sock' or env.get('DOCKER_CONTEXT'):
                raise PostgresDeployError()
            env['INSTANCE_OWNERSHIP_HOST_STATE_DIR'] = cutover.ownership_root
        # Refuse ambient password-bearing DSNs before invoking Compose.
        for key in ('DATABASE_URL', 'DB_DSN'):
            if env.get(key):
                credential_free_database_fields(env[key])
        if any(env.get(key) for key in ('POSTGRES_PASSWORD', 'PGPASSWORD', 'PGPASSFILE', 'PGSERVICE', 'PGSERVICEFILE')):
            raise PostgresDeployError()
        for key in (
            'YOUTUBE_RUNTIME_ENV_FILE_API',
            'YOUTUBE_RUNTIME_ENV_FILE_WATCHER',
        ):
            env.pop(key, None)
        # The systemd supervisor has HOME=/root, but the host-global ledger is
        # owned and traversed by the configured non-root Compose identity. Keep
        # the same default path as a deploy run by that identity; an explicit
        # XDG root or host override remains authoritative and is validated by
        # the shell.
        if not env.get('INSTANCE_OWNERSHIP_HOST_STATE_DIR'):
            env['INSTANCE_OWNERSHIP_HOST_STATE_DIR'] = str(
                _runtime_user_ownership_state_dir(cfg.uid, env.get('XDG_STATE_HOME'))
            )
        # The installed supervisor runtime also owns the shell's Python helpers
        # and inherited guard; an ambient PYTHON cannot select a different host runtime.
        runtime_bin = Path(sys.executable).parent
        env.update(PYTHON=sys.executable,
                   PATH=os.pathsep.join((str(runtime_bin), env.get('PATH', os.defpath))),
                   PLAYWRIGHT_BROWSERS_PATH=str(runtime_bin.parent / 'browsers'),
                   HOST_SECRET_PROVIDER='bws', BWS_POSTGRES_PASSWORD_SOURCE=str(cfg.password_file),
                   BWS_DATABASE_NAME={'dev': 'app_dev', 'test': 'app_test', 'prod': 'app'}[cfg.channel],
                   LOCAL_UID=str(cfg.uid), LOCAL_GID=str(cfg.gid),
                   BWS_DATABASE_VOLUME={'dev': 'pkm-dev_pgdata-dev', 'test': 'pkm-test_pgdata', 'prod': 'pkm-prod_pgdata'}[cfg.channel],
                   BWS_DEPLOY_RUNTIME_ENV_FILE=str(runtime_env_file),
                   WATCHER_RUNTIME_ENV_FILE=str(runtime_env_file))
        # Reader credentials stay in the worker. Child programs get no token handle.
        env.pop('BWS_ACCESS_TOKEN', None)
        for key in ('DEPLOY_CAPTURE_WATCH_CONFIGURED', 'DEPLOY_HEIMDAL_RAW_MIGRATION_PENDING',
                    'BWS_EXPECTED_CAPTURE_WATCH_CONFIGURED', 'BWS_EXPECTED_RAW_MIGRATION_PENDING',
                    'BWS_DEPLOY_TARGET_REVISION'):
            env.pop(key, None)
        if self.active_consumers is not None:
            env.update(
                BWS_EXPECTED_CAPTURE_WATCH_CONFIGURED='1' if self.capture_watch_configured else '0',
                BWS_EXPECTED_RAW_MIGRATION_PENDING='1' if self.raw_migration_pending else '0',
                BWS_DEPLOY_TARGET_REVISION=self.active_revision or '',
            )
        if installed_environment is not None:
            installed = dict(installed_environment)
            if len(installed) != len(installed_environment):
                raise PostgresDeployError()
            env.update(installed)
            for key in (
                'LLM_PROVIDER', 'EMBED_PROVIDER', 'EMBED_MODEL', 'STORE_BACKEND',
                'PKM_ENVIRONMENT', 'VAULT_HOST_ROOT', 'VAULT_ROOT',
                'VAULT_ROOT_DEV', 'VAULT_ROOT_TEST', 'WATCHER_VAULT_PATH',
                'WATCHER_ENABLE', 'DATABASE_URL', 'DB_DSN',
            ):
                if key in installed:
                    env[key] = installed[key]
                else:
                    env.pop(key, None)
            explicit = installed.get('DATABASE_URL') or installed.get('DB_DSN')
            if not explicit:
                raise PostgresDeployError()
            fields = credential_free_database_fields(explicit)
            fields.setdefault('user', 'app')
            fields.setdefault('port', '5432')
            fields.setdefault(
                'dbname', {'dev': 'app_dev', 'test': 'app_test', 'prod': 'app'}[cfg.channel],
            )
        else:
            fields = effective_database_fields(cfg, env)
        if self.database_fields is not None and fields != self.database_fields:
            raise PostgresDeployError()
        self.database_fields = fields
        # Pass the same immutable, value-free target through every Compose call;
        # generated runtime values cannot override this environment snapshot.
        env['DATABASE_URL'] = env['DB_DSN'] = _database_url(fields)
        env['BWS_DATABASE_TARGET'] = database_target(fields)
        if env['BWS_DATABASE_TARGET'] == 'external':
            # No ambient profile can reintroduce the unrelated local DB/volume.
            env['COMPOSE_PROFILES'] = ''
        # Installed runtime input is configuration, not request authorization.
        env.pop('MVR03_PRINCIPAL_CUTOVER', None)
        if candidate is not None and cfg.channel in {'dev', 'test'}:
            # Installed container values are not allowed to replace the
            # authenticated candidate or its local daemon selection.
            _bind_nonproduction_image_endpoint(env)
            env['APP_IMAGE_TAG'] = candidate.revision
            env['APP_IMAGE_DIGEST_SUFFIX'] = '@' + cast(str, candidate.image_digest)
        return env

    def compose(
        self, *args: str, cutover: AuthorityCutover | None = None,
        candidate: DeployPlan | None = None, timeout: int | None = None,
        source_snapshot: SourceIdentityRuntimeSnapshot | None = None,
        input_text: str | None = None,
        stdin_compose_file: bool = False,
        helper_image_pull: bool = False,
        planned_files: Mapping[str, Path] | None = None,
    ) -> str:
        # A PROD source snapshot only supports reading the retained Compose
        # configuration. It cannot authorize a pull or a helper invocation.
        if self.config.channel == 'prod' and source_snapshot is not None and (
            args != ('config', '--format', 'json') or cutover is not None
            or candidate is not None or helper_image_pull
        ):
            raise PostgresDeployError()
        argv, env = self.source_compose_invocation(
            cutover=cutover, candidate=candidate, source_snapshot=source_snapshot,
        )
        if planned_files is not None:
            # Render planned file contents before they are installed. Every other
            # input, including the project directory, stays the installed one.
            if args != ('config', '--format', 'json') or source_snapshot is None:
                raise PostgresDeployError()
            for name, planned_path in planned_files.items():
                installed_path = str(self.config.root / name)
                if argv.count(installed_path) != 1:
                    raise PostgresDeployError()
                argv[argv.index(installed_path)] = str(planned_path)
            argv[2:2] = ['--project-directory', str(self.config.root)]
        if stdin_compose_file:
            if input_text is None:
                raise PostgresDeployError()
            argv += ['-f', '-']
        return _command([*argv, *args], cwd=self.config.root, env=env,
                        timeout=timeout, input_text=input_text, helper_image_pull=helper_image_pull)

    def source_compose_invocation(
        self, *, cutover: AuthorityCutover | None = None,
        candidate: DeployPlan | None = None,
        source_snapshot: SourceIdentityRuntimeSnapshot | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        """Resolve the existing Compose invocation without executing a child."""
        cfg = self.config
        # Recovery Compose must inherit the authenticated ownership source from
        # the request.  Falling back to the supervisor's ambient/default root
        # could make the container inspect a different host ledger than the
        # one qualified for this failed operation.
        env = self.environment(
            cutover, candidate,
            source_snapshot.child_environment if source_snapshot is not None else None,
        )
        if source_snapshot is not None:
            if set(source_snapshot.unset_environment) & dict(
                source_snapshot.child_environment
            ).keys():
                raise PostgresDeployError()
            if candidate is not None and cfg.channel in {'dev', 'test'} and set(source_snapshot.unset_environment) & {
                'DOCKER_HOST', 'APP_IMAGE_REPOSITORY', 'APP_IMAGE_TAG', 'APP_IMAGE_DIGEST_SUFFIX',
            }:
                raise PostgresDeployError()
            for key in source_snapshot.unset_environment:
                if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) is None:
                    raise PostgresDeployError()
                env.pop(key, None)
        overlays = ['-f', str(cfg.root / 'docker-compose.bws.yml')]
        if env['BWS_DATABASE_TARGET'] == 'external':
            overlays += ['-f', str(cfg.root / 'docker-compose.bws-external.yml')]
        if source_snapshot is not None and (cutover is not None or source_snapshot.host_root is not None):
            host_root = cutover.root if cutover is not None else source_snapshot.host_root
            if (not host_root or source_snapshot.container_root not in {host_root, '/app/vault'}
                or source_snapshot.vault_overlay != (
                    'docker-compose.full-host-vault.yml'
                    if source_snapshot.container_root == host_root else 'docker-compose.legacy-vault.yml'
                )):
                raise PostgresDeployError()
            env['VAULT_HOST_ROOT'] = host_root
            env['DEPLOY_VAULT_CONTAINER_ROOT'] = source_snapshot.container_root
            overlays += ['-f', str(cfg.root / source_snapshot.vault_overlay)]
            if cfg.channel == 'test':
                overlays += ['-f', str(cfg.root / 'docker-compose.test-vault.yml')]
        elif cutover is not None:
            env['VAULT_HOST_ROOT'] = cutover.root
            env['DEPLOY_VAULT_CONTAINER_ROOT'] = cutover.root
            overlays += ['-f', str(cfg.root / 'docker-compose.full-host-vault.yml')]
            if cfg.channel == 'test':
                overlays += ['-f', str(cfg.root / 'docker-compose.test-vault.yml')]
        return (['docker', 'compose', '--env-file', str(cfg.root / 'config/deploy' / (cfg.channel + '.env')),
            '-f', str(cfg.root / 'docker-compose.yaml'), '-f', str(cfg.root / ('docker-compose.' + cfg.channel + '.yml')),
            *overlays, '-p', 'pkm-' + cfg.channel], env)

    def require_native_host_configuration(
        self, target_revision: str, target_digest: str | None, target_scope: str, *, source_installation: bool = False,
    ) -> None:
        from app.ops.native_host_configuration import (
            NativeHostConfigurationError, configured_watcher_path, require_deploy_runtime_dependencies,
            require_ownership_ledger, require_retained_channel_state,
        )

        cfg = self.config
        # The retained production ledger and receipt are existing authority.
        # Fresh DEV/TEST bootstrap has a different, separately fenced lifecycle.
        if cfg.channel != 'prod':
            return
        try:
            runtime = configured_watcher_path(cfg.runtime_env_file, os.environ)
            try:
                validate_database_inputs(os.environ, [cfg.root / 'config/deploy' / (cfg.channel + '.env'), runtime],
                                         channel_pin=True)
            except (PostgresDeployError, DatabaseCredentialError):
                raise NativeHostConfigurationError('database_credentials_refused') from None
            configured = os.environ.get('INSTANCE_OWNERSHIP_HOST_STATE_DIR')
            if configured is None:
                root = _runtime_user_ownership_state_dir(cfg.uid, os.environ.get('XDG_STATE_HOME'))
            else:
                root = Path(configured)
            require_ownership_ledger(root, cfg.uid, cfg.gid)
            require_retained_channel_state(
                cfg.root, cfg.channel, target_revision, target_digest, target_scope,
                source_installation=source_installation,
            )
            require_deploy_runtime_dependencies()
        except NativeHostConfigurationError as exc:
            # Only the finite reason is emitted. Paths and connection values remain private.
            payload = (
                'PRIORITY=3\nSYSLOG_IDENTIFIER=yggdrasil-bws-deploy\n'
                f'MESSAGE=native host configuration refused: reason={exc.reason}\n'
            ).encode('ascii')
            _emit_native_diagnostic(payload)
            raise

    def validate_plan(self, plan: DeployPlan) -> None:
        plan.validate()
        self.require_native_host_configuration(plan.revision, plan.image_digest, plan.activation_scope)
        consumer_set = set(plan.consumers)
        allowed_consumer_sets = {_full_deploy_consumers(plan.channel)}
        strict_admission = bool(self.operation_id) and not (
            plan.authority_cutover is not None or plan.principal_cutover
        )
        # Exact terminal history remains readable without admitting a new
        # operation that omits an entire runtime consumer group.
        if not strict_admission or _is_authenticated_historical_terminal_plan(self, plan):
            allowed_consumer_sets.add(_base_deploy_consumers(plan.channel))
        if (set(plan.services) != set(DATABASE_CONSUMERS.values())
            or consumer_set not in allowed_consumer_sets):
            raise PostgresDeployError()
        validate_database_inputs(os.environ, database_input_files(self.config), channel_pin=True)
        _validate_deploy_channel_settings(self.config, principal_cutover=plan.principal_cutover)
        if plan.automatic:
            if self.lock_fd is None:
                raise PostgresDeployError()
            ensure_candidate_object(self.config, plan.revision)
        require_file_protocol(self.config.root, plan.revision)
        self.qualify_authority_cutover(plan)

    def readback_source_identity(
        self, operation_id: str, revision: str, image_digest: str,
        selected: AuthorityCutover, producer_kind: str,
    ) -> dict[str, Any]:
        """Read one exact terminal request and finish its retained cleanup only."""
        from app.ops.native_source_identity_persistence import validate_receipt

        try:
            if (self.config.channel not in {'dev', 'test'} or str(UUID(operation_id)) != operation_id
                    or re.fullmatch(r'[0-9a-f]{40}', revision) is None
                    or re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest) is None
                    or producer_kind not in {'vault-alpha', 'registry'}):
                raise PostgresDeployError()
            selected.validate()
            stem = self.config.journal.directory / f'{self.config.channel}-source-identity-{operation_id}'
            request = _private_json(Path(str(stem) + '.request.json'))
            receipt = validate_receipt(_private_json(Path(str(stem) + '.json')))
            expected = {
                'contract': ('native-source-identity-persistence-request.v3' if producer_kind == 'registry'
                             else 'native-source-identity-persistence-request.v2'),
                'operation_id': operation_id, 'channel': self.config.channel, 'revision': revision,
                'image_digest': image_digest, 'authority_cutover': {
                    'binding_id': selected.binding_id, 'root': selected.root,
                    'ownership_root': selected.ownership_root,
                },
            }
            if producer_kind == 'registry':
                expected['producer_kind'] = producer_kind
            fields = {'installed_fingerprint', 'execution_fingerprint', 'writers', 'container_root', 'vault_overlay'}
            if (set(request) != set(expected) | fields
                    or any(request.get(key) != value for key, value in expected.items())
                    or receipt['operation_id'] != operation_id or receipt['channel'] != self.config.channel
                    or receipt['revision'] != revision
                    or (producer_kind == 'registry' and receipt.get('producer_kind') != producer_kind)
                    or (producer_kind == 'vault-alpha' and 'producer_kind' in receipt)
                    or any(not isinstance(request.get(key), str)
                           or re.fullmatch(r'[0-9a-f]{64}', request[key]) is None
                           for key in ('installed_fingerprint', 'execution_fingerprint'))
                    or not isinstance(request.get('writers'), list)
                    or any(service not in {'api', 'worker', 'watcher', 'heimdal-capture-watch', 'companion-ui'}
                           for service in request['writers'])
                    or len(set(request['writers'])) != len(request['writers'])
                    or request.get('container_root') not in {selected.root, '/app/vault'}
                    or request.get('vault_overlay') not in {
                        'docker-compose.full-host-vault.yml', 'docker-compose.legacy-vault.yml',
                    }):
                raise PostgresDeployError()
            owner = {'kind': 'source-identity-persistence', 'channel': self.config.channel,
                     'operation_id': operation_id}
            if producer_kind == 'registry':
                owner['producer_kind'] = producer_kind
            owns_lock = self.channel_lock_owner() == (json.dumps(owner, sort_keys=True) + '\n').encode()
            self.reconcile_source_identity_cleanup(
                operation_id, revision, image_digest, selected, owner, list(request['writers']),
                request['installed_fingerprint'], request['container_root'], request['vault_overlay'],
                allow_legacy_mount_order=_legacy_mount_cleanup_allowed(
                    receipt, producer_exists=os.path.lexists(Path(str(stem) + '.producer.json')),
                    owns_lock=owns_lock,
                ),
            )
            return receipt
        except Exception:
            raise PostgresDeployError() from None

    def persist_source_identity(
        self, operation_id: str, revision: str, image_digest: str,
        selected: AuthorityCutover, producer_kind: str = "vault-alpha",
        *, current_state: bool = False, cleanup_only: bool = False,
    ) -> dict[str, Any]:
        """Run one fenced ordinary-producer persistence operation.

        The channel admission lock excludes deployments while the application
        writers are stopped.  The accepted provider is neither stopped nor
        replaced.  Only the fixed receipt returned by the private one-shot is
        retained or returned.
        """
        from app.ops.native_source_identity_persistence import (
            PRODUCER_KINDS, REFUSAL_REASONS, RECEIPT_CONTRACT,
            REGISTRY_RECEIPT_CONTRACT, validate_receipt,
        )
        from app.ops.pg_acceptance import IMAGE_REPOSITORY

        try:
            if (
                self.config.channel not in {"dev", "test"}
                or str(UUID(operation_id)) != operation_id
                or re.fullmatch(r"[0-9a-f]{40}", revision) is None
                or re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest) is None
                or producer_kind not in PRODUCER_KINDS
                or type(current_state) is not bool or type(cleanup_only) is not bool
                or (current_state and producer_kind != 'registry')
                or (cleanup_only and not current_state)
            ):
                raise PostgresDeployError()
        except (ValueError, TypeError, AttributeError):
            raise PostgresDeployError() from None
        selected.validate()
        from app.ops.native_source_admission import require_unretired_source_attempt
        require_unretired_source_attempt(self, operation_id)
        if not current_state:
            source_plan = self.qualify_source_identity_authority(
                revision, image_digest, selected,
            )
        receipt_path = self.config.journal.directory / (
            f"{self.config.channel}-source-identity-{operation_id}.json"
        )
        request_path = self.config.journal.directory / (
            f"{self.config.channel}-source-identity-{operation_id}.request.json"
        )
        producer_path = self.config.journal.directory / (
            f"{self.config.channel}-source-identity-{operation_id}.producer.json"
        )
        request_base = {
            'contract': (
                'native-source-identity-persistence-request.v3'
                if producer_kind == 'registry'
                else 'native-source-identity-persistence-request.v2'
            ),
            'operation_id': operation_id,
            'channel': self.config.channel,
            'revision': revision,
            'image_digest': image_digest,
            'authority_cutover': {
                'binding_id': selected.binding_id,
                'root': selected.root,
                'ownership_root': selected.ownership_root,
            },
        }
        if producer_kind == 'registry':
            request_base['producer_kind'] = producer_kind
        if current_state:
            request_base['source_mode'] = 'current-state'
        owner = {
            "kind": "source-identity-persistence",
            "channel": self.config.channel,
            "operation_id": operation_id,
        }
        if producer_kind == 'registry':
            owner['producer_kind'] = producer_kind
        expected_owner = (json.dumps(owner, sort_keys=True) + '\n').encode()
        owns_lock = False
        terminal_receipt: dict[str, Any] | None = None
        # A dangling entry is retained evidence too. Let the canonical no-follow
        # reader refuse it rather than replacing it as a fresh operation.
        if os.path.lexists(receipt_path):
            terminal_receipt = validate_receipt(_private_json(receipt_path))
            if (
                terminal_receipt['operation_id'] != operation_id
                or terminal_receipt['channel'] != self.config.channel
                or terminal_receipt['revision'] != revision
                or (
                    producer_kind == 'registry'
                    and terminal_receipt.get('producer_kind') != producer_kind
                )
                or (
                    producer_kind == 'vault-alpha'
                    and 'producer_kind' in terminal_receipt
                )
            ):
                raise PostgresDeployError()
        legacy_cleanup_allowed = False
        producer_entry_exists = os.path.lexists(producer_path)
        attempt_path = producer_path.with_suffix('.attempt.json')
        current_fields = {'census_fingerprint', 'retained_state_fingerprint'} if current_state else set()
        if current_state:
            from app.ops.native_source_admission import require_terminal_deployment, runtime_matches

            require_terminal_deployment(self)
        if os.path.lexists(request_path):
            owns_lock = self.channel_lock_owner() == expected_owner
            legacy_cleanup_allowed = _legacy_mount_cleanup_allowed(
                terminal_receipt,
                producer_exists=producer_entry_exists,
                owns_lock=owns_lock,
            )
            request_payload = _private_json(request_path)
            if (
                set(request_payload) != {
                    *request_base, 'installed_fingerprint', 'execution_fingerprint',
                    'writers', 'container_root', 'vault_overlay',
                    *current_fields,
                }
                or any(request_payload.get(key) != value for key, value in request_base.items())
                or any(
                    not isinstance(request_payload.get(key), str)
                    or re.fullmatch(r'[0-9a-f]{64}', request_payload[key]) is None
                    for key in ('installed_fingerprint', 'execution_fingerprint', *current_fields)
                )
                or not isinstance(request_payload.get('writers'), list)
                or any(service not in {
                    'api', 'worker', 'watcher', 'heimdal-capture-watch', 'companion-ui',
                } for service in request_payload['writers'])
                or len(set(request_payload['writers'])) != len(request_payload['writers'])
                or request_payload.get('container_root') not in {selected.root, '/app/vault'}
                or request_payload.get('vault_overlay') not in {
                    'docker-compose.full-host-vault.yml', 'docker-compose.legacy-vault.yml',
                }
            ):
                raise PostgresDeployError()
            writers = list(request_payload['writers'])
            if current_state:
                # A retained request is cleanup-only, including direct RPC
                # retries. Authenticate it and its attempt before any cleanup;
                # its own surviving API one-shot cannot enter the ordinary
                # installed-service authority census until it is quiesced.
                if os.path.lexists(attempt_path) and _private_json(attempt_path) != request_payload:
                    raise PostgresDeployError()
                retained = terminal_receipt
                if retained is None and producer_entry_exists:
                    retained = validate_receipt(_private_json(producer_path))
                    if (retained['operation_id'] != operation_id
                        or retained['channel'] != self.config.channel
                        or retained['revision'] != revision
                        or retained.get('producer_kind') != 'registry'):
                        raise PostgresDeployError()
                if retained is None:
                    from app.ops.native_source_identity_persistence import _receipt, IdentityInventory
                    retained = _receipt(
                        operation_id, self.config.channel, revision, IdentityInventory(0, 0, 0, 0, 0),
                        producer_kind='registry', producer_error_count=1, reason='source_worker_transport_failed',
                    )
                self.reconcile_source_identity_cleanup(
                    operation_id, revision, image_digest, selected, owner, writers,
                    request_payload['installed_fingerprint'], request_payload['container_root'],
                    request_payload['vault_overlay'], current_request=request_payload,
                )
                if terminal_receipt is None:
                    _atomic_private_json(receipt_path, retained)
                return retained
            runtime = self.source_identity_runtime_snapshot(
                selected, require_running_capture=not owns_lock and not current_state,
                allow_legacy_mount_order=legacy_cleanup_allowed,
                **dict[str, Any]({'current_state': True, 'transitioning_writers': tuple(writers)} if current_state else {}),
            )
            if (
                not _installed_fingerprint_matches(
                    runtime, request_payload['installed_fingerprint'],
                )
                or (current_state and not runtime_matches(runtime, request_payload))
                or runtime.container_root != request_payload['container_root']
                or runtime.vault_overlay != request_payload['vault_overlay']
                or not set(writers) <= set(runtime.existing_writers)
                or (
                    not owns_lock
                    and (
                        runtime.execution_fingerprint
                        != request_payload['execution_fingerprint']
                        or tuple(sorted(writers)) != runtime.running_writers
                    )
                )
            ):
                raise PostgresDeployError()
        else:
            if current_state and (
                cleanup_only or self.channel_lock_owner() is not None
                or terminal_receipt is not None or producer_entry_exists or os.path.lexists(attempt_path)
            ):
                raise PostgresDeployError()
            if current_state:
                source_plan = self.qualify_source_identity_authority(revision, image_digest, selected)
            runtime = self.source_identity_runtime_snapshot(
                selected, require_running_capture=not current_state,
                **dict[str, Any]({'current_state': True} if current_state else {}),
            )
            writers = list(runtime.running_writers)
            if not current_state and not {'api', 'worker', 'watcher'} <= set(writers):
                raise PostgresDeployError()
            if current_state:
                runtime = self.source_identity_runtime_snapshot(
                    selected, require_running_capture=False, current_state=True,
                    transitioning_writers=tuple(writers),
                )
            request_payload = {
                **request_base,
                'installed_fingerprint': runtime.installed_fingerprint,
                'execution_fingerprint': runtime.execution_fingerprint,
                'writers': writers,
                'container_root': runtime.container_root,
                'vault_overlay': runtime.vault_overlay,
                **{key: getattr(runtime, key) for key in current_fields},
            }
            _atomic_private_json(request_path, request_payload)
        if terminal_receipt is not None:
            self.reconcile_source_identity_cleanup(
                operation_id, revision, image_digest, selected, owner, writers,
                request_payload['installed_fingerprint'],
                request_payload['container_root'], request_payload['vault_overlay'],
                allow_legacy_mount_order=legacy_cleanup_allowed,
                **({'current_request': request_payload} if current_state else {}),
            )
            return terminal_receipt
        if producer_entry_exists:
            retained = validate_receipt(_private_json(producer_path))
            if (
                retained['operation_id'] != operation_id
                or retained['channel'] != self.config.channel
                or retained['revision'] != revision
                or (
                    producer_kind == 'registry'
                    and retained.get('producer_kind') != producer_kind
                )
                or (
                    producer_kind == 'vault-alpha'
                    and 'producer_kind' in retained
                )
            ):
                raise PostgresDeployError()
            self.reconcile_source_identity_cleanup(
                operation_id, revision, image_digest, selected, owner, writers,
                request_payload['installed_fingerprint'],
                request_payload['container_root'], request_payload['vault_overlay'],
                allow_legacy_mount_order=False,
                **({'current_request': request_payload} if current_state else {}),
            )
            _atomic_private_json(receipt_path, retained)
            return retained
        self.require_source_identity_candidate(
            source_plan, selected, acquire=True, source_snapshot=runtime,
        )
        deploy_receipt = self.config.journal.read()
        if deploy_receipt is None or deploy_receipt.terminal_result not in {
            "committed", "aborted", "failed",
        }:
            raise PostgresDeployError()
        self.operation_id = operation_id
        payload: dict[str, Any] | None = None
        retirement_failed = False
        worker_attempted = False
        worker_quiesced = True
        writer_stop_attempted = False
        writers_restored = False
        lock_acquired = False
        failure_reason = "source_lock_acquisition_failed"

        def fixed_failure(reason: str) -> dict[str, Any]:
            candidate = {
                "contract": (
                    REGISTRY_RECEIPT_CONTRACT
                    if producer_kind == "registry"
                    else RECEIPT_CONTRACT
                ),
                "operation_id": operation_id,
                "channel": self.config.channel,
                "revision": revision,
                "terminal_state": "failed",
                "eligible": False,
                "reason": reason,
                "selected_count": 0,
                "persisted_count": 0,
                "missing_count": 0,
                "invalid_count": 0,
                "ambiguous_count": 0,
                "producer_error_count": 1,
            }
            if producer_kind == "registry":
                candidate["producer_kind"] = producer_kind
            return validate_receipt(candidate)

        try:
            with self.channel_lock(
                journal=self.config.journal, owner_marker=owner, retire_terminal=False,
            ):
                lock_acquired = True
                failure_reason = "source_locked_guard_failed"
                source_plan = self.qualify_source_identity_authority(
                    revision, image_digest, selected,
                )
                locked_runtime = self.source_identity_runtime_snapshot(
                    selected, require_running_capture=not current_state,
                    **dict[str, Any]({'current_state': True, 'transitioning_writers': tuple(writers)} if current_state else {}),
                )
                if (
                    not _installed_fingerprint_matches(
                        locked_runtime, request_payload['installed_fingerprint'],
                    )
                    or (current_state and not runtime_matches(locked_runtime, request_payload))
                    or locked_runtime.execution_fingerprint
                    != request_payload['execution_fingerprint']
                    or locked_runtime.container_root != request_payload['container_root']
                    or locked_runtime.vault_overlay != request_payload['vault_overlay']
                    or tuple(sorted(writers)) != locked_runtime.running_writers
                    or not set(writers) <= set(locked_runtime.existing_writers)
                ):
                    raise PostgresDeployError()
                self.require_source_identity_candidate(
                    source_plan, selected, acquire=False, source_snapshot=locked_runtime,
                )
                current = self.config.journal.read()
                if current is None or current.terminal_result not in {
                    "committed", "aborted", "failed",
                }:
                    raise PostgresDeployError()
                writer_stop_attempted = True
                failure_reason = "source_writer_stop_failed"
                if writers:
                    self.compose(
                        "stop", *writers, cutover=selected, timeout=120,
                        source_snapshot=locked_runtime,
                    )
                if current_state:
                    self.require_current_source_state(selected, request_payload, running=())
                name = f"pkm-{self.config.channel}-source-bootstrap-{operation_id}"
                if current_state:
                    _atomic_private_json(attempt_path, request_payload)
                worker_attempted = True
                worker_quiesced = False
                failure_reason = "source_worker_transport_failed"
                raw = self.compose(
                    "run", "--no-deps", "-T", "--name", name,
                    "--label", f"yggdrasil.native.operation={operation_id}",
                    "--label", f"yggdrasil.native.revision={revision}",
                    "--user", _source_worker_user(self.config),
                    *[
                        item
                        for key, _value in locked_runtime.child_environment
                        for item in ("-e", key)
                    ],
                    *[
                        item
                        for key in locked_runtime.unset_environment
                        for item in ("-e", key)
                    ],
                    "-e", f"NATIVE_SOURCE_BOOTSTRAP={self.config.channel}:{revision}",
                    "--entrypoint", "python", "api", "-m",
                    "app.ops.native_source_identity_persistence",
                    operation_id, self.config.channel, revision, locked_runtime.container_root,
                    *([producer_kind] if producer_kind == "registry" else []),
                    *(['current-state'] if current_state else []),
                    cutover=selected, candidate=source_plan, timeout=7200,
                    source_snapshot=locked_runtime,
                )
                from app.ops.native_source_bootstrap import quiesce_owned_container

                failure_reason = "source_worker_quiesce_failed"
                worker_quiesced = quiesce_owned_container(
                    self.config.channel, name, operation_id, revision,
                    **dict[str, Any]({'expected_image': IMAGE_REPOSITORY + ':' + revision + '@' + image_digest} if current_state else {}),
                )
                if not worker_quiesced:
                    raise PostgresDeployError()
                failure_reason = "source_worker_receipt_refused"
                try:
                    payload = validate_receipt(json.loads(raw))
                    if (
                        payload['operation_id'] != operation_id
                        or payload['channel'] != self.config.channel
                        or payload['revision'] != revision
                        or (
                            producer_kind == 'registry'
                            and (
                                payload['contract'] != REGISTRY_RECEIPT_CONTRACT
                                or payload.get('producer_kind') != 'registry'
                            )
                        )
                        or (
                            producer_kind == 'vault-alpha'
                            and (
                                payload['contract'] != RECEIPT_CONTRACT
                                or 'producer_kind' in payload
                            )
                        )
                    ):
                        raise PostgresDeployError()
                except Exception:
                    raise PostgresDeployError() from None
                failure_reason = "source_producer_receipt_write_failed"
                _atomic_private_json(producer_path, payload)
                failure_reason = "source_writer_restore_failed"
                if current_state:
                    self.require_current_source_state(selected, request_payload, running=())
                if writers:
                    self.compose(
                        "start", *writers, cutover=selected, timeout=120,
                        source_snapshot=locked_runtime,
                    )
                if current_state:
                    self.require_current_source_state(selected, request_payload, running=tuple(writers))
                writers_restored = True
        except Exception:
            # Best-effort restoration is allowed only for the exact stopped
            # writer set.  A failure stays terminally refused and is never
            # represented as eligible.
            if worker_attempted and not worker_quiesced:
                try:
                    from app.ops.native_source_bootstrap import quiesce_owned_container

                    name = f"pkm-{self.config.channel}-source-bootstrap-{operation_id}"
                    worker_quiesced = quiesce_owned_container(
                        self.config.channel, name, operation_id, revision,
                        **dict[str, Any]({'expected_image': IMAGE_REPOSITORY + ':' + revision + '@' + image_digest} if current_state else {}),
                    )
                except Exception:
                    worker_quiesced = False
            if lock_acquired and writer_stop_attempted and worker_quiesced:
                try:
                    if current_state:
                        self.require_current_source_state(selected, request_payload, running=None)
                    if writers:
                        self.compose(
                            "start", *writers, cutover=selected, timeout=120,
                            source_snapshot=locked_runtime,
                        )
                    if current_state:
                        self.require_current_source_state(selected, request_payload, running=tuple(writers))
                    writers_restored = True
                except Exception:
                    writers_restored = False
                    failure_reason = "source_writer_restore_failed"
            payload = fixed_failure(failure_reason)
        finally:
            if lock_acquired and worker_quiesced and writers_restored:
                try:
                    with self.failed_reconciliation_lock(expected_owner=owner) as handle:
                        self.retire_reconciled_channel_lock(handle, expected_owner=owner)
                except Exception:
                    retirement_failed = True
            elif lock_acquired:
                # The stage reason already explains why cleanup could not
                # safely reach retirement.  Reserve the retirement reason for
                # an attempted exact-owner retirement that itself failed.
                retirement_failed = False
        if retirement_failed:
            payload = fixed_failure("source_lock_retirement_failed")
        if payload is None:
            raise PostgresDeployError()
        _atomic_private_json(receipt_path, payload)
        if payload.get("reason") not in ({None} | REFUSAL_REASONS):
            raise PostgresDeployError()
        return validate_receipt(payload)

    def restore_operator_source_identity(
        self,
        operation_id: str,
        revision: str,
        image_digest: str,
        selected: AuthorityCutover,
        command: dict[str, Any],
        *,
        resume_unattempted: bool = False,
    ) -> dict[str, Any]:
        """Run or reconcile one distinct DEV-only operator restoration."""
        from app.ops.native_operator_identity_restoration import run_host_operation

        return run_host_operation(
            self,
            operation_id=operation_id,
            revision=revision,
            image_digest=image_digest,
            selected=selected,
            command=command,
            resume_unattempted=resume_unattempted,
        )

    def reconcile_operator_identity_restoration_unknown(
        self,
        operation_id: str,
        revision: str,
        image_digest: str,
        selected: AuthorityCutover,
    ) -> dict[str, Any]:
        """Qualify cleanup-complete native unknown for host-only retirement."""
        from app.ops.native_operator_identity_restoration import (
            reconcile_cleanup_complete_unknown,
        )

        return reconcile_cleanup_complete_unknown(
            self,
            operation_id=operation_id,
            revision=revision,
            image_digest=image_digest,
            selected=selected,
        )

    def prove_source_identity_absence(
        self, operation_id: str, *, source_request: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Prove one source-persistence ID never crossed native admission."""
        try:
            if (
                self.config.channel not in {"dev", "test"}
                or str(UUID(operation_id)) != operation_id
            ):
                raise PostgresDeployError()
        except (ValueError, TypeError, AttributeError):
            raise PostgresDeployError() from None
        binding = _source_absence_binding(source_request)
        current = self.config.journal.read(historical=True)
        if (
            current is None
            or current.operation_id == operation_id
            or current.terminal_result not in {"committed", "aborted", "failed"}
        ):
            raise PostgresDeployError()
        directory = self.config.journal.directory
        paths: tuple[Path, ...] = (
            directory / f"{self.config.channel}-source-identity-{operation_id}.request.json",
            directory / f"{self.config.channel}-source-identity-{operation_id}.producer.json",
            directory / f"{self.config.channel}-source-identity-{operation_id}.json",
        )
        attempt_path = None
        retirement = None
        if binding:
            from app.ops.native_source_admission import require_terminal_deployment
            require_terminal_deployment(self)
            # Both source kinds are checked: a foreign-kind artifact cannot
            # lend absence authority. Include durable attempt markers too.
            paths += (
                directory / f'{self.config.channel}-source-identity-{operation_id}.producer.attempt.json',
                *(directory / f'{self.config.channel}-source-diagnostic-{operation_id}{suffix}'
                  for suffix in ('.request.json', '.attempt.json', '.json')),
            )
            attempt_path = directory / (
                f'{self.config.channel}-source-diagnostic-{operation_id}.attempt.json'
                if binding['source_kind'] == 'source-diagnostic'
                else f'{self.config.channel}-source-identity-{operation_id}.producer.attempt.json'
            )
            paths = tuple(path for path in paths if path != attempt_path)
            retirement = _source_absence_retirement(operation_id, self.config.channel, binding)
            if os.path.lexists(attempt_path) and _private_json(attempt_path) != retirement:
                raise PostgresDeployError()
        if any(os.path.lexists(path) for path in paths) or self.channel_lock_owner() is not None:
            raise PostgresDeployError()
        ids = _command([
            "docker", "ps", "--all", "--no-trunc",
            "--filter", f"label=yggdrasil.native.operation={operation_id}",
            "--format", "{{.ID}}",
        ]).splitlines()
        if ids:
            raise PostgresDeployError()
        if binding:
            from app.ops.native_source_identity_diagnostics import OWNER_LABEL
            # Diagnostic tokens are stored only in their request. With no
            # request, any retained diagnostic worker is ambiguous, not ours.
            if _command([
                'docker', 'ps', '--all', '--no-trunc', '--filter', 'label=' + OWNER_LABEL,
                '--format', '{{.ID}}',
            ]).splitlines():
                raise PostgresDeployError()
            require_terminal_deployment(self)
            if (type(self.config).load(self.config.channel) != self.config
                or self.config.journal.read() != current
                or any(os.path.lexists(path) for path in paths)
                or self.channel_lock_owner() is not None):
                raise PostgresDeployError()
            if attempt_path is None or retirement is None:
                raise PostgresDeployError()
            # Consume this exact ID before returning proof. The existing attempt
            # namespace is already read by source admission; no late original
            # RPC may become a fresh operation after the host retires it.
            if not os.path.lexists(attempt_path):
                _atomic_private_json(attempt_path, retirement)
            if _private_json(attempt_path) != retirement:
                raise PostgresDeployError()
        return {
            "contract": "native-source-identity-absence.v1",
            "operation_id": operation_id,
            "channel": self.config.channel,
            "native_request_absent": True,
            "native_producer_receipt_absent": True,
            "native_terminal_receipt_absent": True,
            "native_worker_absent": True,
            "native_lock_absent": True,
            **(_source_absence_proof_binding(retirement) if retirement is not None else {}),
        }

    def reconcile_source_identity_cleanup(
        self,
        operation_id: str,
        revision: str,
        image_digest: str,
        selected: AuthorityCutover,
        owner: dict[str, str],
        writers: list[str],
        installed_fingerprint: str,
        container_root: str,
        vault_overlay: str,
        *,
        allow_legacy_mount_order: bool = False,
        current_request: dict[str, Any] | None = None,
    ) -> None:
        """Finish only this operation's retained cleanup; never rerun its producer."""
        from app.ops.pg_acceptance import IMAGE_REPOSITORY

        expected_owner = (json.dumps(owner, sort_keys=True) + '\n').encode()
        if self.channel_lock_owner() != expected_owner:
            if current_request is not None:
                if self.channel_lock_owner() is not None:
                    raise PostgresDeployError()
                self.require_current_source_state(selected, current_request, running=tuple(writers))
            return
        with self.failed_reconciliation_lock(expected_owner=owner) as handle:
            from app.ops.native_source_bootstrap import quiesce_owned_container

            name = f"pkm-{self.config.channel}-source-bootstrap-{operation_id}"
            if current_request is not None:
                # The exact private current request and matching fence own this
                # one-shot only. Remove it before the full installed census;
                # authority and retained stopped identities must then re-prove
                # before any prior writer may be restored.
                if not quiesce_owned_container(
                    self.config.channel, name, operation_id, revision,
                    expected_image=IMAGE_REPOSITORY + ':' + revision + '@' + image_digest,
                ):
                    raise PostgresDeployError()
            self.qualify_source_identity_authority(revision, image_digest, selected)
            current = self.source_identity_runtime_snapshot(
                selected, require_running_capture=False,
                allow_legacy_mount_order=allow_legacy_mount_order,
                **dict[str, Any]({'current_state': True, 'transitioning_writers': tuple(writers)} if current_request is not None else {}),
            )
            if (
                not _installed_fingerprint_matches(current, installed_fingerprint)
                or current.container_root != container_root
                or current.vault_overlay != vault_overlay
                or not set(writers) <= set(current.existing_writers)
                or set(current.running_writers) - set(writers)
            ):
                raise PostgresDeployError()
            if current_request is None and not quiesce_owned_container(
                self.config.channel, name, operation_id, revision,
            ):
                raise PostgresDeployError()
            if current_request is not None:
                self.require_current_source_state(selected, current_request, running=None)
            if writers:
                self.compose(
                    "start", *writers, cutover=selected, timeout=120,
                    source_snapshot=current,
                )
            if current_request is not None:
                self.require_current_source_state(selected, current_request, running=tuple(writers))
            self.retire_reconciled_channel_lock(handle, expected_owner=owner)

    def require_current_source_state(
        self, selected: AuthorityCutover, request: dict[str, Any], *, running: tuple[str, ...] | None,
    ) -> None:
        from app.ops.native_source_admission import require_terminal_deployment, runtime_matches

        if type(self.config).load(self.config.channel) != self.config:
            raise PostgresDeployError()
        require_terminal_deployment(self)
        self.qualify_source_identity_authority(request['revision'], request['image_digest'], selected)
        current = self.source_identity_runtime_snapshot(
            selected, require_running_capture=False, current_state=True,
            transitioning_writers=tuple(request['writers']),
        )
        if (not runtime_matches(current, request)
            or not set(current.running_writers) <= set(request['writers'])
            or (running is not None and current.running_writers != tuple(sorted(running)))):
            raise PostgresDeployError()

    def diagnose_source_identity(
        self, operation_id: str, revision: str, image_digest: str,
        selected: AuthorityCutover, *, cleanup_only: bool,
    ) -> dict[str, Any]:
        from app.ops.native_source_admission import run_diagnostic

        return run_diagnostic(self, operation_id, revision, image_digest, selected,
                              cleanup_only=cleanup_only)

    def qualify_source_identity_authority(
        self, revision: str, image_digest: str, selected: AuthorityCutover,
    ) -> DeployPlan:
        """Bind this explicit operation to the existing selected authority."""
        plan = DeployPlan(
            self.config.channel,
            revision,
            tuple(DATABASE_CONSUMERS.values()),
            tuple(_base_deploy_consumers(self.config.channel)),
            image_digest=image_digest,
            authority_cutover=selected,
        )
        plan.validate()
        self.qualify_authority_cutover(plan)
        return plan

    def require_source_identity_candidate(
        self, plan: DeployPlan, selected: AuthorityCutover, *, acquire: bool,
        source_snapshot: SourceIdentityRuntimeSnapshot,
    ) -> None:
        """Acquire and authenticate the reviewed helper image without admitting it."""
        from app.ops.pg_acceptance import IMAGE_REPOSITORY

        if plan.image_digest is None or plan.authority_cutover != selected:
            raise PostgresDeployError()
        ensure_candidate_object(self.config, plan.revision)
        require_file_protocol(self.config.root, plan.revision)
        if acquire:
            self.compose(
                'pull', 'api', cutover=selected, candidate=plan, timeout=1800,
                source_snapshot=source_snapshot, helper_image_pull=True,
            )
        image_ref = IMAGE_REPOSITORY + '@' + plan.image_digest
        try:
            rows = json.loads(_command(
                ['docker', '--host', 'unix:///var/run/docker.sock', 'image', 'inspect', image_ref],
                env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C', 'LC_ALL': 'C'}, timeout=30,
            ))
        except (ValueError, TypeError, json.JSONDecodeError):
            raise PostgresDeployError() from None
        image_environment_keys: set[str] = set()
        if source_snapshot.unset_environment:
            image_environment = rows[0].get('Config', {}).get('Env', []) if (
                isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
            ) else None
            if not isinstance(image_environment, list):
                raise PostgresDeployError()
            for entry in image_environment:
                if not isinstance(entry, str) or '\x00' in entry or '=' not in entry:
                    raise PostgresDeployError()
                key = entry.partition('=')[0]
                if (
                    re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) is None
                    or key in image_environment_keys
                ):
                    raise PostgresDeployError()
                image_environment_keys.add(key)
        if (
            not isinstance(rows, list)
            or len(rows) != 1
            or rows[0].get('Config', {}).get('Labels', {}).get(
                'org.opencontainers.image.revision'
            ) != plan.revision
            or image_ref not in rows[0].get('RepoDigests', [])
            or image_environment_keys & set(source_snapshot.unset_environment)
        ):
            raise PostgresDeployError()

    def source_identity_runtime_snapshot(
        self,
        selected: AuthorityCutover | None,
        *,
        require_running_capture: bool,
        allow_legacy_mount_order: bool = False,
        current_state: bool = False,
        transitioning_writers: tuple[str, ...] = (),
        source_installation: bool = False,
        planned_compose: Mapping[str, bytes] | None = None,
    ) -> SourceIdentityRuntimeSnapshot:
        """Bind installed writers and the exact candidate-child configuration."""
        cfg = self.config
        if planned_compose is not None and (
            not source_installation or not current_state or not planned_compose
            or not set(planned_compose) <= {'docker-compose.yaml', f'docker-compose.{cfg.channel}.yml'}
        ):
            raise PostgresDeployError()
        if cfg.channel == 'prod' and (source_installation is not True or selected is not None):
            raise PostgresDeployError()
        if selected is None and (
            cfg.channel not in {'dev', 'test', 'prod'} or not current_state or require_running_capture
            or allow_legacy_mount_order or transitioning_writers
            or type(cfg).load(cfg.channel) != cfg
        ):
            raise PostgresDeployError()

        def env_values(path: Path) -> dict[str, str]:
            if path == cfg.root / 'config/deploy' / (cfg.channel + '.env'):
                return _channel_values(path, {'VAULT_HOST_ROOT', 'VAULT_ROOT', 'VAULT_ROOT_' + cfg.channel.upper(),
                    'WATCHER_VAULT_PATH', 'LLM_PROVIDER', 'EMBED_PROVIDER', 'EMBED_MODEL', 'STORE_BACKEND'})
            from scripts.compose_env import compose_env_value

            values: dict[str, str] = {}
            try:
                lines = path.read_text(encoding='utf-8').splitlines()
            except (OSError, UnicodeError):
                raise PostgresDeployError() from None
            for line in lines:
                match = re.match(
                    r'^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$',
                    line.strip(),
                )
                if match:
                    key, raw = match.groups()
                    if key in values:
                        raise PostgresDeployError()
                    values[key] = compose_env_value(raw)
            return values

        pin_path, runtime_path = database_input_files(cfg)
        defaults_path = cfg.root / 'config/runtime.defaults.env'
        pin_values = env_values(pin_path)
        runtime_values = env_values(runtime_path)
        defaults_values = env_values(defaults_path)
        selected_host_root = pin_values.get('VAULT_HOST_ROOT') or runtime_values.get('VAULT_HOST_ROOT', '')
        selected_root = selected.root if selected is not None else selected_host_root
        if (not selected_root or selected_root != selected_host_root or selected_root == '/'
            or not Path(selected_root).is_absolute() or str(Path(selected_root)) != selected_root
            or '..' in Path(selected_root).parts
            or any(character in selected_root for character in ('\x00', '\n', '\r', ':'))):
            raise PostgresDeployError()
        ids = _command([
            'docker', 'ps', '--all', '--no-trunc', '--filter',
            'label=com.docker.compose.project=pkm-' + cfg.channel,
            '--format', '{{.ID}}',
        ]).splitlines()
        if not ids or len(set(ids)) != len(ids):
            raise PostgresDeployError()
        rows = json.loads(_command(['docker', 'inspect', '--type', 'container', *ids]))
        if not isinstance(rows, list) or len(rows) != len(ids):
            raise PostgresDeployError()
        allowed = {'api', 'worker', 'watcher', 'heimdal-capture-watch', 'companion-ui'}
        snapshots: dict[str, dict[str, Any]] = {}
        environments: dict[str, dict[str, str]] = {}
        environment_unsets: dict[str, tuple[str, ...]] = {}
        selected_destinations: set[str] = set()
        running: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise PostgresDeployError()
            labels = row.get('Config', {}).get('Labels', {})
            service = labels.get('com.docker.compose.service')
            if service not in allowed:
                continue
            if (
                service in snapshots
                or labels.get('com.docker.compose.project') != 'pkm-' + cfg.channel
                or labels.get('com.docker.compose.oneoff', 'False').lower() != 'false'
            ):
                raise PostgresDeployError()
            state = row.get('State', {})
            status = state.get('Status')
            if status not in {'running', 'exited', 'created'}:
                raise PostgresDeployError()
            if status == 'running':
                running.add(service)
            config = row.get('Config', {})
            entries = config.get('Env', [])
            parsed, unset = _installed_container_environment(entries)
            environments[service] = parsed
            environment_unsets[service] = unset
            mounts = row.get('Mounts')
            if not isinstance(mounts, list):
                raise PostgresDeployError()
            selected_mounts = [
                mount for mount in mounts
                if isinstance(mount, dict)
                and mount.get('Type') == 'bind'
                and mount.get('Source') == selected_root
                and mount.get('Destination') in {selected_root, '/app/vault'}
            ]
            if service in {'api', 'worker', 'watcher'}:
                if len(selected_mounts) != 1:
                    raise PostgresDeployError()
                if selected is None and (
                    parsed.get('PKM_ENVIRONMENT') != cfg.channel
                    or parsed.get('VAULT_HOST_ROOT', selected_root) != selected_root
                    or not any(parsed.get(key) for key in (
                        'VAULT_ROOT', 'VAULT_ROOT_' + cfg.channel.upper(), 'WATCHER_VAULT_PATH',
                    ))
                    or any(parsed.get(key) and parsed[key] != selected_mounts[0]['Destination']
                           for key in ('VAULT_ROOT', 'VAULT_ROOT_' + cfg.channel.upper(), 'WATCHER_VAULT_PATH'))
                ):
                    raise PostgresDeployError()
                selected_destinations.add(str(selected_mounts[0]['Destination']))
            snapshots[service] = {
                'id': row.get('Id'),
                'image_id': row.get('Image'),
                'image_ref': config.get('Image'),
                'environment': entries,
                'user': config.get('User'),
                'mounts': row.get('Mounts'),
            }
        existing = set(snapshots)
        if not {'api', 'worker', 'watcher'} <= existing:
            raise PostgresDeployError()
        if (
            require_running_capture
            and _capture_watch_configured(cfg)
            and 'heimdal-capture-watch' not in running
        ):
            raise PostgresDeployError()
        if len(selected_destinations) != 1:
            raise PostgresDeployError()
        container_root = next(iter(selected_destinations))
        if container_root not in {selected_root, '/app/vault'}:
            raise PostgresDeployError()
        vault_overlay = (
            'docker-compose.full-host-vault.yml'
            if container_root == selected_root
            else 'docker-compose.legacy-vault.yml'
        )
        api_environment = environments.get('api')
        if api_environment is None:
            raise PostgresDeployError()
        api_unset_environment = environment_unsets['api']
        for service in ('worker', 'watcher'):
            current = environments.get(service)
            if current is None:
                raise PostgresDeployError()
            for key in (
                'LLM_PROVIDER', 'EMBED_PROVIDER', 'EMBED_MODEL', 'STORE_BACKEND',
                'PKM_ENVIRONMENT', 'VAULT_HOST_ROOT', 'VAULT_ROOT',
                'VAULT_ROOT_DEV', 'VAULT_ROOT_TEST', 'WATCHER_VAULT_PATH',
                'DATABASE_URL', 'DB_DSN',
            ):
                if current.get(key) != api_environment.get(key):
                    raise PostgresDeployError()
        observed_installed_fingerprint = _installed_payload_fingerprint({
            'containers': snapshots,
            'container_root': container_root,
            'vault_overlay': vault_overlay,
        })
        legacy_installed_fingerprints = (
            _legacy_mount_order_fingerprints(
                snapshots,
                container_root=container_root,
                vault_overlay=vault_overlay,
            )
            if allow_legacy_mount_order
            else frozenset()
        )
        canonical_snapshots = {
            service: {
                **snapshot,
                'mounts': _canonical_mount_records(snapshot['mounts']),
            }
            for service, snapshot in snapshots.items()
        }
        installed_payload = {
            'containers': canonical_snapshots,
            'container_root': container_root,
            'vault_overlay': vault_overlay,
        }

        def stable_hash(path: Path) -> str:
            descriptor = None
            try:
                descriptor = os.open(
                    path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                )
                before = os.fstat(descriptor)
                if not stat.S_ISREG(before.st_mode):
                    raise PostgresDeployError()
                chunks = []
                while True:
                    chunk = os.read(descriptor, 1024 * 1024)
                    if not chunk:
                        break
                    chunks.append(chunk)
                after = os.fstat(descriptor)
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
                ):
                    raise PostgresDeployError()
                return hashlib.sha256(b''.join(chunks)).hexdigest()
            except (OSError, ValueError):
                raise PostgresDeployError() from None
            finally:
                if descriptor is not None:
                    os.close(descriptor)

        effective_values = {**defaults_values, **runtime_values}
        runtime_llm = runtime_values.get('LLM_PROVIDER', '')
        effective_values['LLM_PROVIDER'] = runtime_llm or pin_values.get('LLM_PROVIDER', '')
        for key in (
            'LLM_PROVIDER', 'EMBED_PROVIDER', 'EMBED_MODEL', 'STORE_BACKEND',
        ):
            if effective_values.get(key, '') != api_environment.get(key, ''):
                raise PostgresDeployError()
        installed_database = credential_free_database_fields(
            api_environment.get('DATABASE_URL') or api_environment.get('DB_DSN') or '',
        )
        current_database = effective_database_fields(cfg, {})
        for key, value in current_database.items():
            if installed_database.get(key) != value:
                raise PostgresDeployError()

        input_paths = [
            pin_path, runtime_path, defaults_path,
            cfg.root / 'docker-compose.yaml',
            cfg.root / f'docker-compose.{cfg.channel}.yml',
            cfg.root / 'docker-compose.bws.yml',
            cfg.root / vault_overlay,
        ]
        if database_target(credential_free_database_fields(
            api_environment.get('DATABASE_URL') or api_environment.get('DB_DSN') or '',
        )) == 'external':
            input_paths.append(cfg.root / 'docker-compose.bws-external.yml')
        if cfg.channel == 'test':
            input_paths.append(cfg.root / 'docker-compose.test-vault.yml')
        provisional = SourceIdentityRuntimeSnapshot(
            installed_fingerprint='', execution_fingerprint='',
            running_writers=tuple(sorted(running)),
            existing_writers=tuple(sorted(existing)),
            container_root=container_root, vault_overlay=vault_overlay,
            child_environment=tuple(sorted(
                (key, value) for key, value in api_environment.items()
                if key not in _SOURCE_HELPER_IMAGE_OWNED_ENV
            )),
            unset_environment=api_unset_environment,
            host_root=selected_root,
        )

        def resolved_api_environment(payload: dict[str, Any]) -> dict[str, str]:
            raw = payload['services']['api']['environment']
            if not isinstance(raw, dict):
                raise PostgresDeployError()
            resolved = {key: value for key, value in raw.items() if value is not None}
            if any(
                not isinstance(key, str)
                or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key)
                or not isinstance(value, str)
                for key, value in resolved.items()
            ):
                raise PostgresDeployError()
            return resolved

        planned_payload: dict[str, Any] | None = None
        planned_environment: dict[str, str] = {}
        try:
            # A bare ``docker compose run -e NAME`` consults Compose's project
            # interpolation environment when the scrubbed supervisor lacks the
            # name. Ask Compose itself to evaluate fixed presence sentinels so
            # every supported --env-file grammar is covered without parsing or
            # retaining its values (including multiline values).
            if api_unset_environment:
                project_environment_probe = _compose_project_environment_probe(
                    api_unset_environment,
                )
                project_environment = _compose_project_environment_keys(self.compose(
                    'config', '--format', 'json', cutover=selected,
                    source_snapshot=provisional,
                    input_text=project_environment_probe,
                    stdin_compose_file=True,
                ), api_unset_environment)
                if set(api_unset_environment) & project_environment:
                    raise PostgresDeployError()
            compose_payload = json.loads(self.compose(
                'config', '--format', 'json', cutover=selected,
                source_snapshot=provisional,
            ))
            resolved_environment = resolved_api_environment(compose_payload)
            if planned_compose is not None:
                with tempfile.TemporaryDirectory(prefix='yggdrasil-planned-compose-') as directory:
                    planned_files = {name: Path(directory) / name for name in planned_compose}
                    for name, planned_path in planned_files.items():
                        planned_path.write_bytes(planned_compose[name])
                    rendered = json.loads(self.compose(
                        'config', '--format', 'json', cutover=selected,
                        source_snapshot=provisional, planned_files=planned_files,
                    ))
                planned_environment = resolved_api_environment(rendered)
                planned_payload = rendered
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            raise PostgresDeployError() from None
        child_environment = _closed_source_helper_environment(
            api_environment, resolved_environment,
        )
        files = [(str(path), stable_hash(path)) for path in input_paths]
        execution_payload = _source_identity_execution_payload(
            files=files,
            child_environment=child_environment,
            resolved_environment=resolved_environment,
            container_root=container_root,
            vault_overlay=vault_overlay,
            unset_environment=api_unset_environment,
        )
        installation_context = ''
        installation_compose: tuple[tuple[str, str], ...] = ()
        if source_installation:
            # Bind the two managed digests separately from every other input.
            # Both projections use the very same reads and resolved environment.
            managed = {str(cfg.root / name): name for name in (
                'docker-compose.yaml', f'docker-compose.{cfg.channel}.yml',
            )}
            installation_compose = tuple((managed[path], digest) for path, digest in files if path in managed)

            def context_digest(payload: dict[str, Any]) -> str:
                context = {**payload, 'files': [
                    (path, None if path in managed else digest) for path, digest in files
                ]}
                return hashlib.sha256(json.dumps(
                    context, sort_keys=True, separators=(',', ':'),
                ).encode()).hexdigest()

            installation_context = context_digest(execution_payload)
        planned_installation: tuple[str, ...] = ()
        census_fingerprint = retained_state_fingerprint = ''
        if current_state:
            from app.ops.native_source_admission import strict_census

            census_fingerprint, retained_state_fingerprint = strict_census(
                rows, ids=ids, compose=compose_payload, channel=cfg.channel,
                transitioning_writers=transitioning_writers, source_installation=source_installation,
            )
            # Predict the installed result from the same observation, before
            # mutation. Only the planned Compose file contents differ.
            if planned_payload is not None:
                planned_census, _ = strict_census(
                    rows, ids=ids, compose=planned_payload, channel=cfg.channel,
                    transitioning_writers=transitioning_writers, source_installation=True,
                )
                planned_installation = (context_digest(_source_identity_execution_payload(
                    files=files,
                    child_environment=_closed_source_helper_environment(
                        api_environment, planned_environment,
                    ),
                    resolved_environment=planned_environment,
                    container_root=container_root,
                    vault_overlay=vault_overlay,
                    unset_environment=api_unset_environment,
                )), planned_census)
            repeated = _command([
                'docker', 'ps', '--all', '--no-trunc', '--filter',
                'label=com.docker.compose.project=pkm-' + cfg.channel,
                '--format', '{{.ID}}',
            ]).splitlines()
            if sorted(repeated) != sorted(ids):
                raise PostgresDeployError()
        return SourceIdentityRuntimeSnapshot(
            installed_fingerprint=_installed_payload_fingerprint(installed_payload),
            execution_fingerprint=hashlib.sha256(json.dumps(
                execution_payload, sort_keys=True, separators=(',', ':'),
            ).encode()).hexdigest(),
            running_writers=tuple(sorted(running)),
            existing_writers=tuple(sorted(existing)),
            container_root=container_root,
            vault_overlay=vault_overlay,
            child_environment=child_environment,
            unset_environment=api_unset_environment,
            observed_installed_fingerprint=observed_installed_fingerprint,
            legacy_installed_fingerprints=legacy_installed_fingerprints,
            census_fingerprint=census_fingerprint,
            retained_state_fingerprint=retained_state_fingerprint,
            host_root=selected_root,
            installation_context_sha256=installation_context,
            installation_compose=installation_compose,
            planned_installation=planned_installation,
        )

    def channel_lock_owner(self) -> bytes | None:
        """Read a structurally valid channel owner marker without adopting it."""
        path = self.config.root / 'config/deploy' / (self.config.channel + '.env.lock')
        parent_fd = directory_fd = lock_fd = None
        try:
            parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                directory_fd = os.open(
                    path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=parent_fd,
                )
            except FileNotFoundError:
                # The authenticated deployment parent exists, so absence of
                # the channel lock entry is the only proven closed-lock state.
                return None
            directory_info = os.fstat(directory_fd)
            if (
                directory_info.st_uid != os.geteuid()
                or stat.S_IMODE(directory_info.st_mode) != 0o700
                or set(os.listdir(directory_fd)) != {'bws-owner'}
            ):
                raise PostgresDeployError()
            lock_fd = os.open(
                'bws-owner', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory_fd,
            )
            lock_info = os.fstat(lock_fd)
            if (
                not stat.S_ISREG(lock_info.st_mode)
                or lock_info.st_uid != os.geteuid()
                or stat.S_IMODE(lock_info.st_mode) != 0o600
                or lock_info.st_nlink != 1
            ):
                raise PostgresDeployError()
            raw = os.pread(lock_fd, 4097, 0)
            if len(raw) > 4096 or set(os.listdir(directory_fd)) != {'bws-owner'}:
                raise PostgresDeployError()
            return raw
        except Exception:
            raise PostgresDeployError() from None
        finally:
            for descriptor in (lock_fd, directory_fd, parent_fd):
                if descriptor is not None:
                    os.close(descriptor)

    def qualify_authority_cutover(self, plan: DeployPlan) -> None:
        if plan.authority_cutover is None:
            return
        cfg = self.config
        selected = plan.authority_cutover
        selected.validate()
        if plan.channel != cfg.channel:
            raise PostgresDeployError()
        require_cutover_target_config(cfg, selected)
        # Existing stopped/running writer bindings are the source of qualification.
        # Neither Compose creation nor a vault-discovery/default-selection path is used.
        ids = _command(['docker', 'ps', '--all', '--no-trunc', '--filter',
                        'label=com.docker.compose.project=pkm-' + cfg.channel,
                        '--format', '{{.ID}}']).splitlines()
        if not ids or len(set(ids)) != len(ids) or any(not re.fullmatch(r'[0-9a-f]{64}', item) for item in ids):
            raise PostgresDeployError()
        rows = json.loads(_command(['docker', 'inspect', '--type', 'container', *ids]))
        if not isinstance(rows, list) or {row.get('Id') for row in rows} != set(ids) or len(rows) != len(ids):
            raise PostgresDeployError()
        expected_services = {'api', 'worker', 'watcher'}
        if _capture_watch_configured(cfg):
            expected_services.add('heimdal-capture-watch')
        seen: set[str] = set()
        registry_roots: set[str] = set()
        env = self.environment(selected)
        for row in rows:
            labels = row.get('Config', {}).get('Labels', {})
            service = labels.get('com.docker.compose.service')
            if service not in {'api', 'worker', 'watcher', 'heimdal-capture-watch', 'migrate'}:
                continue
            if (service in seen or labels.get('com.docker.compose.project') != 'pkm-' + cfg.channel
                or labels.get('com.docker.compose.oneoff', 'False').lower() != 'false'):
                raise PostgresDeployError()
            seen.add(service)
            config = row['Config']
            entries = config.get('Env', [])
            if not isinstance(entries, list):
                raise PostgresDeployError()
            selectors: dict[str, str] = {}
            for entry in entries:
                if not isinstance(entry, str) or '\x00' in entry:
                    raise PostgresDeployError()
                key, separator, value = entry.partition('=')
                # Docker can retain an optional unset variable as a bare key.
                # Track its presence as empty so duplicates still refuse and it
                # cannot supply a required authority/channel/source selector.
                if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) or key in selectors:
                    raise PostgresDeployError()
                if not separator and (key in {'PKM_ENVIRONMENT', 'VAULT_HOST_ROOT', 'WATCHER_VAULT_PATH', *_CUTOVER_ENV}
                                      or key == 'VAULT_ROOT' or key.startswith('VAULT_ROOT_')):
                    raise PostgresDeployError()
                selectors[key] = value
            if selectors.get('PKM_ENVIRONMENT') != cfg.channel:
                raise PostgresDeployError()
            mounts = row.get('Mounts', [])
            if not isinstance(mounts, list) or any(not isinstance(mount, dict) for mount in mounts):
                raise PostgresDeployError()
            if service == 'migrate':
                # Canonical Alembic/SQL (including representation backfill) has
                # no filesystem content or registry access. Bind the exemption
                # to its producer ownership, entrypoint and actual access, never
                # its name, age or running state alone. Only the managed read-only
                # DB password file may be mounted; code/content overlays refuse.
                if (labels.get('com.agentic-pkm.mvr05.db-role') != 'migration-runner'
                    or config.get('Cmd') != ['/bin/bash', '/app/scripts/run_migrations.sh']
                    or config.get('Entrypoint') not in (None, [])
                    or config.get('WorkingDir') != '/app'
                    or len(mounts) > 1
                    or any(mount.get('Type') != 'bind'
                           or mount.get('Destination') != '/run/secrets/postgres_password'
                           or mount.get('Source') != str(cfg.password_file)
                           or mount.get('RW') is not False for mount in mounts)):
                    raise PostgresDeployError()
                continue
            for destinations, source in (({selected.root, '/app/vault'}, selected.root),
                                         ({'/app/instance-ownership'}, env['INSTANCE_OWNERSHIP_HOST_STATE_DIR'])):
                bound = [mount for mount in mounts if mount.get('Destination') in destinations]
                if len(bound) != 1 or bound[0].get('Type') != 'bind' or bound[0].get('Source') != source:
                    raise PostgresDeployError()
                if source == selected.root:
                    selected_destination = bound[0]['Destination']
            bound = [mount for mount in mounts if mount.get('Destination') == '/app/instance-state']
            if (len(bound) != 1 or bound[0].get('Type') != 'volume'
                or bound[0].get('Name') != 'pkm-' + cfg.channel + '_instance-state'):
                raise PostgresDeployError()
            registry_roots.add(bound[0]['Source'])
            container_roots = [selectors.get(key, '') for key in
                               ('VAULT_ROOT', 'VAULT_ROOT_' + cfg.channel.upper(), 'WATCHER_VAULT_PATH')]
            if (not any(container_roots) or any(value and value != selected_destination for value in container_roots)
                or selectors.get('VAULT_HOST_ROOT', selected.root) != selected.root):
                raise PostgresDeployError()
        if not expected_services <= seen or len(registry_roots) != 1:
            raise PostgresDeployError()
        registry_root = next(iter(registry_roots))
        volume = json.loads(_command(['docker', 'volume', 'inspect', 'pkm-' + cfg.channel + '_instance-state']))
        if (not isinstance(volume, list) or len(volume) != 1
            or volume[0].get('Mountpoint') != registry_root):
            raise PostgresDeployError()
        data = {'channel': cfg.channel, 'selection': {'binding_id': selected.binding_id, 'root': selected.root,
                                                   'ownership_root': selected.ownership_root},
                'registry_path': 'vault-registry.md'}
        # Registry/ledger are owned by the Compose runtime, not root. No protected
        # input is placed on argv or returned in the child/status diagnostics.
        # Docker's host volume ancestry is root-private even when the mounted
        # registry directory/files belong to the runtime UID. Open only this
        # already-qualified directory as supervisor, then let that UID read its
        # existing view through the inherited descriptor. No permissions/groups,
        # content mounts or storage-mutation capability are added.
        registry_directory = Path(registry_root) / 'agentic-pkm'
        if any(path.is_symlink() for path in (registry_directory, *registry_directory.parents)):
            raise PostgresDeployError()
        descriptor = os.open(registry_directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if info.st_uid != cfg.uid or stat.S_IMODE(info.st_mode) != 0o700:
                raise PostgresDeployError()
            result = subprocess.run([sys.executable, '-c',
                'import json,os,sys; from app.ops.postgres_deploy_linux import require_existing_authority_binding; '
                'sys.path=[path for path in sys.path if path]; '
                'os.fchdir(int(sys.argv[1])); require_existing_authority_binding(json.load(sys.stdin))',
                str(descriptor)],
                input=json.dumps(data), text=True, cwd=cfg.root, pass_fds=(descriptor,),
                env={'PATH': os.defpath, 'PYTHONPATH': str(Path(__file__).resolve().parents[2]),
                     'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONNOUSERSITE': '1'},
                user=cfg.uid, group=cfg.gid, extra_groups=[], capture_output=True, check=False, timeout=30)
            current = registry_directory.stat()
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise PostgresDeployError()
        finally:
            os.close(descriptor)
        if result.returncode:
            raise PostgresDeployError()

    def select_active_plan(self, plan: DeployPlan) -> DeployPlan:
        self.validate_plan(plan)
        capture = _capture_watch_configured(self.config)
        migration = (_raw_representation_migration_pending(self.config, plan.revision, automatic=True)
                     if plan.automatic else _raw_representation_migration_pending(self.config, plan.revision))
        # New host plans carry the dedicated YouTube consumers explicitly.
        # Historical terminal plans remain readable and selectable without
        # rewriting their consumer list or replaying their effects.
        selected = list(plan.consumers)
        if capture:
            selected.append('heimdal-capture-watch')
        if migration:
            selected.append('heimdal-raw-migrate')
        candidate = tuple(selected)
        if self.active_consumers is not None and (
            self.active_consumers != candidate
            or self.capture_watch_configured != capture
            or self.raw_migration_pending != migration
            or self.active_revision != plan.revision
            or self.activation_scope != plan.activation_scope
        ):
            raise PostgresDeployError()
        self.active_consumers = candidate
        self.active_revision = plan.revision
        self.capture_watch_configured = capture
        self.raw_migration_pending = migration
        self.activation_scope = plan.activation_scope
        return DeployPlan(plan.channel, plan.revision, plan.services, candidate, plan.ack_forward_only,
                          plan.image_digest, plan.automatic, plan.authority_cutover, plan.promotion_plan,
                          plan.principal_cutover, plan.activation_scope)

    def require_promotion_admission(self, plan: DeployPlan) -> None:
        if plan.channel == 'prod':
            # Shared by supervised preparation (including first-init bootstrap)
            # and worker preflight, before selection or any credential read.
            from app.release_channels.stable_promotion import authorize_promotion

            plan.validate()
            if plan.promotion_plan is None or plan.image_digest is None:
                raise PostgresDeployError()
            authorize_promotion(Path(plan.promotion_plan), phase='deploy', source_repo=self.config.root,
                                candidate_sha=plan.revision, image_digest=plan.image_digest)

    def preflight(self, plan: DeployPlan) -> str:
        self.require_promotion_admission(plan)
        selected_plan = self.select_active_plan(plan)
        values = vm_selected_values(selected_plan, self.config.reader())
        passwords = {value['postgres.password'] for consumer, value in values.items() if consumer in DATABASE_CONSUMERS}
        if len(passwords) != 1:
            raise PostgresDeployError()
        candidate = next(iter(passwords))
        if self.password is not None and candidate != self.password:
            raise PostgresDeployError()
        self.password = candidate
        self.consumer_values = values
        self.environment()
        return candidate

    def local_database(self) -> bool:
        self.environment()
        fields = self.database_fields or {}
        return database_target(fields) == 'local'

    def initialized(self) -> bool:
        cfg = self.config
        if not self.local_database():
            # Local PGDATA cannot prove an external target empty. Require actual
            # auth, forbid bootstrap, and never start/stop the unrelated local DB.
            return True
        # Inspect the actual existing named-volume source without creating one.
        volume = {'dev': 'pkm-dev_pgdata-dev', 'test': 'pkm-test_pgdata', 'prod': 'pkm-prod_pgdata'}[cfg.channel]
        observed = _command(['docker', 'volume', 'inspect', '--format', '{{.Mountpoint}}', volume]).strip()
        if Path(observed) != cfg.data_directory or not cfg.data_directory.is_dir():
            raise PostgresDeployError()
        existing = self.compose('ps', '--all', '-q', 'db').strip()
        if existing:
            if not re.fullmatch(r'[0-9a-f]{12,64}', existing):
                raise PostgresDeployError()
            mounts = json.loads(_command(['docker', 'inspect', '--format', '{{json .Mounts}}', existing]))
            selected = [mount for mount in mounts if mount.get('Destination') == '/var/lib/postgresql/data']
            if len(selected) != 1 or selected[0].get('Name') != volume or Path(selected[0].get('Source', '')) != cfg.data_directory:
                # Never redirect existing anonymous/test or foreign channel data.
                raise PostgresDeployError()
        entries = list(cfg.data_directory.iterdir())
        if not entries:
            # The image initializes only this exact role/database. A different
            # user, database, or connection option needs proof even on empty data.
            expected = {'host': 'db', 'port': '5432', 'user': 'app',
                        'dbname': {'dev': 'app_dev', 'test': 'app_test', 'prod': 'app'}[cfg.channel]}
            return self.database_fields != expected
        if not (cfg.data_directory / 'PG_VERSION').is_file():
            raise PostgresDeployError()
        return True

    def materialize(self, password: str) -> None:
        self.source.materialize(password)

    def database_running(self) -> bool:
        output = self.compose('ps', '--status', 'running', '-q', 'db').strip()
        if output and not re.fullmatch(r'[0-9a-f]{12,64}', output):
            raise PostgresDeployError()
        return bool(output)

    def start_database_only(self) -> None:
        self.source.verify()
        self.compose('up', '-d', '--wait', '--wait-timeout', '60', '--no-deps', 'db')

    def authenticate(self) -> None:
        cfg = self.config
        # Resolve through the same producer/alias boundary used by Compose, then
        # translate only the known Compose-db endpoint to its host-published port.
        # hostaddr preserves the original host for TLS identity verification.
        self.environment()
        fields = host_database_fields(self.database_fields or {},
                                      published_port={'dev': 15433, 'test': 15434, 'prod': 15432}[cfg.channel])
        password_authenticate({'DATABASE_PASSWORD_FILE': str(cfg.password_file),
                               'DATABASE_URL': _database_url(fields)})

    def stop_database(self) -> None:
        self.compose('stop', 'db')
        if self.database_running():
            raise PostgresDeployError()

    def _reclaim_image_cache(self, plan: DeployPlan) -> None:
        """Delete app images that no container uses after a successful DEV/TEST deploy.

        Owner rule 2026-12-08: never keep old images. The registry still has them.
        Best effort: nothing here may fail the deploy (#6736).
        """
        if not plan.automatic or plan.channel not in {'dev', 'test'} or self.lock_fd is None:
            return
        from app.ops.pg_acceptance import IMAGE_REPOSITORY

        removed = refused = 0
        reason = 'image_inventory_unavailable'
        try:
            listed = set(_command(
                ['docker', 'image', 'ls', '--quiet', '--no-trunc', '--filter', 'reference=' + IMAGE_REPOSITORY],
                timeout=_IMAGE_CLEANUP_TIMEOUT_SECONDS).split())
            containers = _command(['docker', 'ps', '--all', '--quiet', '--no-trunc'],
                                  timeout=_IMAGE_CLEANUP_TIMEOUT_SECONDS).split()
            used = set(_command(['docker', 'container', 'inspect', '--format', '{{.Image}}', *containers],
                                timeout=_IMAGE_CLEANUP_TIMEOUT_SECONDS).split()) if containers else set()
            # The deploy just started this image. If it is not among the used
            # ones, the two lists cannot be compared, so delete nothing.
            if not listed & used:
                reason = 'running_image_unproven'
                raise PostgresDeployError()
            for image_id in sorted(listed - used):
                try:
                    # No --force: Docker itself refuses an image that a container
                    # started using, or that another repository also names.
                    _command(['docker', 'image', 'rm', '--no-prune', image_id],
                             timeout=_IMAGE_CLEANUP_TIMEOUT_SECONDS)
                    removed += 1
                except Exception:
                    refused += 1
            message = f'unused app images removed: removed={removed} refused={refused}'
        except Exception:
            message = f'unused app image cleanup skipped: reason={reason}'
        _emit_native_diagnostic((
            f'PRIORITY=6\nSYSLOG_IDENTIFIER=yggdrasil-bws-deploy\nMESSAGE={message}\n'
        ).encode('ascii'))

    def activate(self, plan: DeployPlan) -> None:
        plan.validate()
        if (self.lock_fd is None or set(plan.services) != set(DATABASE_CONSUMERS.values())
            or self.active_consumers is None):
            raise PostgresDeployError()
        self.source.verify()
        env = self.environment(plan.authority_cutover) if plan.authority_cutover else self.environment()
        if plan.channel in {'dev', 'test'} and plan.image_digest is not None:
            _bind_nonproduction_image_endpoint(env)
        # A supervisor environment variable is ambient to every operation. Only
        # the persisted request may authorize this one deployment's migration.
        env.pop('DEPLOY_ACK_FORWARD_ONLY', None)
        env['BWS_DEPLOY_LOCK_FD'] = str(self.lock_fd)
        receipt = self.config.journal.read()
        if (receipt is None or receipt.stage != 'activating'
            or (plan.authority_cutover is not None or plan.principal_cutover)
            and receipt.operation_id != self.operation_id):
            raise PostgresDeployError()
        if plan.authority_cutover is not None or plan.principal_cutover:
            self.config.journal.bind_request(receipt.operation_id, plan, False)
        self.qualify_authority_cutover(plan)
        if plan.authority_cutover is not None:
            env.update(zip(_CUTOVER_ENV, (plan.authority_cutover.binding_id, plan.authority_cutover.root)))
        env['BWS_DEPLOY_OPERATION_ID'] = receipt.operation_id
        if plan.principal_cutover:
            env['MVR03_PRINCIPAL_CUTOVER'] = '1'
        # Only declared consumer bindings are handed to Compose, as private
        # tmpfs env-file handles. No value is copied to this process environment.
        from app.ops.host_secret_contract import load_host_secret_contract
        contract = load_host_secret_contract()
        paths = []
        handles = {'heimdal-api-ingress': 'HOST_SECRET_RUNTIME_ENV_FILE_API',
                   'heimdal-capture-watch': 'HOST_SECRET_RUNTIME_ENV_FILE',
                   'heimdal-raw-migrate': 'BWS_MIGRATE_SECRET_ENV_FILE'}
        if (
            youtube_runtime_consumers(plan.channel)
            and set(youtube_runtime_consumers(plan.channel)) <= set(self.active_consumers)
        ):
            handles.update({
                'youtube-runtime-api': 'YOUTUBE_RUNTIME_ENV_FILE_API',
                'youtube-runtime-watcher': 'YOUTUBE_RUNTIME_ENV_FILE_WATCHER',
            })
        try:
            for consumer, handle in handles.items():
                values = self.consumer_values.get(consumer)
                if values is None:
                    if consumer in self.active_consumers:
                        raise PostgresDeployError()
                    values = {}
                if consumer.startswith('youtube-runtime-'):
                    values = {
                        secret: value for secret, value in values.items()
                        if secret.startswith('youtube.')
                    }
                path = self.config.source_directory / (consumer + '.env')
                _retire_stale_consumer_handle(path)
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                paths.append(path)
                with os.fdopen(descriptor, 'w') as stream:
                    for secret, value in values.items():
                        binding = contract.binding_for(secret)
                        rendered = _compose_env_value(value) if consumer.startswith('youtube-runtime-') else value
                        stream.write(binding + '=' + rendered + '\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                env[handle] = str(path)
            # Existing deployment owns image, pin, migration and writer semantics.
            argv = ['bash', str(self.config.root / 'scripts/deploy_channel.sh'),
                    'deploy', plan.channel, plan.revision]
            if plan.ack_forward_only:
                argv.append('--ack-forward-only')
            if plan.image_digest:
                argv += ['--image-digest', plan.image_digest]
            if plan.promotion_plan:
                argv += ['--promotion-plan', plan.promotion_plan]
            if plan.activation_scope != 'full':
                argv += ['--activation-scope', plan.activation_scope]
            if plan.automatic:
                argv.append('--automatic')
            _command(argv, cwd=self.config.root, env=env, pass_fds=(self.lock_fd,),
                     deploy_diagnostics=True,
                     retain_source_failure=lambda reason: self.config.journal.record_source_failure(
                         receipt.operation_id, plan.revision, reason),
                     retain_deploy_failure=lambda stage, step: self.config.journal.record_deploy_failure(
                         receipt.operation_id, stage, step),
                     retain_deploy_output=lambda lines: self.config.journal.record_deploy_output(
                         receipt.operation_id, lines))
        finally:
            for path in paths:
                path.unlink()
        self._reclaim_image_cache(plan)

    def _pg_runner(self, operation_id: str, plan: DeployPlan) -> Any:
        from app.ops.acceptance_memory import AcceptanceMemoryError, load_policy
        from app.ops.pg_acceptance_runner import PgAcceptanceRunner
        if (not plan.automatic or self.config.channel != plan.channel
            or plan.image_digest is None or self.operation_id not in {None, operation_id}):
            raise PostgresDeployError()
        try:
            memory_policy = load_policy(plan.channel)
        except AcceptanceMemoryError:
            logging.getLogger(__name__).error('acceptance_memory_policy_invalid channel=%s profile=pg', plan.channel)
            raise PostgresDeployError() from None
        return PgAcceptanceRunner(self.config.root, self.config.journal.directory,
                                  sha=plan.revision, digest=plan.image_digest,
                                  channel=plan.channel, operation_id=operation_id,
                                  deadline_signal=_emit_pg_deadline, memory_policy=memory_policy,
                                  failure_signal=_emit_pg_failures)

    def verify(self, operation_id: str, plan: DeployPlan) -> dict[str, Any]:
        receipt = self.config.journal.read()
        if (self.lock_fd is None or receipt is None or receipt.operation_id != operation_id
            or receipt.stage != 'verifying'):
            raise PostgresDeployError()
        return self._pg_runner(operation_id, plan).verify()

    def cleanup_verification(self, operation_id: str, plan: DeployPlan) -> None:
        self._pg_runner(operation_id, plan).cleanup()

    def qualify_web(self, operation_id: str) -> dict[str, Any]:
        """Fixed optional disposable proof for an already committed native image.

        No plan, command or profile is supplied by the caller. This readback
        does not rewrite PG, deployment, channel-health or parent acceptance.
        """
        from app.ops.native_web_acceptance_runner import NativeWebRunner
        if self.lock_fd is None or self.operation_id != operation_id:
            raise NativeWebRefusal('expected_committed_native_operation_required')
        proof = self._web_admission(operation_id)
        # Read only the two already-governed selectors. Never forward a channel
        # env file, its credentials or ambient caller TTS values to the image.
        runtime_path = _runtime_env_file_path(self.config.runtime_env_file)
        selectors: dict[str, str] = {}
        for line in runtime_path.read_text().splitlines():
            key, separator, value = line.partition('=')
            if separator and key in {'TTS_ENABLED', 'TTS_HOST_ROOT'}:
                if key in selectors:
                    raise NativeWebRefusal('selected_tts_configuration_ambiguous')
                selectors[key] = value
        root = Path(selectors.get('TTS_HOST_ROOT', ''))
        if selectors.get('TTS_ENABLED') != 'true' or not root.is_absolute() or not root.is_dir():
            raise NativeWebRefusal('selected_local_tts_unavailable')
        if root.is_relative_to(self.config.root.resolve()) or any(p.is_symlink() for p in (root, *root.parents)):
            raise NativeWebRefusal('selected_tts_source_unqualified')
        ensure_candidate_object(self.config, proof['source_sha'])
        result = NativeWebRunner(self.config.root, self.config.journal.directory,
                                 sha=proof['source_sha'], digest=proof['image_digest'],
                                 channel=self.config.channel, operation_id=operation_id, tts_root=root).verify()
        # Separate derived evidence, deliberately outside the deployment receipt.
        directory = self.config.journal.directory / 'native-web-results'
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or directory.is_symlink() or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
            raise NativeWebRefusal('web_evidence_directory_unqualified')
        path = directory / (self.config.channel + '-' + operation_id + '-' + result['resource_generation'] + '.json')
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(result, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return result

    def _web_admission(self, operation_id: str) -> dict[str, Any]:
        from app.ops.pg_acceptance import require_pass
        if self.config.channel not in {'dev', 'test'} or str(UUID(operation_id)) != operation_id:
            raise NativeWebRefusal('expected_committed_native_operation_required')
        receipt = self.config.journal.read()
        if (receipt is None or receipt.operation_id != operation_id or receipt.terminal_result != 'committed'
            or receipt.pg_acceptance is None):
            raise NativeWebRefusal('expected_committed_native_operation_required')
        proof = receipt.pg_acceptance
        require_pass(proof, proof['source_sha'], proof['image_digest'], self.config.channel, operation_id)
        request = _private_json(self.config.journal.directory / (self.config.channel + '.request.json'))
        raw = request.get('plan', {})
        plan = DeployPlan(self.config.channel, proof['source_sha'], tuple(raw.get('services', ())),
                          tuple(raw.get('consumers', ())), False, proof['image_digest'], True)
        if set(request) != {'operation_id', 'plan', 'bootstrap'} or request['bootstrap'] is not False:
            raise NativeWebRefusal('native_request_identity_mismatch')
        self.config.journal.bind_request(operation_id, plan, False)
        return proof

    def run_web_qualification(self, operation_id: str) -> dict[str, Any]:
        """Run/recover this fixed proof under the existing exact channel lock."""
        proof = self._web_admission(operation_id)  # Refuse foreign/prod before any lock/resource effect.
        self.operation_id = operation_id
        profile_owner = self._qualification_owner(WEB_PROFILE)
        path = self.config.root / 'config/deploy' / (self.config.channel + '.env.lock')
        result: dict[str, Any] | None = None
        fresh_identity = None
        if not path.exists():
            if not self._qualification_other_absent(WEB_PROFILE, proof):
                raise NativeWebRefusal('other_qualification_cleanup_unconfirmed')
            # The committed PG receipt predates this disposable attempt; it
            # cannot retire admission after unknown cleanup or no web result.
            with self.channel_lock(journal=self.config.journal, owner_marker=profile_owner, retire_terminal=False):
                if self.lock_fd is None:
                    raise PostgresDeployError()
                directory, owner = path.lstat(), os.fstat(self.lock_fd)
                fresh_identity = (directory.st_dev, directory.st_ino, owner.st_dev, owner.st_ino)
                result = self.qualify_web(operation_id)
                if not isinstance(result, dict) or result.get('cleanup') != 'confirmed':
                    raise PostgresDeployError()
        # An abrupt owner exit can retain native admission. Reuse its existing
        # inode/flock proof; never treat a name/PID or released lock as freeze.
        with self._qualification_reconciliation_lock(profile_owner, proof, allow_legacy=fresh_identity is None) as handle:
            self.lock_fd = handle[3]
            try:
                if fresh_identity is not None:
                    directory, owner = os.fstat(handle[2]), os.fstat(handle[3])
                    if fresh_identity != (directory.st_dev, directory.st_ino, owner.st_dev, owner.st_ino):
                        raise PostgresDeployError()
                receipt = self.config.journal.read()
                if (receipt is None or receipt.operation_id != operation_id
                    or receipt.terminal_result != 'committed' or not self.quiescent()):
                    raise PostgresDeployError()
                if result is None:
                    result = self.qualify_web(operation_id)
                if not isinstance(result, dict) or result.get('cleanup') != 'confirmed':
                    raise PostgresDeployError()
                self.retire_reconciled_channel_lock(handle, expected_owner=profile_owner)
                return result
            finally:
                self.lock_fd = None

    def qualify_journaling(self, operation_id: str) -> dict[str, Any]:
        """Separate fixed TEST extension; no selector, command or provider input."""
        from app.ops.native_journaling_acceptance import private_json
        from app.ops.native_journaling_acceptance_runner import NativeJournalingRunner
        if self.config.channel != 'test' or self.lock_fd is None or self.operation_id != operation_id:
            raise NativeWebRefusal('fixed_test_journaling_invocation_required')
        proof = self._web_admission(operation_id)
        ensure_candidate_object(self.config, proof['source_sha'])
        result = NativeJournalingRunner(self.config.root, self.config.journal.directory,
                                        sha=proof['source_sha'], digest=proof['image_digest'],
                                        channel='test', operation_id=operation_id).verify()
        directory = self.config.journal.directory / 'native-journaling-results'
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700
            or any(path.is_symlink() for path in (directory, *directory.parents))):
            raise NativeWebRefusal('journaling_evidence_directory_unqualified')
        private_json(directory / (operation_id + '-' + result['resource_generation'] + '.json'), result)
        return result

    def run_journaling_qualification(self, operation_id: str) -> dict[str, Any]:
        """Use the existing same-operation channel-lock recovery/retirement seam."""
        if self.config.channel != 'test':
            raise NativeWebRefusal('fixed_test_journaling_invocation_required')
        from app.ops.native_journaling_acceptance import PROFILE
        proof = self._web_admission(operation_id)
        self.operation_id = operation_id
        profile_owner = self._qualification_owner(PROFILE)
        path = self.config.root / 'config/deploy/test.env.lock'
        result: dict[str, Any] | None = None
        fresh_identity = None
        if not path.exists():
            if not self._qualification_other_absent(PROFILE, proof):
                raise NativeWebRefusal('other_qualification_cleanup_unconfirmed')
            with self.channel_lock(journal=self.config.journal, owner_marker=profile_owner, retire_terminal=False):
                if self.lock_fd is None:
                    raise PostgresDeployError()
                directory, owner = path.lstat(), os.fstat(self.lock_fd)
                fresh_identity = (directory.st_dev, directory.st_ino, owner.st_dev, owner.st_ino)
                result = self.qualify_journaling(operation_id)
                if result.get('cleanup') != 'confirmed':
                    raise PostgresDeployError()
        with self._qualification_reconciliation_lock(profile_owner, proof, allow_legacy=fresh_identity is None) as handle:
            self.lock_fd = handle[3]
            try:
                if fresh_identity is not None:
                    directory, owner = os.fstat(handle[2]), os.fstat(handle[3])
                    if fresh_identity != (directory.st_dev, directory.st_ino, owner.st_dev, owner.st_ino):
                        raise PostgresDeployError()
                receipt = self.config.journal.read()
                if (receipt is None or receipt.operation_id != operation_id
                    or receipt.terminal_result != 'committed' or not self.quiescent()):
                    raise PostgresDeployError()
                if result is None:
                    result = self.qualify_journaling(operation_id)
                if result.get('cleanup') != 'confirmed':
                    raise PostgresDeployError()
                self.retire_reconciled_channel_lock(handle, expected_owner=profile_owner)
                return result
            finally:
                self.lock_fd = None

    def _qualification_owner(self, profile: str) -> dict[str, str]:
        if self.operation_id is None:
            raise NativeWebRefusal('expected_committed_native_operation_required')
        return {'kind': 'native-qualification', 'channel': self.config.channel,
                'operation_id': self.operation_id, 'profile_version': profile}

    def _qualification_other_absent(self, profile: str, proof: dict[str, Any]) -> bool:
        """Read-only opposite-profile census; absence is never inferred from quiescence."""
        from app.ops.native_journaling_acceptance import PROFILE
        from app.ops.native_journaling_acceptance_runner import NativeJournalingRunner
        from app.ops.native_web_acceptance_runner import NativeWebRunner
        if profile == WEB_PROFILE and self.config.channel == 'dev':
            return True  # Journaling has no admitted DEV producer.
        if profile not in {WEB_PROFILE, PROFILE} or self.operation_id is None:
            raise NativeWebRefusal('qualification_owner_unqualified')
        runner_type = NativeJournalingRunner if profile == WEB_PROFILE else NativeWebRunner
        other = runner_type(self.config.root, self.config.journal.directory,
            sha=proof['source_sha'], digest=proof['image_digest'], channel=self.config.channel,
            operation_id=self.operation_id)
        if any(path.exists() or path.is_symlink() for path in (other.marker, other.preparing, other.directory)):
            return False
        return all(other._owned(suffix) is None for suffix in ('tests', 'db'))

    @contextmanager
    def _qualification_reconciliation_lock(self, owner: dict[str, str], proof: dict[str, Any], *, allow_legacy: bool
                                         ) -> Iterator[tuple[Path, int, int, int]]:
        # Acquisition fallback only. Never retry a yielded Product operation.
        with ExitStack() as stack:
            try:
                handle = stack.enter_context(self.failed_reconciliation_lock(expected_owner=owner))
            except PostgresDeployError:
                if not allow_legacy:
                    raise  # Never adopt a replacement of this invocation's fresh inode.
                try:
                    handle = stack.enter_context(self.failed_reconciliation_lock())
                except PostgresDeployError:
                    raise NativeWebRefusal('qualification_owner_unqualified') from None
                # Legacy empty owners are adopted only after opposite-profile
                # resource absence is proved under the held inode/flock.
                if not self._qualification_other_absent(owner['profile_version'], proof):
                    raise NativeWebRefusal('other_qualification_cleanup_unconfirmed')
                raw = (json.dumps(owner, sort_keys=True) + '\n').encode()
                if os.pread(handle[3], 4097, 0) or os.pwrite(handle[3], raw, 0) != len(raw):
                    raise PostgresDeployError()
                for descriptor in (handle[3], handle[2], handle[1]):
                    os.fsync(descriptor)
            yield handle

    def _running_one_shots(self) -> bool:
        # Running-only inventory misses a created container that Docker may
        # still start. This census grants no authority to stop any container.
        def inventory() -> tuple[str, ...]:
            output = _command([
                'docker', 'ps', '--all', '--no-trunc', '--filter',
                'label=com.docker.compose.project=pkm-' + self.config.channel,
                '--filter', 'label=com.docker.compose.oneoff=True', '--format', '{{.ID}}',
            ], cwd=self.config.root, timeout=15).strip()
            ids = tuple(output.splitlines()) if output else ()
            if len(set(ids)) != len(ids) or any(re.fullmatch(r'[0-9a-f]{64}', value) is None for value in ids):
                raise PostgresDeployError()
            return tuple(sorted(ids))

        ids = inventory()
        if not ids:
            return bool(inventory())

        def completed_snapshot() -> dict[str, tuple[str, ...]]:
            output = _command([
                'docker', 'inspect', '--type', 'container', '--format',
                '{{.Id}} {{.State.Status}} {{.State.Running}} {{.State.Paused}} '
                '{{.State.Restarting}} {{.State.Pid}}', *ids,
            ], cwd=self.config.root, timeout=15)
            records: dict[str, tuple[str, ...]] = {}
            for line in output.splitlines():
                fields = tuple(line.split())
                if (len(fields) != 6 or fields[0] not in ids or fields[0] in records
                    or fields[1] not in {'exited', 'dead'}
                    or fields[2:] != ('false', 'false', 'false', '0')):
                    raise PostgresDeployError()
                records[fields[0]] = fields[1:]
            if set(records) != set(ids):
                raise PostgresDeployError()
            return records

        # A transition, disappearance during inspection, or unavailable daemon
        # is unknown. Only stable completed state and membership are quiescent.
        first = completed_snapshot()
        return first != completed_snapshot() or inventory() != ids

    def quiescent(self) -> bool:
        # Called by the worker after each synchronous subprocess has been reaped.
        # Docker may still be starting after its CLI returns. Stable long-running
        # services are expected, but daemon-owned one-shot services can outlive
        # the Docker CLI and continue mutating state after their supervisor exits.
        try:
            # `compose ps` can omit `compose run` containers. API service labels
            # alone cannot distinguish a healthy server from the source writer.
            if self._running_one_shots():
                return False
            rows = self.compose('ps', '--all', '--format', 'json').strip()
            if not rows:
                return True
            records = json.loads(rows) if rows.startswith('[') else [json.loads(line) for line in rows.splitlines()]
            return isinstance(records, list) and all(
                isinstance(row, dict)
                and isinstance(row.get('Service'), str) and bool(row['Service'])
                and row.get('State') in {'running', 'exited', 'created'}
                and not (row['Service'] in _ONE_SHOT_COMPOSE_SERVICES and row['State'] == 'running')
                and row.get('Health') not in {'starting'}
                for row in records
            )
        except Exception:
            return False

    def recovery_quiescent(self) -> bool:
        """Require a stable stopped census for every TEST state writer."""
        writers = {
            'api', 'worker', 'watcher', 'heimdal-capture-watch',
            'instance-state-init', 'migrate',
        }
        try:
            if self._running_one_shots():
                return False
            rows = self.compose('ps', '--all', '--format', 'json').strip()
            records = (
                [] if not rows else json.loads(rows)
                if rows.startswith('[') else [json.loads(line) for line in rows.splitlines()]
            )
            if not isinstance(records, list):
                return False
            snapshots = []
            for row in records:
                if (not isinstance(row, dict) or not isinstance(row.get('Service'), str)
                        or row.get('State') not in {'running', 'exited', 'created'}
                        or row.get('Health') == 'starting'):
                    return False
                snapshots.append((row['Service'], row['State'], row.get('Health')))
                if row['Service'] in writers and row['State'] == 'running':
                    return False
            # Refuse a transition at the effect boundary rather than trusting
            # one instantaneous Compose response.
            second = self.compose('ps', '--all', '--format', 'json').strip()
            second_records = (
                [] if not second else json.loads(second)
                if second.startswith('[') else [json.loads(line) for line in second.splitlines()]
            )
            return snapshots == [
                (row.get('Service'), row.get('State'), row.get('Health'))
                for row in second_records
            ]
        except Exception:
            return False

    def recover_source_terminal(self, operation_id: str, plan: DeployPlan) -> None:
        """Observe a retained completed source one-shot, never replay it.

        Caller holds the same-ID reconciliation lock and has proved all
        one-shots quiescent. Absence creates no source-failure inference.
        """
        from app.ops.native_source_bootstrap import quiesce_owned_container, source_terminal_reason
        receipt = self.config.journal.read()
        if (receipt is None or receipt.operation_id != operation_id
            or receipt.stage not in {'activating', 'verifying', 'failed'}
            or self.config.journal.bound_plan(operation_id) != plan):
            raise PostgresDeployError()
        name = f'pkm-{plan.channel}-source-bootstrap-{operation_id}'

        def retain(status: int, oom: bool) -> None:
            reason = receipt.source_failure or source_terminal_reason(status, oom_killed=oom)
            if reason:
                self.config.journal.record_source_failure(operation_id, plan.revision, reason)

        if not quiesce_owned_container(plan.channel, name, operation_id, plan.revision,
                                       observe_terminal=retain, docker_command=_command):
            raise PostgresDeployError()

    def _test_recovery_disposition_path(self, request: TestRecoveryRequest) -> Path:
        request.validate()
        directory = self.config.journal.directory
        if (not directory.is_absolute() or directory.is_symlink()
                or any(parent.is_symlink() for parent in (directory, *directory.parents))):
            raise PostgresDeployError()
        source_operation_id = request.source_operation_id or request.failed_operation_id
        return directory / ('test-source-recovery-' + source_operation_id + '.json')

    def _read_test_recovery_disposition(self, request: TestRecoveryRequest) -> dict[str, Any] | None:
        path = self._test_recovery_disposition_path(request)
        try:
            raw = _private_json(path)
        except FileNotFoundError:
            return None
        source_operation_id = request.source_operation_id or request.failed_operation_id
        source_plan = (
            request.source_plan
            if request.source_operation_id is not None else request.plan
        )
        if source_plan is None:
            raise PostgresDeployError()
        expected = {
            'schema': 'test-source-recovery.v1',
            'channel': 'test',
            'failed_operation_id': source_operation_id,
            'revision': source_plan.revision,
            'image_digest': source_plan.image_digest,
            'authority_cutover': {
                'binding_id': request.authority_cutover.binding_id,
                'root': request.authority_cutover.root,
                'ownership_root': request.authority_cutover.ownership_root,
            },
        }
        if (set(raw) != set(expected) | {'state'}
            or any(raw.get(key) != value for key, value in expected.items())
            or raw.get('state') not in {'prepared', 'complete'}):
            raise PostgresDeployError()
        return raw

    def _write_test_recovery_disposition(self, request: TestRecoveryRequest, state: str) -> None:
        if request.source_operation_id is not None:
            raise PostgresDeployError()
        if state not in {'prepared', 'complete'}:
            raise PostgresDeployError()
        path = self._test_recovery_disposition_path(request)
        directory = path.parent
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.stat()
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PostgresDeployError()
        prior = self._read_test_recovery_disposition(request)
        if prior is not None and prior.get('state') == state:
            return
        payload = {
            'schema': 'test-source-recovery.v1',
            'channel': 'test',
            'state': state,
            'failed_operation_id': request.failed_operation_id,
            'revision': request.plan.revision,
            'image_digest': request.plan.image_digest,
            'authority_cutover': {
                'binding_id': request.authority_cutover.binding_id,
                'root': request.authority_cutover.root,
                'ownership_root': request.authority_cutover.ownership_root,
            },
        }
        descriptor, temporary_name = tempfile.mkstemp(
            dir=directory, prefix='.' + path.name + '.', text=True
        )
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                json.dump(payload, stream, sort_keys=True)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)

    def _test_recovery_remove_volume(self, name: str) -> None:
        if not re.fullmatch(r'pkm-test_(?:pgdata|instance-state|runtime-tmp)', name):
            raise PostgresDeployError()
        listed = _command(['docker', 'volume', 'ls', '--quiet', '--filter', 'name=^' + name + '$'])
        names = tuple(line for line in listed.splitlines() if line)
        if any(item != name for item in names) or len(names) > 1:
            raise PostgresDeployError()
        if not names:
            return
        rows = json.loads(_command(['docker', 'volume', 'inspect', name]))
        if not isinstance(rows, list) or len(rows) != 1 or rows[0].get('Name') != name:
            raise PostgresDeployError()
        labels = rows[0].get('Labels') or {}
        if (not isinstance(labels, dict)
            or labels.get('com.docker.compose.project') not in {None, 'pkm-test'}):
            raise PostgresDeployError()
        removed = _command(['docker', 'volume', 'rm', name]).splitlines()
        if removed != [name]:
            raise PostgresDeployError()

    def _test_recovery_recreate_empty_pgdata(self) -> None:
        """Recreate the external TEST database volume before recovery completes."""
        name = 'pkm-test_pgdata'
        created = _command([
            'docker', 'volume', 'create',
            '--driver', 'local',
            '--label', 'com.docker.compose.project=pkm-test',
            '--label', 'com.docker.compose.volume=pgdata',
            name,
        ]).strip()
        if created != name:
            raise PostgresDeployError()
        rows = json.loads(_command(['docker', 'volume', 'inspect', name]))
        if (not isinstance(rows, list) or len(rows) != 1 or rows[0].get('Name') != name
            or rows[0].get('Driver') != 'local'):
            raise PostgresDeployError()
        labels = rows[0].get('Labels') or {}
        if (not isinstance(labels, dict)
            or labels.get('com.docker.compose.project') != 'pkm-test'
            or labels.get('com.docker.compose.volume') != 'pgdata'):
            raise PostgresDeployError()
        mountpoint = rows[0].get('Mountpoint')
        data_directory = self.config.data_directory
        if (not isinstance(mountpoint, str) or Path(mountpoint) != data_directory
            or not data_directory.is_dir() or any(data_directory.iterdir())):
            raise PostgresDeployError()

    def reset_test_source_projection(self, request: TestRecoveryRequest) -> DeployReceipt:
        """Reset only derived TEST volumes after an exact failed source projection."""
        request.validate()
        if self.config.channel != 'test':
            raise PostgresDeployError()
        # A recovery reset is deliberately bounded to the managed TEST database.
        # An external DSN would leave the real projection untouched while the
        # local Compose volumes are unrelated; refuse before any journal,
        # service, disposition, or volume mutation in that configuration.
        if not self.local_database():
            raise PostgresDeployError()
        receipt = self.config.journal.read()
        if (receipt is None or receipt.operation_id != request.failed_operation_id
            or receipt.stage not in {'activating', 'failed'}
            or receipt.source_failure not in _TEST_RECOVERY_SOURCE_FAILURE_REASONS):
            raise PostgresDeployError()
        failed_plan = self.config.journal.bound_plan(request.failed_operation_id)
        request.validate_failed_plan(failed_plan)
        disposition = self._read_test_recovery_disposition(request)
        lock_path = self.config.root / 'config/deploy' / 'test.env.lock'
        if disposition is not None and disposition.get('state') == 'complete':
            if lock_path.exists():
                with self.failed_reconciliation_lock() as handle:
                    self.retire_reconciled_channel_lock(handle)
            final = self.config.journal.read()
            if final is None or final.operation_id != request.failed_operation_id \
                    or final.terminal_result != 'failed':
                raise PostgresDeployError()
            return final
        prepared = disposition is not None and disposition.get('state') == 'prepared'
        if not prepared:
            self.qualify_authority_cutover(failed_plan)
        with self.failed_reconciliation_lock() as handle:
            current = self.config.journal.read()
            current_failed_plan = self.config.journal.bound_plan(request.failed_operation_id)
            request.validate_failed_plan(current_failed_plan)
            if (current is None or current.operation_id != request.failed_operation_id
                or current.stage not in {'activating', 'failed'}
                or current_failed_plan != failed_plan):
                raise PostgresDeployError()
            if not self.quiescent():
                raise PostgresDeployError()
            # The prepared disposition is an authenticated durable checkpoint.
            # Once it exists, source containers and the authority qualification
            # inputs may already have been removed; retry the destructive
            # cleanup from that checkpoint instead of re-qualifying absent
            # containers or replaying the source observation.
            if not prepared:
                self.recover_source_terminal(request.failed_operation_id, failed_plan)
                self._write_test_recovery_disposition(request, 'prepared')
            if current.stage != 'failed':
                self.config.journal.write(request.failed_operation_id, 'failed')
            self.compose(
                'stop', 'api', 'worker', 'watcher', 'heimdal-capture-watch',
                'companion-ui', 'db', 'instance-state-init', 'migrate',
            )
            self.compose(
                'rm', '--force', '--stop', 'api', 'worker', 'watcher',
                'heimdal-capture-watch', 'companion-ui', 'db',
                'instance-state-init', 'migrate',
            )
            if not self.quiescent():
                raise PostgresDeployError()
            # Compose declares pgdata as an external volume, so removing it
            # without recreating the exact empty managed volume would make the
            # fresh candidate fail in initialized() before PostgreSQL starts.
            self._test_recovery_remove_volume('pkm-test_pgdata')
            self._test_recovery_recreate_empty_pgdata()
            # Run the same read-only initializer used by the normal candidate
            # path while the exact empty external volume and Compose topology
            # are present.  A true result means the target is not the default
            # bootstrap shape; leave the authenticated recovery checkpoint
            # pending rather than marking a non-bootstrapable reset complete.
            if self.initialized():
                raise PostgresDeployError()
            # Instance-state is durable authority, not a rebuildable projection.
            # A source-recovery reset may only discard the derived runtime
            # scratch volume; deleting the registry volume strands the next
            # candidate because ordinary consumer preflight is intentionally
            # read-only for missing authority.
            for volume in ('pkm-test_runtime-tmp',):
                self._test_recovery_remove_volume(volume)
            self._write_test_recovery_disposition(request, 'complete')
            final = self.config.journal.read()
            if final is None or final.operation_id != request.failed_operation_id \
                    or final.terminal_result != 'failed':
                raise PostgresDeployError()
            self.retire_reconciled_channel_lock(handle)
            return final

    def _test_instance_state_recovery_receipt_path(
        self, request: TestRecoveryRequest,
    ) -> Path:
        request.validate()
        root = Path(request.authority_cutover.ownership_root)
        if (
            not root.is_absolute()
            or root.is_symlink()
            or any(parent.is_symlink() for parent in root.parents)
        ):
            raise PostgresDeployError()
        return root / (
            'test-instance-state-recovery-' + request.failed_operation_id + '.json'
        )

    def _validate_test_instance_state_recovery_authority(
        self, request: TestRecoveryRequest, *, owner_sha: str, proof_sha: str,
        expected_ledger_sha: str | None = None,
    ) -> str:
        """Run the read-only authority preflight before any recovery effect."""
        root = Path(request.authority_cutover.ownership_root)
        try:
            argv = [
                sys.executable, '-m', 'app.instance.runtime',
                'deployment-preflight-missing-test-instance-state-recovery',
                '--host-global-root', str(root),
                '--authority-binding-id', request.authority_cutover.binding_id,
                '--authority-root', request.authority_cutover.root,
                '--owner-receipt-path', str(root / 'legacy-owner-inventory.json'),
                '--expected-owner-receipt-sha256', owner_sha,
                '--quiescence-proof-path', str(root / 'deployment-quiescence-proof.json'),
                '--expected-quiescence-proof-sha256', proof_sha,
            ]
            if expected_ledger_sha is not None:
                argv += ['--expected-ledger-sha256', expected_ledger_sha]
            environment = {
                key: os.environ[key]
                for key in ('HOME', 'USER', 'LOGNAME', 'PATH') if key in os.environ
            }
            result = subprocess.run(
                argv, cwd=self.config.root, env=environment,
                user=self.config.uid, group=self.config.gid, extra_groups=[],
                capture_output=True, text=True, check=False, timeout=30,
            )
            output = json.loads(result.stdout)
            digest = output.get('ledger_sha256') if result.returncode == 0 else None
            if (not isinstance(digest, str) or len(digest) != 64
                    or any(char not in '0123456789abcdef' for char in digest)):
                raise PostgresDeployError()
            return digest
        except Exception:
            raise PostgresDeployError() from None

    def _write_test_instance_state_recovery_receipt(
        self, request: TestRecoveryRequest,
    ) -> tuple[Path, str, str, str]:
        """Bind the explicit reconstruction to terminal reset evidence.

        The receipt is a private recovery checkpoint, not a new authority
        store.  It is written only after the VM journal and completed reset
        disposition match the exact failed operation and candidate request.
        """
        request.validate()
        if request.source_operation_id is None or request.source_plan is None:
            raise PostgresDeployError()
        journal = self.config.journal.read()
        failed_plan = self.config.journal.bound_plan(request.failed_operation_id)
        source_plan = request.source_plan
        disposition = self._read_test_recovery_disposition(request)
        if (
            self.config.channel != 'test'
            or journal is None
            or journal.operation_id != request.failed_operation_id
            or journal.terminal_result != 'failed'
            or failed_plan is None
            or source_plan is None
            or disposition is None
            or disposition.get('state') != 'complete'
        ):
            raise PostgresDeployError()
        request.validate_failed_plan(failed_plan)
        request.validate_source_plan(source_plan)
        root = Path(request.authority_cutover.ownership_root)
        owner = root / 'legacy-owner-inventory.json'
        proof = root / 'deployment-quiescence-proof.json'
        try:
            owner_bytes = owner.read_bytes()
            proof_bytes = proof.read_bytes()
        except OSError:
            raise PostgresDeployError() from None
        owner_sha = hashlib.sha256(owner_bytes).hexdigest()
        proof_sha = hashlib.sha256(proof_bytes).hexdigest()
        ledger_sha = self._validate_test_instance_state_recovery_authority(
            request, owner_sha=owner_sha, proof_sha=proof_sha,
        )
        if not self.recovery_quiescent():
            raise PostgresDeployError()
        path = self._test_instance_state_recovery_receipt_path(request)
        payload = {
            'schema': 'test-instance-state-recovery.v2',
            'channel': 'test',
            'source_operation_id': request.source_operation_id,
            'failed_successor_operation_id': request.failed_operation_id,
            'candidate_revision': request.plan.revision,
            'candidate_image_digest': request.plan.image_digest,
            'authority_cutover': {
                'binding_id': request.authority_cutover.binding_id,
                'root': request.authority_cutover.root,
                'ownership_root': request.authority_cutover.ownership_root,
            },
            'disposition': 'complete',
            'owner_receipt_sha256': owner_sha,
            'quiescence_proof_sha256': proof_sha,
            'ledger_sha256': ledger_sha,
        }
        directory = path.parent
        try:
            info = directory.stat()
            if info.st_uid != self.config.uid or stat.S_IMODE(info.st_mode) != 0o700:
                raise PostgresDeployError()
            if path.exists():
                if _private_recovery_json(path, self.config.uid) != payload:
                    raise PostgresDeployError()
            else:
                descriptor, temporary_name = tempfile.mkstemp(
                    dir=directory, prefix='.' + path.name + '.', text=True,
                )
                temporary = Path(temporary_name)
                try:
                    os.fchmod(descriptor, 0o600)
                    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                        json.dump(payload, stream, sort_keys=True)
                        stream.write('\n')
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, path)
                    # The recovery one-shot first normalizes the mounted
                    # ownership tree for the configured runtime identity. Set
                    # this receipt to that identity now so the subsequent
                    # runtime-UID producer can retry it without a root-only
                    # ownership assumption.
                    os.chown(path, self.config.uid, self.config.gid)
                    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                finally:
                    temporary.unlink(missing_ok=True)
        except OSError:
            raise PostgresDeployError() from None
        return path, owner_sha, proof_sha, ledger_sha

    def reconstruct_missing_test_instance_state(
        self, request: TestRecoveryRequest,
    ) -> dict[str, object]:
        """Run the explicit TEST-only producer before a fresh normal deploy."""
        request.validate()
        if (request.source_operation_id is None or self.config.channel != 'test'
                or not self.local_database() or not self.recovery_quiescent()):
            raise PostgresDeployError()
        # The receipt writer performs the complete read-only owner/ledger
        # authentication before it creates the first durable checkpoint.
        receipt_path, owner_sha, proof_sha, ledger_sha = (
            self._write_test_instance_state_recovery_receipt(request)
        )
        if (not self.recovery_quiescent()
                or self._validate_test_instance_state_recovery_authority(
                    request, owner_sha=owner_sha, proof_sha=proof_sha,
                    expected_ledger_sha=ledger_sha,
                ) != ledger_sha):
            raise PostgresDeployError()
        # A lost named volume is created by Compose with root ownership. Run
        # the existing permission-only one-shot as root before dropping to the
        # runtime identity for the authenticated producer; it creates no
        # registry, ledger, binding, or other authority.
        self.compose(
            'run', '--rm', '--no-deps', '-T', 'instance-state-init',
            cutover=request.authority_cutover,
            candidate=request.plan,
        )
        # The permission-only step must not become a window in which a new
        # writer can start. Re-probe the live Docker census immediately before
        # the state producer, so a deployment that began after reset is denied
        # rather than racing the reconstruction.
        if (not self.recovery_quiescent()
                or self._validate_test_instance_state_recovery_authority(
                    request, owner_sha=owner_sha, proof_sha=proof_sha,
                    expected_ledger_sha=ledger_sha,
                ) != ledger_sha):
            raise PostgresDeployError()
        result = self.compose(
            'run', '--rm', '--no-deps', '-T', '--user', str(self.config.uid),
            'instance-state-init', 'python', '-m', 'app.instance.runtime',
            'deployment-reconstruct-missing-test-instance-state',
            '--channel', 'test',
            '--instance-state-root', '/app/instance-state',
            '--host-global-root', '/app/instance-ownership',
            '--recovery-receipt-path', '/app/instance-ownership/' + receipt_path.name,
            '--failed-operation-id', request.failed_operation_id,
            '--candidate-revision', request.plan.revision,
            '--candidate-image-digest', request.plan.image_digest or '',
            '--authority-binding-id', request.authority_cutover.binding_id,
            '--authority-root', request.authority_cutover.root,
            '--authority-ownership-root', request.authority_cutover.ownership_root,
            '--authority-ownership-mount-root', '/app/instance-ownership',
            '--owner-receipt-path', '/app/instance-ownership/legacy-owner-inventory.json',
            '--expected-owner-receipt-sha256', owner_sha,
            '--quiescence-proof-path', '/app/instance-ownership/deployment-quiescence-proof.json',
            '--expected-quiescence-proof-sha256', proof_sha,
            '--expected-ledger-sha256', ledger_sha,
            '--source-operation-id', request.source_operation_id,
            cutover=request.authority_cutover,
            candidate=request.plan,
        )
        try:
            output = json.loads(result)
        except (TypeError, ValueError, json.JSONDecodeError):
            raise PostgresDeployError() from None
        if (
            not isinstance(output, dict)
            or output.get('schema') != 'test-instance-state-recovery.v2'
            or output.get('channel') != 'test'
            or output.get('activation') != 'inactive_fenced'
            or output.get('request', {}).get('failed_successor_operation_id')
            != request.failed_operation_id
            or output.get('request', {}).get('source_operation_id')
            != request.source_operation_id
            or output.get('ledger_sha256') != ledger_sha
        ):
            raise PostgresDeployError()
        return output

    def release_test_instance_state_recovery_lease(
        self, request: TestRecoveryRequest,
    ) -> dict[str, object]:
        """Release the reconstruction lease after the host checkpoint is durable."""
        request.validate()
        if (
            request.source_operation_id is None
            or self.config.channel != 'test'
            or not self.local_database()
        ):
            raise PostgresDeployError()
        root = Path(request.authority_cutover.ownership_root)
        try:
            receipt = _private_recovery_json(
                self._test_instance_state_recovery_receipt_path(request), self.config.uid,
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            raise PostgresDeployError() from None
        expected_request = {
            'schema': 'test-instance-state-recovery.v2',
            'channel': 'test',
            'source_operation_id': request.source_operation_id,
            'failed_successor_operation_id': request.failed_operation_id,
            'candidate_revision': request.plan.revision,
            'candidate_image_digest': request.plan.image_digest,
            'authority_cutover': {
                'binding_id': request.authority_cutover.binding_id,
                'root': request.authority_cutover.root,
                'ownership_root': request.authority_cutover.ownership_root,
            },
            'disposition': 'complete',
        }
        if any(receipt.get(key) != value for key, value in expected_request.items()):
            raise PostgresDeployError()
        result_path = root / (
            'test-instance-state-recovery-result-' + request.failed_operation_id + '.json'
        )
        try:
            result = _private_recovery_json(result_path, self.config.uid)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            raise PostgresDeployError() from None
        if (
            result.get('schema') != 'test-instance-state-recovery.v2'
            or result.get('channel') != 'test'
            or result.get('activation') != 'inactive_fenced'
            or result.get('request') != receipt
            or result.get('ledger_sha256') != receipt.get('ledger_sha256')
        ):
            raise PostgresDeployError()
        public_lease = root / 'deployment-public/deployment-host-global-lease.json'
        legacy_lease = root / 'deployment-host-global-lease.json'
        public_lease_exists = os.path.lexists(public_lease)
        legacy_lease_exists = os.path.lexists(legacy_lease)
        if not public_lease_exists and not legacy_lease_exists:
            return {
                'channel': 'test', 'released': False,
                'reason': 'already-released-after-reconstruction',
            }
        if (
            not self.recovery_quiescent()
            or not legacy_lease_exists
            or legacy_lease.is_symlink()
            or not legacy_lease.is_file()
            or (public_lease_exists and (
                public_lease.is_symlink() or not public_lease.is_file()
            ))
        ):
            raise PostgresDeployError()
        try:
            owner_path = root / 'legacy-owner-inventory.json'
            owner_bytes = owner_path.read_bytes()
            owner = _private_recovery_json(owner_path, self.config.uid)
            root_lease = _private_recovery_json(legacy_lease, self.config.uid)
            public = (
                _private_recovery_json(public_lease, self.config.uid)
                if public_lease_exists else None
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            raise PostgresDeployError() from None
        cleanup_lease = public if public is not None else root_lease
        cleanup_controller = cleanup_lease.get('controller')
        original_controller = owner.get('controller')
        original_nonce = owner.get('deployment_nonce')
        if (
            hashlib.sha256(owner_bytes).hexdigest()
            != receipt.get('owner_receipt_sha256')
            or not isinstance(original_controller, dict)
            or not isinstance(original_nonce, str)
        ):
            raise PostgresDeployError()
        cleanup_shape = (
            cleanup_lease.get('channel_id') == 'test'
            and cleanup_lease.get('phase') == 'cleanup'
            and isinstance(cleanup_lease.get('result'), dict)
            and cleanup_lease['result'].get('channel') == 'test'
            and isinstance(cleanup_controller, dict)
        )
        if cleanup_shape and (
            cleanup_controller != original_controller
            or cleanup_lease.get('nonce') != original_nonce
        ):
            raise PostgresDeployError()
        if public is None and (
            root_lease.get('schema')
            != 'agentic-pkm.host-deployment-compatibility-block.v1'
            or not cleanup_shape
        ):
            raise PostgresDeployError()
        if public is not None and cleanup_shape:
            if (
                public.get('schema') != 'agentic-pkm.host-deployment-lease.v3'
                or root_lease.get('schema')
                != 'agentic-pkm.host-deployment-compatibility-block.v1'
                or any(
                    root_lease.get(key) != public.get(key)
                    for key in ('channel_id', 'nonce', 'phase', 'controller', 'result')
                )
            ):
                raise PostgresDeployError()
            controller = cleanup_controller
        elif public is not None:
            proof_path = root / 'deployment-quiescence-proof.json'
            try:
                proof_bytes = proof_path.read_bytes()
                proof = _private_recovery_json(proof_path, self.config.uid)
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                raise PostgresDeployError() from None
            if (
                hashlib.sha256(proof_bytes).hexdigest()
                != receipt.get('quiescence_proof_sha256')
                or proof.get('channel_id') != 'test'
            ):
                raise PostgresDeployError()
            controller = proof.get('controller')
        else:
            controller = cleanup_controller
        if (
            not isinstance(controller, dict)
            or set(controller) != {'pid', 'start_token'}
            or not isinstance(controller.get('pid'), int)
            or controller['pid'] <= 0
            or not isinstance(controller.get('start_token'), str)
            or re.fullmatch(r'(?:linux|darwin):[0-9a-f]{64}', controller['start_token']) is None
        ):
            raise PostgresDeployError()
        raw = self.compose(
            'run', '--rm', '--no-deps', '-T', '--user', str(self.config.uid),
            'instance-state-init', 'python', '-m', 'app.instance.runtime',
            'deployment-release', '--channel', 'test',
            '--host-global-root', '/app/instance-ownership',
            '--controller-pid', str(controller['pid']),
            '--controller-start-token', controller['start_token'],
            cutover=request.authority_cutover,
            candidate=request.plan,
        )
        try:
            released = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            raise PostgresDeployError() from None
        if (
            not isinstance(released, dict)
            or released.get('channel') != 'test'
            or released.get('released') is not True
            or released.get('reason') not in {'abandoned-deployment', 'already-in-cleanup'}
        ):
            raise PostgresDeployError()
        return released

    @contextmanager
    def channel_lock(self, *, journal: DeployJournal | None = None,
                     owner_marker: dict[str, str] | None = None,
                     retire_terminal: bool = True, source_admission: Any = None) -> Iterator[None]:
        import fcntl
        path = self.config.root / 'config/deploy' / (self.config.channel + '.env.lock')
        if owner_marker is not None:
            from app.ops.native_journaling_acceptance import PROFILE
            qualification = (owner_marker.get('kind') == 'native-qualification'
                and set(owner_marker) == {'kind', 'channel', 'operation_id', 'profile_version'}
                and owner_marker.get('profile_version') in {WEB_PROFILE, PROFILE}
                and (owner_marker.get('profile_version') != PROFILE or self.config.channel == 'test')
                and journal is not None
                and journal.directory == self.config.journal.directory)
            karakeep = (set(owner_marker) == {'kind', 'channel', 'operation_id'}
                and owner_marker.get('kind') in {'karakeep-deploy', 'karakeep-boot'})
            source_persistence = (
                (set(owner_marker) == {'kind', 'channel', 'operation_id'}
                 or (set(owner_marker) == {'kind', 'channel', 'operation_id', 'producer_kind'}
                     and owner_marker.get('producer_kind') == 'registry'))
                and owner_marker.get('kind') == 'source-identity-persistence'
            )
            source_diagnostic = (
                set(owner_marker) == {'kind', 'channel', 'operation_id'}
                and owner_marker.get('kind') == 'source-identity-diagnostic'
            )
            operator_identity_restoration = (
                set(owner_marker) == {'kind', 'channel', 'operation_id'}
                and owner_marker.get('kind') == 'operator-identity-restoration'
                and self.config.channel == 'dev'
            )
            bws_source_installation = (
                set(owner_marker) == {'kind', 'channel', 'operation_id', 'candidate_sha', 'image_digest'}
                and owner_marker.get('kind') == 'bws-source-installation'
                and re.fullmatch(r'[0-9a-f]{40}', owner_marker.get('candidate_sha', '')) is not None
                and re.fullmatch(r'sha256:[0-9a-f]{64}', owner_marker.get('image_digest', '')) is not None
            )
            if self.config.channel == 'prod' and bws_source_installation:
                from app.ops.bws_installation_admission import InstallationAdmission
                if (type(source_admission) is not InstallationAdmission or retire_terminal
                        or self.config != LinuxConfig.load('prod')
                        or journal is None or journal.directory != self.config.journal.directory
                        or source_admission.operation_id != self.operation_id
                        or source_admission.candidate_sha != owner_marker['candidate_sha']
                        or source_admission.image_digest != owner_marker['image_digest']):
                    raise PostgresDeployError()
                source_admission.require_prod_owner()
            if (journal is None or journal.channel != self.config.channel
                or (self.config.channel not in {'dev', 'test'}
                    and not (self.config.channel == 'prod' and (karakeep or bws_source_installation)))
                or not (
                    qualification or karakeep or source_persistence or source_diagnostic
                    or operator_identity_restoration or bws_source_installation
                )
                or owner_marker['channel'] != self.config.channel
                or owner_marker['operation_id'] != self.operation_id
                or str(UUID(owner_marker['operation_id'])) != owner_marker['operation_id']):
                raise PostgresDeployError()
        # Preserve the existing mkdir admission, including old non-BWS callers.
        path.mkdir(mode=0o700)
        descriptor = None
        try:
            descriptor = os.open(path / 'bws-owner', os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if owner_marker is not None:
                raw = (json.dumps(owner_marker, sort_keys=True) + '\n').encode()
                if os.write(descriptor, raw) != len(raw):
                    raise PostgresDeployError()
                os.fsync(descriptor)
                for directory in (path, path.parent):
                    opened = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        os.fsync(opened)
                    finally:
                        os.close(opened)
            self.lock_fd = descriptor
            yield
        finally:
            self.lock_fd = None
            if descriptor is not None:
                os.close(descriptor)
            if retire_terminal:
                receipt = (journal or self.config.journal).read()
                if receipt and receipt.operation_id == self.operation_id and receipt.terminal_result:
                    if owner_marker is not None:
                        with self.failed_reconciliation_lock(expected_owner=owner_marker) as handle:
                            self.retire_reconciled_channel_lock(handle, expected_owner=owner_marker)
                    else:
                        (path / 'bws-owner').unlink()
                        path.rmdir()
            # Pending or unreadable state retains the mkdir lock as a durable
            # admission refusal. Never clear it merely because this thread ended.

    @contextmanager
    def failed_reconciliation_lock(self, *, expected_owner: dict[str, str] | None = None
                                   ) -> Iterator[tuple[Path, int, int, int]]:
        """Acquire the existing BWS channel lock without creating or changing it."""
        import fcntl

        path = self.config.root / 'config/deploy' / (self.config.channel + '.env.lock')
        parent_fd = directory_fd = lock_fd = None
        try:
            parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            directory_fd = os.open(
                path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
            )
            directory_info = os.fstat(directory_fd)
            names = set(os.listdir(directory_fd))
            if (directory_info.st_uid != os.geteuid() or stat.S_IMODE(directory_info.st_mode) != 0o700
                or names != {'bws-owner'}):
                raise PostgresDeployError()
            lock_fd = os.open(
                'bws-owner', os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
            )
            lock_info = os.fstat(lock_fd)
            if (not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != os.geteuid()
                or stat.S_IMODE(lock_info.st_mode) != 0o600 or lock_info.st_nlink != 1):
                raise PostgresDeployError()
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raw_owner = os.pread(lock_fd, 4097, 0)
            if (expected_owner is None and raw_owner) or (
                expected_owner is not None and raw_owner != (json.dumps(expected_owner, sort_keys=True) + '\n').encode()
            ):
                raise PostgresDeployError()
            if set(os.listdir(directory_fd)) != {'bws-owner'}:
                raise PostgresDeployError()
            yield path, parent_fd, directory_fd, lock_fd
        except UnknownDeployFenceRefused:
            raise
        except Exception:
            raise PostgresDeployError() from None
        finally:
            for descriptor in (lock_fd, directory_fd, parent_fd):
                if descriptor is not None:
                    os.close(descriptor)

    @staticmethod
    def retire_reconciled_channel_lock(
        handle: tuple[Path, int, int, int],
        *, expected_owner: dict[str, str] | None = None,
    ) -> None:
        """Atomically release admission, then remove the detached lock directory."""
        path, parent_fd, directory_fd, lock_fd = handle
        current = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        opened = os.fstat(directory_fd)
        marker = os.stat('bws-owner', dir_fd=directory_fd, follow_symlinks=False)
        held = os.fstat(lock_fd)
        raw_owner = os.pread(lock_fd, 4097, 0)
        if (expected_owner is None and raw_owner) or (
            expected_owner is not None and raw_owner != (json.dumps(expected_owner, sort_keys=True) + '\n').encode()
        ):
            raise PostgresDeployError()
        if ((current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
            or (marker.st_dev, marker.st_ino) != (held.st_dev, held.st_ino)
            or set(os.listdir(directory_fd)) != {'bws-owner'}):
            raise PostgresDeployError()
        tombstone = path.name + '.reconciled-' + uuid4().hex
        os.rename(path.name, tombstone, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
        # A crash from here can leave only a uniquely named, detached directory;
        # it cannot block or be mistaken for the channel's admission lock.
        os.unlink('bws-owner', dir_fd=directory_fd)
        os.fsync(directory_fd)
        os.rmdir(tombstone, dir_fd=parent_fd)
        os.fsync(parent_fd)


class SupervisedOperation:
    """One thread per same-ID request; SSH disconnects cannot cancel its effects."""
    def __init__(self, effects: LinuxEffects, operation_id: str, plan: DeployPlan, bootstrap: bool) -> None:
        self.effects, self.operation_id, self.plan, self.bootstrap = effects, operation_id, plan, bootstrap
        self.effects.operation_id = operation_id
        self.ready = threading.Event()
        self.activation = threading.Event()
        self.finished = threading.Event()
        self.empty = False
        self.failed = False
        self.thread = threading.Thread(target=self._run, daemon=False)

    def _run_locked(self) -> None:
        # A fresh operation may supersede one exact retained terminal from the
        # prior finite profile. Qualification is read-only here; the worker's
        # newly prepared/current receipt remains strictly validated below.
        previous = self.effects.config.journal.read(historical=True)
        if previous and previous.terminal_result is None and (
            previous.operation_id == self.operation_id
            or not self.effects.config.journal.can_admit_request_after_current(
                self.operation_id, previous,
            )
        ):
            raise PostgresDeployError()
        # Refuse invalid host state before even binding a new operation journal.
        if self.plan.channel == 'prod':
            self.effects.require_native_host_configuration(self.plan.revision, self.plan.image_digest, self.plan.activation_scope)
        self.effects.config.journal.bind_request(self.operation_id, self.plan, self.bootstrap, create=True)
        worker = DeployWorker(self.effects.config.journal, self.effects)
        # Coordination only: no pins, writers, volumes or Docker mutation.
        worker.prepare(self.operation_id)
        try:
            # Bootstrap can return ready before DeployWorker.preflight, allowing
            # the host to create its first password. Admit before that boundary.
            self.effects.require_promotion_admission(self.plan)
            self.effects.validate_plan(self.plan)
            selected_plan = self.effects.select_active_plan(self.plan)
        except Exception:
            # Selection is read-only. Persist a terminal refusal before releasing
            # the channel lock so a corrected selector can be retried safely.
            self.effects.config.journal.write(self.operation_id, 'aborted')
            raise
        if self.bootstrap:
            reader = self.effects.config.reader()
            from app.ops.host_secret_bootstrap import _resolve_bws_consumer_values
            from app.ops.host_secret_contract import load_host_secret_contract
            for consumer in selected_plan.consumers:
                if consumer not in DATABASE_CONSUMERS or consumer in youtube_runtime_consumers(self.plan.channel):
                    self.effects.consumer_values[consumer] = _resolve_bws_consumer_values(
                        self.plan.channel, consumer, load_host_secret_contract(), reader
                    )
            if self.effects.initialized():
                raise PostgresDeployError()
            self.empty = True
        else:
            self.effects.preflight(self.plan)
        self.ready.set()
        self.activation.wait()
        receipt = worker.run(self.operation_id, self.plan)
        channel_boot.install_boot_unit_after_commit(
            receipt, self.plan.channel, _command, _emit_native_diagnostic,
        )

    def _run(self) -> None:
        try:
            from app.ops.bws_installation_admission import shared_caller_reservation

            # The request handler may return `pending` while this worker keeps
            # running. Retain the cross-channel shared reservation until every
            # worker effect and its channel-lock cleanup have finished.
            with shared_caller_reservation(self.effects.config.channel):
                with self.effects.channel_lock():
                    try:
                        self._run_locked()
                    except Exception:
                        self.failed = True
                        receipt = self.effects.config.journal.read()
                        if (receipt and receipt.operation_id == self.operation_id
                            and receipt.stage == 'prepared' and self.effects.quiescent()):
                            self.effects.config.journal.write(self.operation_id, 'aborted')
                        # Terminal write remains under the lock, before its cleanup.
        except Exception:
            self.failed = True
        finally:
            self.ready.set()
            self.finished.set()

    def result(self) -> dict[str, Any]:
        self.effects.config.journal.bind_request(self.operation_id, self.plan, self.bootstrap)
        receipt = self.effects.config.journal.read()
        if receipt and receipt.operation_id == self.operation_id and receipt.terminal_result:
            receipt.require_profile(self.plan)
            return {'receipt': receipt.payload()}
        if self.failed:
            if self.plan.authority_cutover is not None or self.plan.principal_cutover:
                return {'pending': True, 'empty': False, 'ready': False}
            raise PostgresDeployError()
        return {'pending': True, 'empty': self.empty, 'ready': self.ready.is_set()}


class DeploymentSupervisor:
    def __init__(self, config: LinuxConfig) -> None:
        self.config = config
        self.operation: SupervisedOperation | None = None
        self.mutex = threading.Lock()
        self.karakeep: Any = None
        self.boot: channel_boot.ChannelBoot | None = None

    def _channel_boot(self, data: dict[str, Any]) -> dict[str, Any]:
        """Start the committed deployment after a reboot, through this one owner."""
        if (set(data) != {'action', 'operation_id'} or type(data['operation_id']) is not str
                or self.config.channel not in channel_boot.CHANNELS
                or str(UUID(data['operation_id'])) != data['operation_id']):
            raise PostgresDeployError()
        operation_id = data['operation_id']
        with self.mutex:
            if self.boot is None or self.boot.operation_id != operation_id:
                if ((self.boot is not None and not self.boot.finished.is_set())
                        or (self.operation is not None and not self.operation.finished.is_set())):
                    raise PostgresDeployError()
                self._require_current_config()
                from app.ops.bws_installation_admission import shared_caller_reservation

                self.boot = channel_boot.ChannelBoot(
                    channel_boot.ChannelBootEffects(
                        self.config, PasswordSource(self.config), _command, _emit_native_diagnostic,
                    ),
                    operation_id, lambda: shared_caller_reservation(self.config.channel),
                )
                self.boot.thread.start()
            selected = self.boot
        return selected.result()

    def channel_boot_alert(self) -> dict[str, Any]:
        """Push one alert for a boot client that never reached `_channel_boot`."""
        with self.mutex:
            boot = self.boot
        # An attempt that is still running or was refused alerts by itself.
        pending = boot is not None and (not boot.finished.is_set() or boot.reason is not None)
        if not pending:
            channel_boot.ChannelBootEffects(
                self.config, None, _command, _emit_native_diagnostic,
            ).alert('start_not_admitted')
        return {'channel_boot_alert': 'already_owned' if pending else 'requested'}

    def _require_current_config(self) -> None:
        current = LinuxConfig.load(self.config.channel)
        if current != self.config:
            raise PostgresDeployError()

    def _reconcile_failed(self, operation_id: str, plan: DeployPlan, bootstrap: bool) -> dict[str, Any]:
        self._require_current_config()
        current = self.config.journal.read(historical=True)
        previous = self.config.journal.operation_receipt(operation_id)
        if previous is None and current is not None and current.operation_id == operation_id:
            previous = current
        if previous is None:
            raise PostgresDeployError()
        # A host upgrade may ask to read back a retained terminal operation
        # using the current channel consumer profile. Preserve the
        # journal-bound historical plan and fingerprint exactly; this branch is
        # read-only and must never bind, clean up, or replay an old operation.
        retained = self.config.journal.operation_request(operation_id)
        historical_plan = _compatible_retained_plan(retained, plan, bootstrap)
        if historical_plan is not None and previous.terminal_result in {'committed', 'aborted'}:
            previous.require_profile(historical_plan, historical=True)
            return {
                'receipt': previous.payload(),
                'historical_plan': historical_plan.payload(),
            }
        if historical_plan is not None:
            previous.require_profile(historical_plan, historical=True)
            # Keep the old request immutable, but use its authenticated plan
            # for all non-terminal recovery and failed-operation cleanup.
            plan = historical_plan
        else:
            self.config.journal.bind_request(operation_id, plan, bootstrap)
            previous.require_profile(plan)
        if previous.terminal_result is not None:
            if current is None or current.operation_id != operation_id:
                # A superseded terminal is historical evidence. Returning it
                # must not inspect, retire, or otherwise affect the current
                # operation's shared channel lock or journal slots.
                response = {'receipt': previous.payload()}
                if historical_plan is not None:
                    response['historical_plan'] = historical_plan.payload()
                return response
            current_request = self.config.journal.current_request(historical=True)
            if current_request is None:
                raise PostgresDeployError()
            bound, current_plan = current_request
            if bound['operation_id'] != operation_id:
                # Request publication precedes the successor's prepared
                # receipt. A crash in that window still makes this terminal
                # historical, so do not inspect the successor's lock.
                response = {'receipt': previous.payload()}
                if historical_plan is not None:
                    response['historical_plan'] = historical_plan.payload()
                return response
            if (not isinstance(current_plan, DeployPlan) or current_plan != plan
                or bound['bootstrap'] != bootstrap):
                raise PostgresDeployError()
        operation = self.operation
        if operation is not None and operation.operation_id != operation_id and (
            not operation.finished.is_set() or operation.thread.is_alive()
        ):
            raise PostgresDeployError()
        if previous.terminal_result is not None:
            if previous.terminal_result == 'failed':
                lock_path = self.config.root / 'config/deploy' / (self.config.channel + '.env.lock')
                try:
                    os.stat(lock_path, follow_symlinks=False)
                except FileNotFoundError:
                    response = {'receipt': previous.payload()}
                    if historical_plan is not None:
                        response['historical_plan'] = historical_plan.payload()
                    return response
                effects = LinuxEffects(self.config)
                with effects.failed_reconciliation_lock() as lock:
                    if plan.automatic:
                        effects.cleanup_verification(operation_id, plan)
                    if not effects.quiescent():
                        raise PostgresDeployError()
                    effects.recover_source_terminal(operation_id, plan)
                    recovered = self.config.journal.read()
                    if (recovered is None or recovered.operation_id != operation_id
                        or recovered.terminal_result != 'failed'):
                        raise PostgresDeployError()
                    previous = recovered
                    effects.retire_reconciled_channel_lock(lock)
            response = {'receipt': previous.payload()}
            if historical_plan is not None:
                response['historical_plan'] = historical_plan.payload()
            return response
        if plan.authority_cutover is not None or plan.principal_cutover:
            # Quiescent services cannot establish the outcome of authority cutover.
            # Preserve the request, journal and admission lock for operator recovery.
            return {'pending': True, 'empty': False, 'ready': False}
        if previous.stage not in {'activating', 'verifying'}:
            raise PostgresDeployError()
        if operation is not None and (
            operation.plan != plan or operation.bootstrap != bootstrap
            or not operation.finished.is_set() or operation.thread.is_alive() or not operation.failed
        ):
            raise PostgresDeployError()
        effects = LinuxEffects(self.config)
        with effects.failed_reconciliation_lock() as lock:
            if plan.automatic:
                effects.cleanup_verification(operation_id, plan)
            if not effects.quiescent():
                raise PostgresDeployError()
            effects.recover_source_terminal(operation_id, plan)
            receipt = self.config.journal.write(operation_id, 'failed')
            effects.retire_reconciled_channel_lock(lock)
        return {'receipt': receipt.payload()}

    def _reconcile_unknown(self, operation_id: str, plan: DeployPlan, bootstrap: bool) -> dict[str, Any]:
        """Fence one unknown ordinary deploy ID without changing channel history."""
        requested_plan = plan
        historical_plan: DeployPlan | None = None

        def refuse(predicate: str) -> NoReturn:
            raise UnknownDeployFenceRefused(predicate)

        try:
            self._require_current_config()
        except Exception:
            refuse('current_configuration_matches')
        if (bootstrap is not False or plan.channel not in {'dev', 'test'}
            or plan.authority_cutover is not None or plan.principal_cutover
            or plan.promotion_plan is not None):
            refuse('request_scope_is_allowed')

        def response(tombstone: dict[str, Any]) -> dict[str, Any]:
            result = {
                'contract': 'native-unknown-deploy-fence.v1',
                'operation_id': operation_id,
                'channel': requested_plan.channel,
                'candidate_sha': requested_plan.revision,
                'image_digest': requested_plan.image_digest or '',
                'plan_sha256': tombstone['plan_sha256'],
                'outcome': 'unknown',
                'native_worker_quiescent_at_fence': True,
                'native_thread_absent_at_fence': True,
                'native_channel_lock_acquired_at_fence': True,
                'native_owned_one_offs_quiescent_at_fence': True,
                'native_replay_fence_durable': True,
            }
            if historical_plan is not None:
                result['historical_plan'] = historical_plan.payload()
            return result

        try:
            request = self.config.journal.operation_request(operation_id)
        except Exception:
            refuse('original_plan_matches_retained_request')
        if request is not None and request[0]['bootstrap'] is not False:
            refuse('original_plan_matches_retained_request')
        if request is not None and request[1] != plan:
            historical_plan = _compatible_retained_plan(request, plan, bootstrap)
            if historical_plan is None:
                refuse('original_plan_matches_retained_request')
            plan = historical_plan

        try:
            existing = self.config.journal.unknown_tombstone(operation_id)
        except Exception:
            refuse('unknown_tombstone_is_valid')
        if existing is not None:
            if existing['plan_sha256'] != self.config.journal.plan_fingerprint(plan):
                try:
                    tombstone_plan = DeployPlan.from_payload(existing['plan'])
                except Exception:
                    refuse('unknown_tombstone_matches_supplied_plan')
                historical = _compatible_retained_plan(
                    ({'bootstrap': False}, tombstone_plan), requested_plan, bootstrap,
                )
                if historical is None:
                    refuse('unknown_tombstone_matches_supplied_plan')
                historical_plan = tombstone_plan
                plan = tombstone_plan
            if existing['plan_sha256'] != self.config.journal.plan_fingerprint(plan):
                refuse('unknown_tombstone_matches_supplied_plan')
            identity = existing['proof']['channel_lock_identity']
            expected_identity = (identity['device'], identity['inode'], identity['changed_ns'])
            # A crash may leave the exact old lock directory after the durable
            # fence. A replacement lock belongs to a later operation and is not
            # part of this retry's cleanup authority.
            lock_path = self.config.root / 'config/deploy' / (self.config.channel + '.env.lock')
            try:
                current = os.stat(lock_path, follow_symlinks=False)
            except FileNotFoundError:
                return response(existing)
            except Exception:
                refuse('channel_lock_identity_is_verifiable')
            if (current.st_dev, current.st_ino, current.st_ctime_ns) != expected_identity:
                return response(existing)
            operation = self.operation
            if operation is not None:
                if not operation.finished.is_set():
                    refuse('worker_is_quiescent')
                if operation.thread.is_alive():
                    refuse('worker_thread_is_absent')
            if operation is not None and operation.operation_id == operation_id:
                if operation.plan != plan or operation.bootstrap is not False:
                    refuse('original_plan_matches_retained_request')
            effects = LinuxEffects(self.config)
            try:
                with effects.failed_reconciliation_lock() as lock:
                    opened = os.fstat(lock[2])
                    if (opened.st_dev, opened.st_ino, opened.st_ctime_ns) != expected_identity:
                        return response(existing)
                    try:
                        quiescent = effects.quiescent()
                    except Exception:
                        refuse('compose_and_owned_one_offs_are_quiescent')
                    if not quiescent:
                        refuse('compose_and_owned_one_offs_are_quiescent')
                    try:
                        effects.retire_reconciled_channel_lock(lock)
                    except Exception:
                        refuse('channel_lock_is_retired')
            except UnknownDeployFenceRefused:
                raise
            except Exception:
                refuse('channel_lock_is_acquired')
            return response(existing)

        try:
            if self.config.journal.operation_receipt(operation_id) is not None:
                refuse('operation_has_no_terminal_receipt')
        except UnknownDeployFenceRefused:
            raise
        except Exception:
            refuse('operation_has_no_terminal_receipt')
        operation = self.operation
        if operation is not None:
            if not operation.finished.is_set():
                refuse('worker_is_quiescent')
            if operation.thread.is_alive():
                refuse('worker_thread_is_absent')
            if operation.operation_id == operation_id and (
                operation.plan != plan or operation.bootstrap is not False
            ):
                refuse('original_plan_matches_retained_request')

        effects = LinuxEffects(self.config)
        try:
            with effects.failed_reconciliation_lock() as lock:
                # Recheck after acquiring the channel fence. The worker releases
                # this same lock immediately before its thread publishes `finished`.
                operation = self.operation
                if operation is not None:
                    if not operation.finished.is_set():
                        refuse('worker_is_quiescent')
                    if operation.thread.is_alive():
                        refuse('worker_thread_is_absent')
                    if operation.operation_id == operation_id and (
                        operation.plan != plan or operation.bootstrap is not False
                    ):
                        refuse('original_plan_matches_retained_request')
                try:
                    quiescent = effects.quiescent()
                except Exception:
                    refuse('compose_and_owned_one_offs_are_quiescent')
                if not quiescent:
                    refuse('compose_and_owned_one_offs_are_quiescent')
                try:
                    request = self.config.journal.operation_request(operation_id)
                except Exception:
                    refuse('original_plan_matches_retained_request')
                if request is not None and request[0]['bootstrap'] is not False:
                    refuse('original_plan_matches_retained_request')
                if request is not None and request[1] != plan:
                    historical_plan = _compatible_retained_plan(request, requested_plan, bootstrap)
                    if historical_plan is None or historical_plan != plan:
                        refuse('original_plan_matches_retained_request')
                lock_info = os.fstat(lock[2])
                lock_identity = (lock_info.st_dev, lock_info.st_ino, lock_info.st_ctime_ns)
                try:
                    tombstone = self.config.journal.fence_unknown(
                        operation_id, plan, channel_lock_identity=lock_identity,
                    )
                except Exception:
                    refuse('durable_replay_fence_is_written')
                try:
                    effects.retire_reconciled_channel_lock(lock)
                except Exception:
                    refuse('channel_lock_is_retired')
        except UnknownDeployFenceRefused:
            raise
        except Exception:
            refuse('channel_lock_is_acquired')
        return response(tombstone)

    def _prove_absence(self, operation_id: str, plan: DeployPlan) -> dict[str, Any]:
        """Return only fixed fields after proving this ID has no native footprint."""
        self._require_current_config()
        previous = self.config.journal.read()
        if (
            previous is None
            or previous.operation_id == operation_id
            or previous.terminal_result not in {'committed', 'aborted', 'failed'}
        ):
            raise PostgresDeployError()
        # The private request must remain exactly bound to the foreign terminal
        # receipt. A missing, malformed, or differently bound request is ambiguous.
        self.config.journal.bound_plan(previous.operation_id)
        if (
            self.config.journal.operation_request(operation_id) is not None
            or self.config.journal.operation_receipt(operation_id) is not None
            or self.config.journal.unknown_tombstone(operation_id) is not None
        ):
            raise PostgresDeployError()
        lock_path = self.config.root / 'config/deploy' / (self.config.channel + '.env.lock')
        try:
            os.stat(lock_path, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise PostgresDeployError()
        operation = self.operation
        if operation is not None and (
            operation.operation_id == operation_id
            or not operation.finished.is_set()
            or operation.thread.is_alive()
        ):
            raise PostgresDeployError()
        return {
            'contract': 'native-deploy-operation-absence.v1',
            'operation_id': operation_id,
            'channel': plan.channel,
            'candidate_sha': plan.revision,
            'image_digest': plan.image_digest or '',
            'native_operation_absent': True,
            'native_worker_absent': True,
            'native_lock_absent': True,
            'native_request_absent': True,
        }

    def _test_recovery_reset(self, data: dict[str, Any]) -> dict[str, Any]:
        """Run the exact, TEST-only derived-state reset behind the VM RPC."""
        self._require_current_config()
        if set(data) != {'action', 'failed_operation_id', 'plan', 'authority_cutover'}:
            raise PostgresDeployError()
        request = TestRecoveryRequest.from_payload({
            'failed_operation_id': data['failed_operation_id'],
            'plan': data['plan'],
            'authority_cutover': data['authority_cutover'],
        })
        if request.plan.channel != self.config.channel:
            raise PostgresDeployError()
        operation = self.operation
        if operation is not None:
            if operation.operation_id != request.failed_operation_id or not operation.finished.is_set():
                raise PostgresDeployError()
        receipt = LinuxEffects(self.config).reset_test_source_projection(request)
        receipt.validate()
        if (receipt.operation_id != request.failed_operation_id
            or receipt.channel != 'test' or receipt.terminal_result != 'failed'):
            raise PostgresDeployError()
        if operation is not None:
            self.operation = None
        return {'receipt': receipt.payload(), 'recovery': 'test-derived-reset-complete'}

    def _test_recovery_reconstruct_instance_state(self, data: dict[str, Any]) -> dict[str, Any]:
        """Run the explicit TEST-only missing-instance-state producer."""
        self._require_current_config()
        if set(data) != {
            'action', 'failed_operation_id', 'source_operation_id',
            'source_plan', 'plan', 'authority_cutover',
        }:
            raise PostgresDeployError()
        request = TestRecoveryRequest.from_payload({
            'failed_operation_id': data['failed_operation_id'],
            'source_operation_id': data['source_operation_id'],
            'source_plan': data['source_plan'],
            'plan': data['plan'],
            'authority_cutover': data['authority_cutover'],
        })
        if request.plan.channel != self.config.channel or self.config.channel != 'test':
            raise PostgresDeployError()
        # Reset and reconstruction are separate RPCs. A fresh deployment may
        # have been admitted in between them; never let reconstruction run
        # while the supervisor owns an active or foreign worker. The exact
        # failed automatic successor may remain as a finished in-memory object
        # after reconciliation, so retire only that terminal same-ID state.
        operation = self.operation
        if operation is not None:
            if (
                request.source_plan is None
                or operation.operation_id != request.failed_operation_id
                or operation.plan != request.source_plan
                or operation.bootstrap
                or not operation.finished.is_set()
                or operation.thread.is_alive()
                or not operation.failed
            ):
                raise PostgresDeployError()
            receipt = self.config.journal.read()
            if (
                receipt is None
                or receipt.operation_id != request.failed_operation_id
                or receipt.terminal_result != 'failed'
            ):
                raise PostgresDeployError()
            self.config.journal.bind_request(
                operation.operation_id, operation.plan, operation.bootstrap,
            )
            receipt.require_profile(operation.plan)
            self.operation = None
        result = LinuxEffects(self.config).reconstruct_missing_test_instance_state(request)
        return {'result': result, 'recovery': 'test-instance-state-reconstructed'}

    def _test_recovery_release_instance_state(self, data: dict[str, Any]) -> dict[str, Any]:
        """Release only the lease authenticated by the completed reconstruction."""
        self._require_current_config()
        if set(data) != {
            'action', 'failed_operation_id', 'source_operation_id',
            'source_plan', 'plan', 'authority_cutover', 'successor_operation_id',
        }:
            raise PostgresDeployError()
        request = TestRecoveryRequest.from_payload({
            'failed_operation_id': data['failed_operation_id'],
            'source_operation_id': data['source_operation_id'],
            'source_plan': data['source_plan'],
            'plan': data['plan'],
            'authority_cutover': data['authority_cutover'],
        })
        if request.plan.channel != self.config.channel or self.config.channel != 'test':
            raise PostgresDeployError()
        successor_operation_id = str(data['successor_operation_id'])
        try:
            if (
                str(UUID(successor_operation_id)) != successor_operation_id
                or successor_operation_id in {
                    request.failed_operation_id, request.source_operation_id,
                }
            ):
                raise PostgresDeployError()
        except (ValueError, TypeError, AttributeError):
            raise PostgresDeployError() from None
        operation = self.operation
        if operation is not None and (
            operation.operation_id != successor_operation_id
            or operation.plan != request.plan
            or operation.bootstrap
            or not operation.finished.is_set()
            or operation.thread.is_alive()
        ):
            raise PostgresDeployError()
        result = LinuxEffects(self.config).release_test_instance_state_recovery_lease(request)
        return {'result': result, 'recovery': 'test-instance-state-released'}

    def request(self, data: dict[str, Any]) -> dict[str, Any]:
        if data.get('action') == 'channel-boot':
            return self._channel_boot(data)
        boot = getattr(self, 'boot', None)
        if boot is not None and not boot.finished.is_set():
            # Boot recovery owns the channel until it ends.
            raise PostgresDeployError()
        if data.get('action') == 'source-installation-profile':
            profile_fields = {'action', 'operation_id', 'candidate_sha', 'image_digest', '_peer_credentials'}
            if (frozenset(data) not in {frozenset(profile_fields),
                                        frozenset(profile_fields | {'caller_source_modules'})}
                    or type(data.get('_peer_credentials')) is not tuple):
                raise PostgresDeployError()
            caller_source_modules = data.get('caller_source_modules')
            operation_id = data['operation_id']
            revision = data['candidate_sha']
            image_digest = data['image_digest']
            peer_credentials = data['_peer_credentials']
            if (type(operation_id) is not str or str(UUID(operation_id)) != operation_id
                    or type(revision) is not str or re.fullmatch(r'[0-9a-f]{40}', revision) is None
                    or type(image_digest) is not str
                    or re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest) is None):
                raise PostgresDeployError()
            from app.ops.bws_installation_admission import require_active_installation_owner

            require_active_installation_owner(
                self.config.channel, operation_id, revision, image_digest,
                peer_credentials=peer_credentials,
            )
            with self.mutex:
                self._require_current_config()
                if ((self.operation is not None and not self.operation.finished.is_set())
                        or self.karakeep is not None):
                    raise PostgresDeployError()
                from app.ops.bws_installation_transaction import loaded_source_profile
                from app.ops.bws_installation_admission import cleanup_must_skip

                if not cleanup_must_skip(self.config.channel):
                    raise PostgresDeployError()

                return {
                    'source_installation_profile': loaded_source_profile(
                        self.config, operation_id=operation_id,
                        candidate_sha=revision, image_digest=image_digest,
                        caller_source_modules=caller_source_modules,
                    ),
                    'supervisor_idle': True,
                    'exec_stop_post_no_write': True,
                }
        if data.get('action') in {'karakeep-acquire', 'karakeep-project'}:
            from app.ops.karakeep_runtime import dispatch

            return dispatch(self.config, data, self._require_current_config)
        if isinstance(data.get('action'), str) and data['action'].startswith('karakeep-'):
            from app.ops.karakeep_deploy import KarakeepEffects, KarakeepSupervisor

            with self.mutex:
                if self.karakeep is None:
                    self.karakeep = KarakeepSupervisor(KarakeepEffects(self.config), self._require_current_config)
            # Karakeep retains this same guard at admission/effect boundaries,
            # inside durable refusal handling for new deploy IDs. Other
            # operations keep the existing fail-closed configuration gate.
            return self.karakeep.request(data)
        if data.get('action') == 'test-recovery-reset':
            with self.mutex:
                return self._test_recovery_reset(data)
        if data.get('action') == 'test-recovery-reconstruct-instance-state':
            with self.mutex:
                return self._test_recovery_reconstruct_instance_state(data)
        if data.get('action') == 'test-recovery-release-instance-state':
            with self.mutex:
                return self._test_recovery_release_instance_state(data)
        if data.get('action') in {'source-identity-persist', 'source-identity-diagnose',
                                  'source-identity-persistence-readback'}:
            diagnostic = data['action'] == 'source-identity-diagnose'
            readback_only = data['action'] == 'source-identity-persistence-readback'
            current_state = data.get('source_mode') == 'current-state'
            source_keys = {
                'action', 'operation_id', 'revision', 'image_digest', 'authority_cutover',
            }
            if frozenset(data) not in {
                frozenset(source_keys), frozenset(source_keys | {'producer_kind'}),
                frozenset(source_keys | {'source_mode', 'cleanup_only'}),
                frozenset(source_keys | {'producer_kind', 'source_mode', 'cleanup_only'}),
            }:
                raise PostgresDeployError()
            try:
                operation_id = str(data['operation_id'])
                revision = str(data['revision'])
                image_digest = str(data['image_digest'])
                selected = AuthorityCutover(**data['authority_cutover'])
                producer_kind = str(data.get('producer_kind', 'vault-alpha'))
                if (
                    str(UUID(operation_id)) != operation_id
                    or re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest) is None
                    or producer_kind not in {'vault-alpha', 'registry'}
                    or (producer_kind == 'vault-alpha' and 'producer_kind' in data)
                    or ('source_mode' in data and not current_state)
                    or ('cleanup_only' in data and type(data['cleanup_only']) is not bool)
                    or (diagnostic and (not current_state or 'producer_kind' in data))
                    or (readback_only and ('source_mode' in data or 'cleanup_only' in data))
                    or (current_state and not diagnostic and producer_kind != 'registry')
                ):
                    raise PostgresDeployError()
            except (ValueError, TypeError, AttributeError):
                raise PostgresDeployError() from None
            with self.mutex:
                self._require_current_config()
                if self.operation is not None and (
                    not self.operation.finished.is_set()
                    or (current_state and self.operation.thread.is_alive())
                ):
                    raise PostgresDeployError()
                if current_state and self.operation is not None:
                    prior = self.config.journal.read()
                    if (prior is None or prior.operation_id != self.operation.operation_id
                        or prior.terminal_result not in {'committed', 'aborted', 'failed'}
                        or self.config.journal.bound_plan(prior.operation_id) != self.operation.plan):
                        raise PostgresDeployError()
                effects = LinuxEffects(self.config)
                if readback_only:
                    return {'source_identity_persistence': effects.readback_source_identity(
                        operation_id, revision, image_digest, selected, producer_kind,
                    )}
                if diagnostic:
                    return {'source_identity_diagnostic': effects.diagnose_source_identity(
                        operation_id, revision, image_digest, selected,
                        cleanup_only=data['cleanup_only'],
                    )}
                receipt = (
                    effects.persist_source_identity(
                        operation_id, revision, image_digest, selected, producer_kind,
                        **({'current_state': True, 'cleanup_only': data['cleanup_only']}
                           if current_state else {}),
                    )
                    if producer_kind == 'registry'
                    else effects.persist_source_identity(
                        operation_id, revision, image_digest, selected,
                    )
                )
                return {'source_identity_persistence': receipt}
        if data.get('action') == 'operator-identity-restore':
            if set(data) != {
                'action', 'operation_id', 'revision', 'image_digest',
                'authority_cutover', 'command', 'resume_unattempted',
            }:
                raise PostgresDeployError()
            try:
                operation_id = str(data['operation_id'])
                revision = str(data['revision'])
                image_digest = str(data['image_digest'])
                selected = AuthorityCutover(**data['authority_cutover'])
                if (
                    str(UUID(operation_id)) != operation_id
                    or re.fullmatch(r'[0-9a-f]{40}', revision) is None
                    or re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest) is None
                    or type(data['resume_unattempted']) is not bool
                ):
                    raise PostgresDeployError()
            except (ValueError, TypeError, AttributeError):
                raise PostgresDeployError() from None
            with self.mutex:
                self._require_current_config()
                if self.config.channel != 'dev' or (
                    self.operation is not None and not self.operation.finished.is_set()
                ):
                    raise PostgresDeployError()
                receipt = LinuxEffects(self.config).restore_operator_source_identity(
                    operation_id, revision, image_digest, selected,
                    data['command'], resume_unattempted=data['resume_unattempted'],
                )
                return {'operator_identity_restoration': receipt}
        if data.get('action') == 'operator-identity-reconcile-unknown-cleanup':
            if set(data) != {
                'action', 'operation_id', 'revision', 'image_digest', 'authority_cutover',
            }:
                raise PostgresDeployError()
            try:
                operation_id = str(data['operation_id'])
                revision = str(data['revision'])
                image_digest = str(data['image_digest'])
                selected = AuthorityCutover(**data['authority_cutover'])
                if (
                    str(UUID(operation_id)) != operation_id
                    or re.fullmatch(r'[0-9a-f]{40}', revision) is None
                    or re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest) is None
                ):
                    raise PostgresDeployError()
            except (ValueError, TypeError, AttributeError):
                raise PostgresDeployError() from None
            with self.mutex:
                self._require_current_config()
                if self.config.channel != 'dev' or (
                    self.operation is not None and not self.operation.finished.is_set()
                ):
                    raise PostgresDeployError()
                receipt = LinuxEffects(
                    self.config,
                ).reconcile_operator_identity_restoration_unknown(
                    operation_id, revision, image_digest, selected,
                )
                return {'operator_identity_restoration_reconciliation': receipt}
        if data.get('action') == 'source-identity-prove-absence':
            binding = _source_absence_binding(data.get('source_request'))
            if set(data) != {'action', 'operation_id', *({'source_request'} if binding else set())}:
                raise PostgresDeployError()
            try:
                operation_id = str(data['operation_id'])
                if str(UUID(operation_id)) != operation_id:
                    raise PostgresDeployError()
            except (ValueError, TypeError, AttributeError):
                raise PostgresDeployError() from None
            with self.mutex:
                self._require_current_config()
                if self.operation is not None and (
                    not self.operation.finished.is_set()
                    or (binding and (self.operation.thread.is_alive()
                                     or self.operation.operation_id == operation_id))
                ):
                    raise PostgresDeployError()
                if binding and self.operation is not None:
                    prior = self.config.journal.read()
                    if (prior is None or prior.operation_id != self.operation.operation_id
                        or prior.terminal_result not in {'committed', 'aborted', 'failed'}
                        or self.config.journal.bound_plan(prior.operation_id) != self.operation.plan):
                        raise PostgresDeployError()
                proof = LinuxEffects(self.config).prove_source_identity_absence(
                    operation_id, **({'source_request': binding} if binding else {}),
                )
                return {'source_identity_absence': proof}
        if set(data) != {'action', 'operation_id', 'plan', 'bootstrap'}:
            if data.get('action') == 'reconcile-unknown':
                raise UnknownDeployFenceRefused('request_scope_is_allowed')
            raise PostgresDeployError()
        try:
            operation_id = str(data['operation_id'])
            if str(UUID(operation_id)) != operation_id or type(data['bootstrap']) is not bool:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            if data['action'] == 'reconcile-unknown':
                raise UnknownDeployFenceRefused('request_scope_is_allowed')
            raise PostgresDeployError() from None
        try:
            plan = DeployPlan.from_payload(data['plan'])
        except Exception:
            if data['action'] == 'reconcile-unknown':
                raise UnknownDeployFenceRefused('supplied_plan_is_valid') from None
            raise
        if (plan.automatic or plan.authority_cutover is not None or plan.principal_cutover) and data['bootstrap']:
            if data['action'] == 'reconcile-unknown':
                raise UnknownDeployFenceRefused('request_scope_is_allowed')
            raise PostgresDeployError()
        if plan.channel != self.config.channel or data['action'] not in {
            'prepare', 'activate', 'join', 'reconcile-failed', 'reconcile-unknown', 'prove-absence'
        }:
            if data['action'] == 'reconcile-unknown':
                raise UnknownDeployFenceRefused('request_scope_is_allowed')
            raise PostgresDeployError()
        with self.mutex:
            if (data['action'] != 'reconcile-unknown'
                and self.config.journal.unknown_tombstone(operation_id) is not None):
                raise PostgresDeployError()
            if data['action'] == 'prove-absence':
                if data['bootstrap'] is not False or not plan.automatic:
                    raise PostgresDeployError()
                return self._prove_absence(operation_id, plan)
            if data['action'] == 'reconcile-failed':
                return self._reconcile_failed(operation_id, plan, data['bootstrap'])
            if data['action'] == 'reconcile-unknown':
                if data['bootstrap'] is not False:
                    raise UnknownDeployFenceRefused('request_scope_is_allowed')
                return self._reconcile_unknown(operation_id, plan, data['bootstrap'])
            terminal = self.config.journal.operation_receipt(operation_id)
            if terminal is not None:
                self.config.journal.bind_request(operation_id, plan, data['bootstrap'])
                terminal.require_profile(plan)
                if terminal.terminal_result == 'failed':
                    return self._reconcile_failed(operation_id, plan, data['bootstrap'])
                return {'receipt': terminal.payload()}
            previous = self.config.journal.read(historical=True)
            retained_request = self.config.journal.operation_request(operation_id)
            if (retained_request is not None
                and (previous is None or previous.operation_id != operation_id)):
                # A fresh-ID predicate applies only to an ID without retained
                # history. Never construct a worker (and its channel lock) for
                # a prior nonterminal request whose terminal evidence is absent.
                raise PostgresDeployError()
            if previous and previous.operation_id == operation_id:
                self.config.journal.bind_request(operation_id, plan, data['bootstrap'])
                if ((plan.authority_cutover is not None or plan.principal_cutover)
                    and previous.terminal_result is None
                    and self.operation is None):
                    return {'pending': True, 'empty': False, 'ready': False}
            if previous and previous.operation_id == operation_id and previous.terminal_result:
                self.config.journal.bind_request(operation_id, plan, data['bootstrap'])
                previous.require_profile(plan)
                if previous.terminal_result == 'failed':
                    # Never expose failed terminal evidence until an interrupted
                    # lock retirement has been completed through the same proof.
                    return self._reconcile_failed(operation_id, plan, data['bootstrap'])
                return {'receipt': previous.payload()}
            if self.operation and self.operation.operation_id != operation_id:
                if not self.operation.finished.is_set():
                    raise PostgresDeployError()
                self.operation = None
            if self.operation is None:
                # A daemon loss without a receipt never authorizes another worker.
                # A new operation may supersede only an exactly fenced predecessor.
                if (data['action'] != 'prepare'
                    or (previous and previous.terminal_result is None
                        and (previous.operation_id == operation_id
                             or not self.config.journal.can_admit_request_after_current(
                                 operation_id, previous,
                             )))):
                    raise PostgresDeployError()
                # The service binds its root-owned channel config at startup.
                # Refuse stale config before admitting a request or starting a worker;
                # the operator can restart the idle service to apply the new config.
                self._require_current_config()
                self.operation = SupervisedOperation(LinuxEffects(self.config), operation_id, plan, data['bootstrap'])
                self.operation.thread.start()
            operation = self.operation
            if operation.plan != plan or operation.bootstrap != data['bootstrap']:
                raise PostgresDeployError()
            if data['action'] == 'activate':
                if not operation.ready.is_set() or operation.failed:
                    raise PostgresDeployError()
                operation.activation.set()
        if data['action'] == 'prepare':
            operation.ready.wait(25)
        else:
            operation.finished.wait(25)
        return operation.result()


def serve(config: LinuxConfig) -> None:
    if os.geteuid() != 0 or sys.platform != 'linux':
        raise PostgresDeployError()
    _root_directory(config.socket_path.parent)
    import fcntl
    singleton = os.open(config.socket_path.with_suffix('.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    fcntl.flock(singleton, fcntl.LOCK_EX | fcntl.LOCK_NB)
    supervisor = DeploymentSupervisor(config)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            try:
                raw = self.rfile.readline(65537)
                if not raw.endswith(b'\n') or len(raw) > 65536:
                    raise PostgresDeployError()
                request = json.loads(raw)
                if not isinstance(request, dict):
                    raise PostgresDeployError()

                if isinstance(request, dict) and request.get('action') == 'source-installation-profile':
                    # This private callback is admissible only while the same
                    # fixed launcher process holds the exclusive owner.
                    option = getattr(socket, 'SO_PEERCRED', None)
                    if type(option) is not int:
                        raise PostgresDeployError()
                    credentials = self.connection.getsockopt(socket.SOL_SOCKET, option, 12)
                    if type(credentials) is not bytes or len(credentials) != 12:
                        raise PostgresDeployError()
                    peer_credentials = tuple(
                        int.from_bytes(credentials[offset:offset + 4], byteorder=sys.byteorder, signed=True)
                        for offset in (0, 4, 8)
                    )
                    if any(value < 0 for value in peer_credentials):
                        raise PostgresDeployError()
                    request['_peer_credentials'] = peer_credentials
                    result = supervisor.request(request)
                elif request == {'action': 'channel-boot-alert'}:
                    # It reports that the reservation was refused, so it cannot
                    # need one. It only reads the alert binding and pushes.
                    result = supervisor.channel_boot_alert()
                else:
                    from app.ops.bws_installation_admission import shared_caller_reservation

                    with shared_caller_reservation(config.channel):
                        result = supervisor.request(request)
            except UnknownDeployFenceRefused as exc:
                result = {'refused': True, 'missing_predicate': exc.missing_predicate}
            except Exception:
                result = {'refused': True}
            self.wfile.write((json.dumps(result, sort_keys=True) + '\n').encode())

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    # systemd is the singleton owner. A leftover socket may be removed only once
    # that unit's old process/cgroup has ended; systemd guarantees this on restart.
    if config.socket_path.exists():
        config.socket_path.unlink()
    previous_umask = os.umask(0o077)
    startup_reservation_released = False

    def release_startup_reservation() -> None:
        nonlocal startup_reservation_released
        callback = getattr(sys, '_yggdrasil_bws_startup_reservation_release', None)
        if callback is not None and not startup_reservation_released:
            startup_reservation_released = True
            callback()

    try:
        with Server(str(config.socket_path), Handler) as server:
            os.chmod(config.socket_path, 0o600)
            release_startup_reservation()
            server.serve_forever()
    finally:
        release_startup_reservation()
        os.umask(previous_umask)
        os.close(singleton)


_SOURCE_INSTALLATION_RPC_ACTIONS = frozenset({'source-installation', 'source-installation-reconcile'})
_FAILURE_LOCATION_FRAMES = 8
_FAILURE_LOCATION_CHAIN = 4


def _value_free_failure_location(exc: BaseException) -> str:
    """Name where a source-installation RPC failed without any exception text or value.

    Only exception class names and repository-relative ``module.function:line``
    frames are emitted, across the suppressed context chain, so a lost receipt
    can still be traced to the refusing code without exposing paths or secrets.
    """
    import traceback

    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(parts) < _FAILURE_LOCATION_CHAIN:
        seen.add(id(current))
        frames = []
        for frame in traceback.extract_tb(current.__traceback__):
            normalized = frame.filename.replace('\\', '/')
            for package in ('/app/', '/scripts/'):
                index = normalized.rfind(package)
                if index >= 0:
                    module = normalized[index + 1:].removesuffix('.py').replace('/', '.')
                    if re.fullmatch(r'[A-Za-z0-9_.]+', module) and re.fullmatch(r'[A-Za-z0-9_<>]+', frame.name):
                        frames.append(f'{module}.{frame.name}:{frame.lineno}')
                    break
        name = type(current).__name__
        if re.fullmatch(r'[A-Za-z0-9_]+', name) is None:
            name = 'Exception'
        parts.append(f"{name}@{'>'.join(frames[-_FAILURE_LOCATION_FRAMES:]) or 'unknown'}")
        current = current.__cause__ or current.__context__
    return 'source installation failure location: ' + ' <- '.join(parts)


def rpc(channel: str, request: dict[str, Any]) -> dict[str, Any]:
    if channel not in {'dev', 'test', 'prod'} or os.geteuid() != 0:
        raise PostgresDeployError()
    if channel == 'prod' and isinstance(request, dict) and request.get('action') in _SOURCE_INSTALLATION_RPC_ACTIONS:
        from app.ops.bws_installation_admission import require_verified_candidate_entrypoint

        checkout = getattr(sys, '_yggdrasil_bws_candidate_checkout', None)
        if type(checkout) is not str or type(request.get('candidate_sha')) is not str:
            raise PostgresDeployError()
        require_verified_candidate_entrypoint(Path(checkout), request['candidate_sha'])
    if isinstance(request, dict) and request.get('action') == 'source-installation':
        from app.ops.bws_installation_transaction import run_source_installation

        return run_source_installation(channel, request)
    if isinstance(request, dict) and request.get('action') == 'source-installation-reconcile':
        from app.ops.bws_installation_transaction import reconcile_source_installation

        return reconcile_source_installation(channel, request)
    from app.ops.bws_installation_admission import shared_caller_reservation

    with shared_caller_reservation(channel):
        return _rpc_via_supervisor(channel, request)


def _rpc_via_supervisor(channel: str, request: dict[str, Any]) -> dict[str, Any]:
    path = Path('/run/yggdrasil/bws-deploy') / (channel + '.sock')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(
            7260 if request.get('action') == 'source-identity-persist'
            else 600 if request.get('action') == 'source-identity-diagnose'
            else 170 if request.get('action') in {'karakeep-acquire', 'karakeep-project'}
            else 35
        )
        connection.connect(str(path))
        with connection.makefile('rwb') as stream:
            stream.write((json.dumps(request) + '\n').encode())
            stream.flush()
            response_limit = 1_048_576 if request.get('action') == 'source-installation-profile' else 65536
            raw = stream.readline(response_limit + 1)
            if not raw.endswith(b'\n') or len(raw) > response_limit:
                raise PostgresDeployError()
    try:
        result = json.loads(raw)
    except Exception:
        if request.get('action') == 'reconcile-unknown':
            raise UnknownDeployFenceRefused('native_rpc_returns_fence_evidence') from None
        raise PostgresDeployError() from None
    if isinstance(result, dict) and result.get('refused'):
        predicate = result.get('missing_predicate')
        if (request.get('action') == 'reconcile-unknown'
            and type(predicate) is str
            and predicate in _UNKNOWN_DEPLOY_FENCE_PREDICATES):
            raise UnknownDeployFenceRefused(predicate)
        if request.get('action') == 'reconcile-unknown':
            raise UnknownDeployFenceRefused('native_rpc_returns_fence_evidence')
        raise PostgresDeployError()
    if not isinstance(result, dict):
        if request.get('action') == 'reconcile-unknown':
            raise UnknownDeployFenceRefused('native_rpc_returns_fence_evidence')
        raise PostgresDeployError()
    return result


# The normal guest handler accepts 64 KiB lines and its RPC read times out at
# 35 seconds (the supervised worker wait is 25 seconds). Leave 25 seconds for
# SSH/setup/draining, without letting activity reset the whole-exchange deadline.
_NORMAL_SSH_WIRE_BYTES = 65536
_NORMAL_SSH_STDERR_BYTES = 65536
_NORMAL_SSH_EXCHANGE_SECONDS = 60.0
_NORMAL_SSH_CLEANUP_SECONDS = 5.0
_PREPARE_WAIT_SECONDS = 600.0


def _normal_ssh_exchange(argv: list[str], request: bytes) -> tuple[int, bytes]:
    """Bound one local child; its exit/cleanup says nothing about remote effects."""
    if len(request) > _NORMAL_SSH_WIRE_BYTES:
        raise PostgresDeployError()
    deadline = time.monotonic() + _NORMAL_SSH_EXCHANGE_SECONDS
    process = None
    selector = None
    failed = False
    try:
        # Unbuffered binary pipes make close non-flushing, including after a
        # partially written request. Never use communicate, even for cleanup.
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0,
        )
        selector = selectors.DefaultSelector()
        for stream, event in (
            (process.stdin, selectors.EVENT_WRITE),
            (process.stdout, selectors.EVENT_READ),
            (process.stderr, selectors.EVENT_READ),
        ):
            if stream is None:
                raise PostgresDeployError()
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, event)
        sent = 0
        stdout = bytearray()
        stderr_bytes = 0
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PostgresDeployError()
            for key, _event in selector.select(remaining):
                if time.monotonic() >= deadline:
                    raise PostgresDeployError()
                pipe = cast(BinaryIO, key.fileobj)
                if pipe is process.stdin:
                    try:
                        written = os.write(pipe.fileno(), request[sent:sent + 4096])
                    except BlockingIOError:
                        continue
                    if written <= 0:
                        raise PostgresDeployError()
                    sent += written
                    if sent == len(request):
                        selector.unregister(pipe)
                        pipe.close()
                else:
                    is_stdout = pipe is process.stdout
                    limit = _NORMAL_SSH_WIRE_BYTES if is_stdout else _NORMAL_SSH_STDERR_BYTES
                    retained = len(stdout) if is_stdout else stderr_bytes
                    try:
                        chunk = os.read(pipe.fileno(), min(4096, limit - retained + 1))
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(pipe)
                        pipe.close()
                    elif retained + len(chunk) > limit:
                        raise PostgresDeployError()
                    elif is_stdout:
                        stdout.extend(chunk)
                    else:
                        # Stderr has no protocol meaning; count and discard it.
                        stderr_bytes += len(chunk)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PostgresDeployError()
        returncode = process.wait(timeout=remaining)
        if time.monotonic() >= deadline:
            raise PostgresDeployError()
        return returncode, bytes(stdout)
    except BaseException:
        failed = True
        raise
    finally:
        cleanup_failed = False
        cleanup_deadline = time.monotonic() + _NORMAL_SSH_CLEANUP_SECONDS
        if selector is not None:
            try:
                selector.close()
            except Exception:
                cleanup_failed = True
        if process is not None:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        cleanup_failed = True
            try:
                if process.poll() is None:
                    process.kill()
            except Exception:
                cleanup_failed = True
            try:
                process.wait(timeout=max(0.0, cleanup_deadline - time.monotonic()))
            except Exception:
                cleanup_failed = True
        # Preserve an in-flight failure if cleanup also fails. Even a valid
        # response cannot succeed when owned local cleanup is unproven.
        if cleanup_failed and not failed:
            raise PostgresDeployError() from None


class SshDeployRemote:
    def __init__(self, host: str) -> None:
        # Host alias only: no options, shell syntax, or user-supplied command.
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}', host):
            raise PostgresDeployError()
        self.host = host
        self.bootstrap = False

    def _request(self, action: str, operation_id: str, plan: DeployPlan) -> dict[str, Any]:
        try:
            request = {'action': action, 'operation_id': operation_id, 'plan': plan.payload(), 'bootstrap': self.bootstrap}
            returncode, stdout = _normal_ssh_exchange(
                ['ssh', '-o', 'BatchMode=yes', '--', self.host,
                 'sudo', '-n', '/usr/local/libexec/yggdrasil-bws-deploy', 'rpc', plan.channel],
                (json.dumps(request) + '\n').encode('utf-8'),
            )
        except Exception:
            if action == 'reconcile-unknown':
                raise UnknownDeployFenceRefused('native_rpc_returns_fence_evidence') from None
            raise PostgresDeployError() from None
        if returncode:
            if action == 'reconcile-unknown':
                if returncode == 78:
                    try:
                        refused = json.loads(stdout.decode('utf-8'))
                    except Exception:
                        refused = None
                    if (isinstance(refused, dict) and set(refused) == {'refused', 'missing_predicate'}
                        and refused.get('refused') is True
                        and type(refused.get('missing_predicate')) is str
                        and refused['missing_predicate'] in _UNKNOWN_DEPLOY_FENCE_PREDICATES):
                        raise UnknownDeployFenceRefused(refused['missing_predicate'])
                raise UnknownDeployFenceRefused('native_rpc_returns_fence_evidence')
            raise PostgresDeployError()
        try:
            response = json.loads(stdout.decode('utf-8'))
        except Exception:
            if action == 'reconcile-unknown':
                raise UnknownDeployFenceRefused('native_rpc_returns_fence_evidence') from None
            raise PostgresDeployError() from None
        if isinstance(response, dict) and response.get('refused'):
            predicate = response.get('missing_predicate')
            if (action == 'reconcile-unknown'
                and type(predicate) is str
                and predicate in _UNKNOWN_DEPLOY_FENCE_PREDICATES):
                raise UnknownDeployFenceRefused(predicate)
            if action == 'reconcile-unknown':
                raise UnknownDeployFenceRefused('native_rpc_returns_fence_evidence')
            raise PostgresDeployError()
        if not isinstance(response, dict):
            if action == 'reconcile-unknown':
                raise UnknownDeployFenceRefused('native_rpc_returns_fence_evidence')
            raise PostgresDeployError()
        return response

    def restore_operator_source_identity(
        self, operation_id: str, revision: str, image_digest: str,
        selected: AuthorityCutover, command: dict[str, Any], *,
        resume_unattempted: bool = False,
    ) -> dict[str, Any]:
        """Invoke the distinct DEV-only restoration RPC through stdin."""
        from app.ops.native_operator_identity_restoration import (
            validate_command, validate_receipt,
        )

        if self.host != 'ygg-dev' or type(resume_unattempted) is not bool:
            raise PostgresDeployError()
        selected.validate()
        payload = {
            'action': 'operator-identity-restore',
            'operation_id': operation_id,
            'revision': revision,
            'image_digest': image_digest,
            'authority_cutover': {
                'binding_id': selected.binding_id,
                'root': selected.root,
                'ownership_root': selected.ownership_root,
            },
            'command': validate_command(command),
            'resume_unattempted': resume_unattempted,
        }
        result = subprocess.run(
            ['ssh', '-o', 'BatchMode=yes', '--', self.host, 'sudo', '-n',
             '/usr/local/libexec/yggdrasil-bws-deploy', 'rpc', 'dev'],
            input=json.dumps(payload) + '\n', text=True, capture_output=True, check=False,
        )
        if result.returncode:
            raise PostgresDeployError()
        try:
            response = json.loads(result.stdout)
            if not isinstance(response, dict) or set(response) != {'operator_identity_restoration'}:
                raise PostgresDeployError()
            receipt = validate_receipt(response['operator_identity_restoration'])
            if (
                receipt['operation_id'] != operation_id
                or receipt['revision'] != revision
                or receipt['channel'] != 'dev'
            ):
                raise PostgresDeployError()
            return receipt
        except Exception:
            raise PostgresDeployError() from None

    def reconcile_operator_identity_restoration_unknown(
        self, operation_id: str, revision: str, image_digest: str,
        selected: AuthorityCutover,
    ) -> dict[str, Any]:
        """Read and qualify a cleanup-complete native unknown over the fixed RPC."""
        if self.host != 'ygg-dev':
            raise PostgresDeployError()
        selected.validate()
        payload = {
            'action': 'operator-identity-reconcile-unknown-cleanup',
            'operation_id': operation_id,
            'revision': revision,
            'image_digest': image_digest,
            'authority_cutover': {
                'binding_id': selected.binding_id,
                'root': selected.root,
                'ownership_root': selected.ownership_root,
            },
        }
        result = subprocess.run(
            ['ssh', '-o', 'BatchMode=yes', '--', self.host, 'sudo', '-n',
             '/usr/local/libexec/yggdrasil-bws-deploy', 'rpc', 'dev'],
            input=json.dumps(payload) + '\n', text=True, capture_output=True, check=False,
        )
        if result.returncode:
            raise PostgresDeployError()
        try:
            response = json.loads(result.stdout)
            if (
                not isinstance(response, dict)
                or set(response) != {'operator_identity_restoration_reconciliation'}
            ):
                raise PostgresDeployError()
            receipt = response['operator_identity_restoration_reconciliation']
            expected = {
                'contract', 'operation_id', 'channel', 'revision', 'native_result',
                'write_phase', 'cleanup', 'reason', 'native_lineage_sha256',
                'owned_worker_absent', 'owned_lock_absent', 'writers_restored',
                'native_replayed',
            }
            if (
                not isinstance(receipt, dict) or set(receipt) != expected
                or receipt['contract']
                != 'native-operator-identity-restoration-host-reconciliation.v1'
                or receipt['operation_id'] != operation_id
                or receipt['channel'] != 'dev'
                or receipt['revision'] != revision
                or receipt['native_result'] != 'unknown'
                or receipt['write_phase'] != 'indeterminate'
                or receipt['cleanup'] != 'complete'
                or receipt['reason'] != 'worker_refused'
                or any(receipt[key] is not True for key in {
                    'owned_worker_absent', 'owned_lock_absent', 'writers_restored',
                })
                or receipt['native_replayed'] is not False
                or not isinstance(receipt['native_lineage_sha256'], dict)
                or set(receipt['native_lineage_sha256'])
                != {'request', 'attempt', 'worker', 'terminal'}
                or any(
                    re.fullmatch(r'[0-9a-f]{64}', value) is None
                    for value in receipt['native_lineage_sha256'].values()
                )
            ):
                raise PostgresDeployError()
            return dict(receipt)
        except Exception:
            raise PostgresDeployError() from None

    def persist_source_identity(
        self, operation_id: str, revision: str, image_digest: str,
        selected: AuthorityCutover, producer_kind: str = 'vault-alpha',
        *, current_state: bool = False, cleanup_only: bool = False, readback_only: bool = False,
    ) -> dict[str, Any]:
        """Invoke the fixed DEV/TEST source-persistence RPC."""
        from app.ops.native_source_identity_persistence import validate_receipt

        selected.validate()
        try:
            if (
                str(UUID(operation_id)) != operation_id
                or re.fullmatch(r'[0-9a-f]{40}', revision) is None
                or re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest) is None
                or producer_kind not in {'vault-alpha', 'registry'}
                or type(current_state) is not bool or type(cleanup_only) is not bool
                or type(readback_only) is not bool or (readback_only and (current_state or cleanup_only))
                or (current_state and producer_kind != 'registry')
                or (cleanup_only and not current_state)
            ):
                raise PostgresDeployError()
        except (ValueError, TypeError, AttributeError):
            raise PostgresDeployError() from None
        channel = self.host.removeprefix('ygg-')
        if channel not in {'dev', 'test'}:
            raise PostgresDeployError()
        payload: dict[str, Any] = {
            'action': 'source-identity-persistence-readback' if readback_only else 'source-identity-persist',
            'operation_id': operation_id,
            'revision': revision,
            'image_digest': image_digest,
            'authority_cutover': {
                'binding_id': selected.binding_id,
                'root': selected.root,
                'ownership_root': selected.ownership_root,
            },
        }
        if producer_kind == 'registry':
            payload['producer_kind'] = producer_kind
        if current_state:
            payload.update(source_mode='current-state', cleanup_only=cleanup_only)
        result = subprocess.run(
            ['ssh', '-o', 'BatchMode=yes', '--', self.host, 'sudo', '-n',
             '/usr/local/libexec/yggdrasil-bws-deploy', 'rpc', channel],
            input=json.dumps(payload) + '\n', text=True, capture_output=True, check=False,
        )
        if result.returncode:
            raise PostgresDeployError()
        try:
            response = json.loads(result.stdout)
            receipt = validate_receipt(response['source_identity_persistence'])
            if (
                receipt['operation_id'] != operation_id
                or receipt['channel'] != channel
                or receipt['revision'] != revision
                or (
                    producer_kind == 'registry'
                    and receipt.get('producer_kind') != producer_kind
                )
                or (
                    producer_kind == 'vault-alpha'
                    and 'producer_kind' in receipt
                )
            ):
                raise PostgresDeployError()
            return receipt
        except Exception:
            raise PostgresDeployError() from None

    def readback_source_identity(
        self, operation_id: str, revision: str, image_digest: str,
        selected: AuthorityCutover, producer_kind: str,
    ) -> dict[str, Any]:
        return self.persist_source_identity(
            operation_id, revision, image_digest, selected, producer_kind, readback_only=True,
        )

    def diagnose_source_identity(
        self, operation_id: str, revision: str, image_digest: str,
        selected: AuthorityCutover, *, cleanup_only: bool = False,
    ) -> dict[str, Any]:
        from app.ops.native_source_identity_diagnostics import validate_source_receipt

        try:
            selected.validate()
            channel = self.host.removeprefix('ygg-')
            if (channel not in {'dev', 'test'} or str(UUID(operation_id)) != operation_id
                or re.fullmatch(r'[0-9a-f]{40}', revision) is None
                or re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest) is None
                or type(cleanup_only) is not bool):
                raise PostgresDeployError()
            payload = {
                'action': 'source-identity-diagnose', 'operation_id': operation_id,
                'revision': revision, 'image_digest': image_digest,
                'source_mode': 'current-state', 'cleanup_only': cleanup_only,
                'authority_cutover': {'binding_id': selected.binding_id, 'root': selected.root,
                                      'ownership_root': selected.ownership_root},
            }
            result = subprocess.run(
                ['ssh', '-o', 'BatchMode=yes', '--', self.host, 'sudo', '-n',
                 '/usr/local/libexec/yggdrasil-bws-deploy', 'rpc', channel],
                input=json.dumps(payload) + '\n', text=True, capture_output=True, check=False,
            )
            if result.returncode or len(result.stdout) > 16384:
                raise PostgresDeployError()
            response = json.loads(result.stdout)
            if set(response) != {'source_identity_diagnostic'}:
                raise PostgresDeployError()
            receipt = validate_source_receipt(response['source_identity_diagnostic'])
            if receipt['channel'] != channel or receipt['revision'] != revision:
                raise PostgresDeployError()
            return receipt
        except Exception:
            raise PostgresDeployError() from None

    def prove_source_identity_absence(
        self, operation_id: str, *, source_request: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read one fixed proof that a source operation never reached native admission."""
        try:
            if str(UUID(operation_id)) != operation_id:
                raise PostgresDeployError()
        except (ValueError, TypeError, AttributeError):
            raise PostgresDeployError() from None
        channel = self.host.removeprefix('ygg-')
        if channel not in {'dev', 'test'}:
            raise PostgresDeployError()
        binding = _source_absence_binding(source_request)
        payload = {'action': 'source-identity-prove-absence', 'operation_id': operation_id,
                   **({'source_request': binding} if binding else {})}
        result = subprocess.run(
            ['ssh', '-o', 'BatchMode=yes', '--', self.host, 'sudo', '-n',
             '/usr/local/libexec/yggdrasil-bws-deploy', 'rpc', channel],
            input=json.dumps(payload) + '\n', text=True, capture_output=True, check=False,
        )
        if result.returncode:
            raise PostgresDeployError()
        expected = {
            'contract': 'native-source-identity-absence.v1',
            'operation_id': operation_id,
            'channel': channel,
            'native_request_absent': True,
            'native_producer_receipt_absent': True,
            'native_terminal_receipt_absent': True,
            'native_worker_absent': True,
            'native_lock_absent': True,
            **(_source_absence_proof_binding(_source_absence_retirement(operation_id, channel, binding))
               if binding else {}),
        }
        try:
            response = json.loads(result.stdout)
            if not isinstance(response, dict) or set(response) != {'source_identity_absence'}:
                raise PostgresDeployError()
            proof = response['source_identity_absence']
            if (
                not isinstance(proof, dict)
                or set(proof) != set(expected)
                or any(
                    type(proof[key]) is not type(value) or proof[key] != value
                    for key, value in expected.items()
                )
            ):
                raise PostgresDeployError()
            return expected
        except Exception:
            raise PostgresDeployError() from None

    def test_recovery_reset(self, request: TestRecoveryRequest) -> DeployReceipt:
        request.validate()
        payload = {'action': 'test-recovery-reset', **request.payload()}
        result = subprocess.run(['ssh', '-o', 'BatchMode=yes', '--', self.host,
            'sudo', '-n', '/usr/local/libexec/yggdrasil-bws-deploy', 'rpc', 'test'],
            input=json.dumps(payload) + '\n', text=True, capture_output=True, check=False)
        if result.returncode:
            raise PostgresDeployError()
        response = json.loads(result.stdout)
        if (not isinstance(response, dict) or response.get('refused')
            or response.get('recovery') != 'test-derived-reset-complete'):
            raise PostgresDeployError()
        receipt = DeployReceipt(**response['receipt'])
        receipt.validate()
        receipt.require_profile(request.plan)
        if (receipt.operation_id != request.failed_operation_id
            or receipt.channel != 'test' or receipt.terminal_result != 'failed'):
            raise PostgresDeployError()
        return receipt

    def test_recovery_reconstruct_instance_state(
        self, request: TestRecoveryRequest,
    ) -> dict[str, object]:
        request.validate()
        payload = {
            'action': 'test-recovery-reconstruct-instance-state',
            **request.payload(),
        }
        result = subprocess.run(
            [
                'ssh', '-o', 'BatchMode=yes', '--', self.host,
                'sudo', '-n', '/usr/local/libexec/yggdrasil-bws-deploy',
                'rpc', 'test',
            ],
            input=json.dumps(payload) + '\n',
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode:
            raise PostgresDeployError()
        try:
            response = json.loads(result.stdout)
        except (TypeError, ValueError, json.JSONDecodeError):
            raise PostgresDeployError() from None
        if (
            not isinstance(response, dict)
            or response.get('recovery') != 'test-instance-state-reconstructed'
            or not isinstance(response.get('result'), dict)
            or response['result'].get('channel') != 'test'
            or response['result'].get('activation') != 'inactive_fenced'
        ):
            raise PostgresDeployError()
        return response['result']

    def test_recovery_release_instance_state(
        self, request: TestRecoveryRequest, *, successor_operation_id: str,
    ) -> dict[str, object]:
        request.validate()
        try:
            if (
                str(UUID(successor_operation_id)) != successor_operation_id
                or successor_operation_id in {
                    request.failed_operation_id, request.source_operation_id,
                }
            ):
                raise PostgresDeployError()
        except (ValueError, TypeError, AttributeError):
            raise PostgresDeployError() from None
        payload = {
            'action': 'test-recovery-release-instance-state',
            'successor_operation_id': successor_operation_id,
            **request.payload(),
        }
        result = subprocess.run(
            [
                'ssh', '-o', 'BatchMode=yes', '--', self.host,
                'sudo', '-n', '/usr/local/libexec/yggdrasil-bws-deploy',
                'rpc', 'test',
            ],
            input=json.dumps(payload) + '\n', text=True,
            capture_output=True, check=False,
        )
        if result.returncode:
            raise PostgresDeployError()
        try:
            response = json.loads(result.stdout)
        except (TypeError, ValueError, json.JSONDecodeError):
            raise PostgresDeployError() from None
        released = response.get('result') if isinstance(response, dict) else None
        if (
            not isinstance(response, dict)
            or response.get('recovery') != 'test-instance-state-released'
            or not isinstance(released, dict)
            or released.get('channel') != 'test'
            or released.get('reason') not in {
                'abandoned-deployment', 'already-in-cleanup',
                'already-released-after-reconstruction',
            }
            or (
                released.get('reason') != 'already-released-after-reconstruction'
                and released.get('released') is not True
            )
        ):
            raise PostgresDeployError()
        return released

    def prepare(self, operation_id: str, plan: DeployPlan, *, bootstrap: bool) -> bool:
        self.bootstrap = bootstrap
        # The supervisor answers after a bounded wait even while its worker is
        # still qualifying the request. A repeated prepare joins that same-ID
        # worker; it cannot start another one. A refusal raises in _request.
        deadline = time.monotonic() + _PREPARE_WAIT_SECONDS
        response = self._request('prepare', operation_id, plan)
        while 'receipt' not in response and response.get('ready') is not True:
            if (response.get('pending') is not True or plan.authority_cutover is not None
                    or plan.principal_cutover or time.monotonic() >= deadline):
                # A cutover answer cannot tell a running worker from a lost one.
                # Return control with the existing host operation still pending.
                raise PostgresDeployError()
            response = self._request('prepare', operation_id, plan)
        if 'receipt' in response:
            return False
        return response.get('empty') is True

    def _terminal(self, action: str, operation_id: str, plan: DeployPlan) -> DeployReceipt:
        # Each RPC waits inside the supervised VM operation. No process/SHA polling
        # or host-side timeout turns a pending operation into a terminal result.
        response = self._request(action, operation_id, plan)
        while response.get('pending'):
            if (plan.authority_cutover is not None or plan.principal_cutover) and response.get('ready') is False:
                # A lost worker cannot make progress through another join RPC.
                # Return control with the existing host operation still pending.
                raise PostgresDeployError()
            response = self._request('join', operation_id, plan)
        receipt = DeployReceipt(**response['receipt'])
        receipt.validate()
        receipt.require_profile(plan)
        if receipt.operation_id != operation_id or receipt.channel != plan.channel:
            raise PostgresDeployError()
        return receipt

    def activate(self, operation_id: str, plan: DeployPlan) -> DeployReceipt:
        return self._terminal('activate', operation_id, plan)

    def join(self, operation_id: str, plan: DeployPlan) -> DeployReceipt:
        return self._terminal('join', operation_id, plan)

    def reconcile_failed(self, operation_id: str, plan: DeployPlan) -> DeployReceipt:
        self.bootstrap = False
        response = self._request('reconcile-failed', operation_id, plan)
        receipt = DeployReceipt(**response['receipt'])
        receipt.validate()
        profile = plan
        historical_payload = response.get('historical_plan')
        if historical_payload is not None:
            profile = DeployPlan.from_payload(historical_payload)
            if _historical_consumer_profile(profile, plan) is None:
                raise PostgresDeployError()
        receipt.require_profile(profile)
        if (receipt.operation_id != operation_id or receipt.channel != plan.channel
            or receipt.terminal_result not in {'committed', 'aborted', 'failed'}):
            raise PostgresDeployError()
        return receipt

    def reconcile_unknown(self, operation_id: str, plan: DeployPlan) -> dict[str, Any]:
        """Read back a durable ID-specific UNKNOWN fence, never a deploy result."""
        self.bootstrap = False
        response = self._request('reconcile-unknown', operation_id, plan)
        profile = plan
        historical_payload = response.get('historical_plan')
        if historical_payload is not None:
            try:
                profile = DeployPlan.from_payload(historical_payload)
            except Exception:
                raise UnknownDeployFenceRefused('durable_replay_fence_is_written') from None
            if (
                profile.channel not in {'dev', 'test'}
                or not is_legacy_youtube_consumer_upgrade(
                    plan.channel, profile.consumers, plan.consumers
                )
                or any(
                    getattr(profile, field) != getattr(plan, field)
                    for field in (
                        'channel', 'revision', 'services', 'ack_forward_only', 'image_digest',
                        'automatic', 'authority_cutover', 'promotion_plan',
                        'principal_cutover', 'activation_scope',
                    )
                )
            ):
                raise UnknownDeployFenceRefused('durable_replay_fence_is_written')
        expected: dict[str, Any] = {
            'contract': 'native-unknown-deploy-fence.v1',
            'operation_id': operation_id,
            'channel': plan.channel,
            'candidate_sha': plan.revision,
            'image_digest': plan.image_digest or '',
            'plan_sha256': DeployJournal.plan_fingerprint(profile),
            'outcome': 'unknown',
            'native_worker_quiescent_at_fence': True,
            'native_thread_absent_at_fence': True,
            'native_channel_lock_acquired_at_fence': True,
            'native_owned_one_offs_quiescent_at_fence': True,
            'native_replay_fence_durable': True,
        }
        if historical_payload is not None:
            # The RPC is JSON-framed, so tuple fields are lists on readback.
            expected['historical_plan'] = json.loads(json.dumps(profile.payload()))
        if response != expected:
            raise UnknownDeployFenceRefused('durable_replay_fence_is_written')
        return expected

    def prove_absence(self, operation_id: str, plan: DeployPlan) -> dict[str, str | bool]:
        self.bootstrap = False
        response = self._request('prove-absence', operation_id, plan)
        expected: dict[str, str | bool] = {
            'contract': 'native-deploy-operation-absence.v1',
            'operation_id': operation_id,
            'channel': plan.channel,
            'candidate_sha': plan.revision,
            'image_digest': plan.image_digest or '',
            'native_operation_absent': True,
            'native_worker_absent': True,
            'native_lock_absent': True,
            'native_request_absent': True,
        }
        if response != expected:
            raise PostgresDeployError()
        return expected


def qualify_heavy(config: LinuxConfig, operation_id: str) -> dict[str, Any]:
    """Fixed post-merge heavy-test profile for a committed native operation (#6158).

    It reads the committed receipt only, holds no channel lock and touches no
    channel resource: the disposable container and work tree are owned by this
    operation under the journal directory. It never gates channel advancement.
    """
    from app.ops.acceptance_memory import AcceptanceMemoryError, load_policy
    from app.ops.heavy_acceptance import HeavyAcceptanceError
    from app.ops.heavy_acceptance_runner import HeavyAcceptanceRunner
    from app.ops.pg_acceptance import require_pass
    if config.channel not in {'dev', 'test'} or str(UUID(operation_id)) != operation_id:
        raise HeavyAcceptanceError('expected_committed_native_operation_required')
    receipt = config.journal.read()
    if (receipt is None or receipt.operation_id != operation_id or receipt.terminal_result != 'committed'
        or receipt.pg_acceptance is None):
        raise HeavyAcceptanceError('expected_committed_native_operation_required')
    proof = receipt.pg_acceptance
    require_pass(proof, proof['source_sha'], proof['image_digest'], config.channel, operation_id)
    try:
        memory_policy = load_policy(config.channel)
    except AcceptanceMemoryError:
        raise HeavyAcceptanceError('acceptance_memory_policy_invalid') from None
    ensure_candidate_object(config, proof['source_sha'])
    return HeavyAcceptanceRunner(config.root, config.journal.directory, sha=proof['source_sha'],
                                 digest=proof['image_digest'], channel=config.channel,
                                 operation_id=operation_id,
                                 memory_limit=memory_policy.heavy if memory_policy is not None else None).verify()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=(
        'serve', 'rpc', 'guard', 'cleanup', 'token-push', 'token-push-worker',
        'token-push-status', 'token-push-inspect', 'qualify-web', 'qualify-journaling', 'qualify-heavy',
        'karakeep-boot', 'channel-boot',
        'karakeep-acquire', 'karakeep-project',
    ))
    parser.add_argument('channel', choices=('dev', 'test', 'prod'))
    parser.add_argument('operation_id', nargs='?')
    parser.add_argument('attempt_id', nargs='?')
    parser.add_argument('prior_generation', nargs='?')
    parser.add_argument('--compose-command')
    args = parser.parse_args(argv)
    journaling_started = False
    rpc_request = None
    admissions = ExitStack()
    try:
        if args.action not in {'serve', 'rpc', 'cleanup'}:
            from app.ops.bws_installation_admission import shared_caller_reservation

            admissions.enter_context(shared_caller_reservation(args.channel))
        if args.action in {'karakeep-acquire', 'karakeep-project'}:
            if args.channel != 'test' or any((args.operation_id, args.attempt_id, args.prior_generation, args.compose_command)):
                raise PostgresDeployError()
            from app.ops.karakeep_runtime import remote

            return remote(args.action, args.channel)
        if args.action == 'channel-boot':
            try:
                channel_boot.boot(args.channel, rpc)
            except channel_boot.ChannelBootRefused:
                return channel_boot.REFUSED_EXIT_CODE
            return 0
        if args.action == 'karakeep-boot':
            from app.ops.karakeep_deploy import boot

            boot(args.channel)
            return 0
        if args.action.startswith('token-push'):
            from app.ops.bws_token_push import remote_main

            selected = [args.action, args.channel]
            selected.extend(
                value for value in (args.operation_id, args.attempt_id, args.prior_generation)
                if value is not None
            )
            return remote_main(
                selected,
                app_root=LinuxConfig.load(args.channel, require_runtime_env=False).root,
            )
        if args.action == 'qualify-heavy':
            from app.ops.heavy_acceptance import HeavyAcceptanceError, refusal
            if (args.channel not in {'dev', 'test'} or args.operation_id is None or args.attempt_id is not None
                or args.prior_generation is not None or args.compose_command):
                result = refusal('fixed_dev_test_invocation_required')
            else:
                try:
                    result = qualify_heavy(LinuxConfig.load(args.channel), args.operation_id)
                except HeavyAcceptanceError as exc:
                    result = refusal(exc.reason)
                except Exception:
                    result = refusal('native_heavy_boundary_unavailable')
            print(json.dumps(result, sort_keys=True))
            return 0 if result['result'] == 'passed' else 78
        if args.action == 'qualify-journaling':
            if (args.channel != 'test' or args.operation_id is None
                or args.attempt_id is not None or args.prior_generation is not None or args.compose_command):
                raise NativeWebRefusal('fixed_test_journaling_invocation_required')
            effects = LinuxEffects(LinuxConfig.load(args.channel))
            effects._web_admission(args.operation_id)
            def journaling_interrupted(_signal: int, _frame: Any) -> None:
                raise KeyboardInterrupt()
            previous_handler = signal.signal(signal.SIGTERM, journaling_interrupted)
            try:
                journaling_started = True
                result = effects.run_journaling_qualification(args.operation_id)
            finally:
                signal.signal(signal.SIGTERM, previous_handler)
            print(json.dumps(result, sort_keys=True))
            return 0 if result['result'] == 'passed' else 78
        if args.action == 'qualify-web':
            if (args.channel not in {'dev', 'test'} or args.operation_id is None
                or args.attempt_id is not None or args.prior_generation is not None or args.compose_command):
                raise NativeWebRefusal('fixed_dev_test_invocation_required')
            effects = LinuxEffects(LinuxConfig.load(args.channel))
            def interrupted(_signal: int, _frame: Any) -> None:
                raise KeyboardInterrupt()
            previous_handler = signal.signal(signal.SIGTERM, interrupted)
            try:
                result = effects.run_web_qualification(args.operation_id)
            finally:
                signal.signal(signal.SIGTERM, previous_handler)
            print(json.dumps(result, sort_keys=True))
            return 0 if result['result'] == 'passed' else 78
        if args.action == 'serve':
            serve(LinuxConfig.load(args.channel))
        elif args.action == 'guard':
            inherited_worker_guard(args.channel, args.compose_command)
        elif args.action == 'cleanup':
            from app.ops.bws_installation_admission import cleanup_must_skip

            if args.channel in {'dev', 'test', 'prod'}:
                from app.ops.bws_installation_admission import shared_caller_reservation

                # The no-write probe alone is racy: a source installer could
                # acquire its exclusive owner immediately after the probe.
                # Hold the shared caller reservation for the complete cleanup
                # body so either cleanup finishes first or ExecStopPost skips.
                if cleanup_must_skip(args.channel):
                    return 0
                try:
                    admissions.enter_context(shared_caller_reservation(args.channel, cleanup=True))
                except Exception:
                    # Contention or uncertain admission must never fall through
                    # to source cleanup during an owner transition.
                    return 0
            effects = LinuxEffects(LinuxConfig.load(args.channel))
            running = effects.compose('ps', '--status', 'running', '-q', *DATABASE_CONSUMERS.values()).strip()
            if not running and effects.quiescent() and effects.config.password_file.exists():
                effects.source.cleanup(all_consumers_stopped=True)
        else:
            request = json.load(sys.stdin)
            rpc_request = request
            result = rpc(args.channel, request)
            print(json.dumps(result, sort_keys=True))
        return 0
    except SourceImageCapacityUnavailable:
        if (args.action == 'rpc' and isinstance(rpc_request, dict)
                and rpc_request.get('action') == 'source-installation'):
            print(json.dumps({'refused': True, 'reason': 'capacity_guard_unavailable'}, sort_keys=True))
        else:
            print('image capacity guard unavailable', file=sys.stderr)
        return 78
    except UnknownDeployFenceRefused as exc:
        if (args.action == 'rpc' and isinstance(rpc_request, dict)
            and rpc_request.get('action') == 'reconcile-unknown'):
            print(json.dumps({'refused': True, 'missing_predicate': exc.missing_predicate}, sort_keys=True))
        else:
            print('database deployment refused; operation remains pending', file=sys.stderr)
        return 78
    except NativeWebRefusal as exc:
        if args.action == 'qualify-journaling':
            from app.ops.native_journaling_acceptance import PROFILE
            print(json.dumps({'profile_version': PROFILE, 'result': 'unknown' if journaling_started else 'refused',
                              'reason': exc.reason, 'cleanup': 'unknown' if journaling_started else 'not_started'}, sort_keys=True))
            return 78
        print(json.dumps({'profile_version': WEB_PROFILE, 'result': 'refused', 'reason': exc.reason,
                          'cleanup': 'not_started'}, sort_keys=True))
        return 78
    except Exception as exc:
        if args.action == 'qualify-journaling':
            from app.ops.native_journaling_acceptance import PROFILE
            print(json.dumps({'profile_version': PROFILE, 'result': 'unknown' if journaling_started else 'refused',
                              'reason': 'native_journaling_boundary_unavailable',
                              'cleanup': 'unknown' if journaling_started else 'not_started'}, sort_keys=True))
            return 78
        if (args.action == 'rpc' and isinstance(rpc_request, dict)
                and rpc_request.get('action') in _SOURCE_INSTALLATION_RPC_ACTIONS):
            print(_value_free_failure_location(exc), file=sys.stderr)
        print('database deployment refused; operation remains pending', file=sys.stderr)
        return 78
    finally:
        admissions.close()


if __name__ == '__main__':
    raise SystemExit(main())
