"""The PG acceptance selections, shared by Actions and native verification.

`SELECTORS` is the product selection. It gates every DEV and TEST deployment and is bound
by `SELECTION_HASH`. `BUILDER_SYSTEM_SELECTORS` tests the builder control plane, which a
product deployment never runs, so it runs in Actions instead (#6813).

Both run sharded: one collection fixes the node set, each owned child process runs an
explicit part of it against its own scratch database, and the result passes only when the
children together passed exactly the collected nodes, each once.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Sequence
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

PROFILE_VERSION = 'postmerge-pg.v2'
TEST_TIMEOUT = 120
PROFILE_DEADLINE = 5400
# Fixed per selection. TEST has two cores; a GitHub-hosted runner has four.
SHARDS = 2
BUILDER_SYSTEM_SHARDS = 4
POSTGRES_IMAGE = 'mirror.gcr.io/pgvector/pgvector:pg16@sha256:7b822b0aac60967beb1ea5e576b8602c94c300a157d187f385ae3e0da199b90a'
IMAGE_REPOSITORY = 'ghcr.io/rasmustho/pkm-app'
SELECTORS = (
    'tests/index/test_provenance_stamp.py',
    'tests/index/test_identity_migration.py',
    'tests/indexer/test_outbox_roundtrip_pg.py',
    'tests/indexer/test_mixed_identity_detection.py',
    'tests/cli/test_index_doctor_mixed.py',
    'tests/cli/test_index_rebuild_cli.py',
    'tests/cli/test_index_reconcile.py',
    'tests/knowledge_acquisition/test_youtube_api_quota_pg.py',
    'tests/knowledge_acquisition/test_youtube_sync_state_pg.py',
    'tests/heimdal/test_entity_review_operation_journal.py',
    'tests/migrations/test_entity_review_operation_journal_schema_parity.py',
    'tests/migrations/test_file_state_adoption.py',
    'tests/migrations/test_objects_adoption.py',
    'tests/migrations/test_legacy_objects_fk_migration.py',
    'tests/migrations/test_store_schema_parity.py',
    'tests/migrations/test_multi_vault_ingest_projection_keys.py',
    'tests/store/test_membership_store.py',
    'tests/migrations/test_ingest_schema_parity.py',
    'tests/migrations/test_multi_vault_replay_projection_backfill.py',
    'tests/migrations/test_replay_schema_parity.py',
    'tests/migrations/test_mvr05a_residual_binding_keys.py',
    'tests/migrations/test_decisions_fk_set_null.py',
    'tests/integration/test_decisions_rebuild_from_log_only.py',
    'tests/integration/test_multi_vault_projection_isolation.py',
    'tests/episodes/test_episode_projection.py',
    'tests/integration/test_vault_sync_atomicity.py',
    'tests/ingest/test_vault_root_ingest_pg.py',
    'tests/invariants/test_retrieval_spine_invariants.py',
    'tests/jobs/test_decisions_export.py',
    'tests/jobs/test_decisions_projection_rebuild.py',
    'tests/jobs/test_multi_vault_decisions_rebuild_scope.py',
    'tests/jobs/test_calibration_projection_rebuild.py',
    'tests/integration/test_calibration_rebuild_from_log_only.py',
    'tests/stores/test_decisions_fk_semantics.py',
    'tests/stores/test_ensure_tables_assert_only.py',
    'tests/stores/test_multi_vault_store_reset_scope.py',
    'tests/stores/test_pg_truncate_reset.py',
    'tests/stores/test_pg_vector_index.py',
    'tests/stores/test_store_contract_pg.py',
    'tests/stores/test_vector_generation_identity.py',
    'tests/services/test_audit_writer.py',
    'tests/migrations/test_outbox_schema_parity.py',
    'tests/migrations/test_multi_vault_outbox_upgrade.py',
    'tests/services/test_multi_vault_outbox_dual_key_dedup.py',
    'tests/services/test_outbox_bootstrap_assert_only.py',
    'tests/instance/test_file_state_binding_key.py',
    'tests/services/test_vault_sync_binding_scope.py',
    'tests/integration/test_single_vault_compatibility.py',
    'tests/heimdal/test_trigger_ownership_pg.py',
    'tests/migrations/test_heimdal_raw_representation_migration.py',
    'tests/migrations/test_heimdal_raw_liveness_migration.py',
    'tests/api/test_devui_owner_facts.py',
)
# The builder control plane is not part of a product deployment. This selection runs in
# `.github/workflows/postmerge-builderops-pg.yml` and never gates a channel.
BUILDER_SYSTEM_SELECTORS = (
    'tests/builderops/test_owner_fact_producers.py',
    'tests/builderops/test_control_plane_issue_delivery.py::test_issue_approval_production_admission',
    'tests/builderops/test_control_plane_issue_delivery.py::test_issue_approval_transaction_recovery',
    'tests/builderops/test_control_plane_issue_delivery.py::test_issue_approval_concurrent_identical_start_replays_winner',
    'tests/builderops/test_control_plane_issue_delivery.py::test_issue_approval_concurrent_competing_start_preserves_conflict',
    'tests/builderops/test_control_plane_issue_delivery.py::test_host_candidate_versions_preserve_v1_v2_history',
    'tests/builderops/test_control_plane_issue_delivery.py::test_v3_live_start_refuses_unqualified_continuation',
    'tests/builderops/test_devui_runtime.py::test_managed_source_preserves_v3_candidate_binding',
    'tests/builderops/control_plane/test_postgres_transaction_kernel.py::test_initial_issue_import_preserves_transaction_lease_and_outbox_boundaries',
    'tests/builderops/test_issue_delivery_effect_executor.py',
    'tests/builderops/test_issue_delivery_operation.py',
    'tests/builderops/test_issue_delivery_readback.py',
    'tests/builderops/test_standalone_consumer_conformance.py',
)
# Preserve the bounded nightly inventory independently of the native profile.
# Both fixed invocations use RequiredResults; optional developer pytest is unchanged.
NIGHTLY_SELECTORS = (
    'tests/int/test_pg_backend.py',
    'tests/api/test_status_store_pg.py',
    'tests/indexer/test_outbox_roundtrip_pg.py',
    'tests/indexer/test_mixed_identity_detection.py',
    'tests/cli/test_index_doctor_mixed.py',
    'tests/cli/test_index_rebuild_cli.py',
    'tests/cli/test_index_reconcile.py',
    'tests/index/test_identity_migration.py',
    'tests/index/test_provenance_stamp.py',
    'tests/knowledge_acquisition/test_source_registry_pg.py::test_pg_backend_contract',
    'tests/heimdal/test_entity_review_operation_journal.py',
    'tests/migrations/test_entity_review_operation_journal_schema_parity.py',
    'tests/migrations/test_file_state_adoption.py',
    'tests/migrations/test_objects_adoption.py',
    'tests/heimdal/test_trigger_ownership_pg.py',
    'tests/migrations/test_heimdal_raw_representation_migration.py',
    'tests/migrations/test_legacy_objects_fk_migration.py',
    'tests/migrations/test_store_schema_parity.py',
    'tests/migrations/test_multi_vault_ingest_projection_keys.py',
    'tests/store/test_membership_store.py',
    'tests/migrations/test_ingest_schema_parity.py',
    'tests/migrations/test_multi_vault_replay_projection_backfill.py',
    'tests/migrations/test_replay_schema_parity.py',
    'tests/migrations/test_mvr05a_residual_binding_keys.py',
    'tests/migrations/test_decisions_fk_set_null.py',
    'tests/integration/test_decisions_rebuild_from_log_only.py',
    'tests/integration/test_multi_vault_projection_isolation.py',
    'tests/episodes/test_episode_projection.py',
    'tests/integration/test_vault_sync_atomicity.py',
    'tests/ingest/test_vault_root_ingest_pg.py',
    'tests/invariants/test_retrieval_spine_invariants.py',
    'tests/jobs/test_decisions_export.py',
    'tests/jobs/test_decisions_projection_rebuild.py',
    'tests/jobs/test_multi_vault_decisions_rebuild_scope.py',
    'tests/jobs/test_calibration_projection_rebuild.py',
    'tests/integration/test_calibration_rebuild_from_log_only.py',
    'tests/stores/test_decisions_fk_semantics.py',
    'tests/stores/test_ensure_tables_assert_only.py',
    'tests/stores/test_multi_vault_store_reset_scope.py',
    'tests/stores/test_pg_truncate_reset.py',
    'tests/stores/test_pg_vector_index.py',
    'tests/stores/test_capabilities_matrix.py::test_pg_store_capabilities',
    'tests/stores/test_store_contract_pg.py',
    'tests/stores/test_vector_generation_identity.py',
    'tests/retrieval/test_pg_generation_contract.py',
    'tests/services/test_audit_writer.py',
    'tests/migrations/test_outbox_schema_parity.py',
    'tests/migrations/test_multi_vault_outbox_upgrade.py',
    'tests/services/test_multi_vault_outbox_dual_key_dedup.py',
    'tests/services/test_multi_vault_outbox_idempotency.py',
    'tests/integration/test_multi_vault_outbox_pg_claims.py',
    'tests/integration/test_multi_vault_background_lifecycle.py::test_pending_rows_quarantine_across_removal_and_rebind',
    'tests/integration/test_multi_vault_background_lifecycle.py::test_pending_rows_survive_compatible_restart_generation',
    'tests/migrations/test_yss01_source_registry_schema_parity.py::test_yss01_migration_bootstrap_parity_and_legacy_repair',
    'tests/services/test_outbox_bootstrap_assert_only.py',
    'tests/instance/test_file_state_binding_key.py',
    'tests/services/test_vault_sync_binding_scope.py',
    'tests/integration/test_single_vault_compatibility.py',
)
MINIMUM_SELECTED = len(SELECTORS)
# Advisory per-node durations (#6808); outside the receipt, envelope and SELECTION_HASH.
DURATION_PREFIX = 'YGGDRASIL_PG_DURATION='
# Advisory failing-test lines (#6829); outside the same three.
FAILURE_PREFIX = 'YGGDRASIL_PG_FAILURE='


def _selection_hash(
    deadline: int, *, selectors: tuple[str, ...] = SELECTORS,
    test_timeout: int = TEST_TIMEOUT, minimum_selected: int = MINIMUM_SELECTED,
    postgres_image: str = POSTGRES_IMAGE, profile_version: str = PROFILE_VERSION,
    shards: int | None = SHARDS,
) -> str:
    # `shards=None` is the encoding of the single-process v1 profiles.
    return hashlib.sha256(json.dumps(
        [profile_version, selectors, 'pg', test_timeout, 'thread', minimum_selected, postgres_image, deadline,
         *([] if shards is None else [shards])],
        separators=(',', ':'),
    ).encode()).hexdigest()


SELECTION_HASH = _selection_hash(PROFILE_DEADLINE)


@dataclass(frozen=True)
class RetainedProfile:
    """One finished profile, kept only to read its authenticated terminal receipts."""
    version: str
    selection_hash: str
    minimum_selected: int

    @property
    def binding(self) -> dict[str, str]:
        return {'version': self.version, 'selection_hash': self.selection_hash}


# Literal on purpose: never recompute these from today's selectors, or a selector change
# would reinterpret retained history. New admission is bound to SELECTION_HASH only.
C2_PROFILE = RetainedProfile(  # 3600 s
    'postmerge-pg.v1', 'ee37e3f865bfcdcb3de2345030bc5df7ab396a72de55d94f280e961887e4c381', 65)
V1_PROFILE = RetainedProfile(  # 5400 s, the last single-process profile
    'postmerge-pg.v1', '9c68f479110b818be957f5a6808fe70549b6d6eab9fc20569eb79b7d70362718', 65)
RETAINED_PROFILES = (C2_PROFILE, V1_PROFILE)
CURRENT_BINDING = {'version': PROFILE_VERSION, 'selection_hash': SELECTION_HASH}

# An installed v1 supervisor starts this image until its own source is replaced. It then
# asks for the v1 selection by hash, so the image must still be able to run exactly that.
# Remove this together with `_serve_v1_supervisor` once every installation runs v2.
V1_SELECTORS = (*SELECTORS[:-1], BUILDER_SYSTEM_SELECTORS[0], SELECTORS[-1], *BUILDER_SYSTEM_SELECTORS[1:])


def retained_profile(binding: Any) -> RetainedProfile | None:
    """Return the retained profile that this exact version and hash pair names."""
    return next((known for known in RETAINED_PROFILES if binding == known.binding), None)


def receipt_binding(result: Any) -> dict[str, Any] | None:
    """The profile that a PG envelope claims, for comparison with a known binding."""
    if not isinstance(result, dict):
        return None
    return {'version': result.get('profile_version'), 'selection_hash': result.get('selection_hash')}


class PgAcceptanceError(RuntimeError):
    def __init__(self) -> None:
        super().__init__('isolated PG acceptance refused')


class PgAcceptanceDeadlineExceeded(PgAcceptanceError):
    """Fixed, argumentless cause; transport values never cross the boundary."""


def identity(sha: str, digest: str, channel: str, operation_id: str) -> dict[str, str]:
    if (re.fullmatch(r'[0-9a-f]{40}', sha) is None
        or re.fullmatch(r'sha256:[0-9a-f]{64}', digest) is None
        or channel not in {'dev', 'test'} or str(UUID(operation_id)) != operation_id):
        raise PgAcceptanceError()
    return {'profile_version': PROFILE_VERSION, 'selection_hash': SELECTION_HASH,
            'source_sha': sha, 'image_digest': digest, 'channel': channel, 'operation_id': operation_id}


def _require_pass_for_identity(
    result: Any, expected: dict[str, str], *, minimum_selected: int = MINIMUM_SELECTED,
) -> None:
    if (not isinstance(result, dict) or set(result) != set(expected) | {
        'result', 'selected', 'passed', 'resource_tree', 'app_image_id', 'report_hash'
    } or any(result.get(key) != value for key, value in expected.items())
        or result['result'] != 'passed' or type(result['selected']) is not int
        or result['selected'] < minimum_selected or result['passed'] != result['selected']
        or type(result['passed']) is not int
        or re.fullmatch(r'[0-9a-f]{40}', str(result['resource_tree'])) is None
        or re.fullmatch(r'sha256:[0-9a-f]{64}', str(result['app_image_id'])) is None
        or re.fullmatch(r'[0-9a-f]{64}', str(result['report_hash'])) is None):
        raise PgAcceptanceError()


def require_pass(result: Any, sha: str, digest: str, channel: str, operation_id: str) -> None:
    """Validate a newly produced/current acceptance envelope."""
    _require_pass_for_identity(result, identity(sha, digest, channel, operation_id))


def require_historical_pass(
    result: Any, sha: str, digest: str, channel: str, operation_id: str,
    verification_profile: Any,
) -> None:
    """Validate one known profile for an authenticated retained terminal receipt."""
    if verification_profile == CURRENT_BINDING:
        require_pass(result, sha, digest, channel, operation_id)
        return
    known = retained_profile(verification_profile)
    if known is None:
        raise PgAcceptanceError()
    _require_pass_for_identity(
        result, {**identity(sha, digest, channel, operation_id),
                 'profile_version': known.version, 'selection_hash': known.selection_hash},
        minimum_selected=known.minimum_selected,
    )


def pytest_arguments(
    *, nightly: bool = False, selectors: Sequence[str] | None = None, cache: str = 'pg-acceptance-cache',
) -> list[str]:
    if selectors is None:
        selectors = NIGHTLY_SELECTORS if nightly else SELECTORS
    config = ['-c', '/dev/null', '--rootdir=.'] if nightly else []
    return [*config, '-vv', '--durations=20', '-m', 'pg', *selectors, '--tb=short',
            '-p', 'timeout', '--timeout=' + str(TEST_TIMEOUT), '--timeout-method=thread',
            '-o', 'cache_dir=/tmp/' + cache]


class RequiredResults:
    """No empty/missing selector, skip, xfail, collection error or timeout is a pass."""
    def __init__(self, *, selectors: tuple[str, ...] | None = None) -> None:
        self.selectors = SELECTORS if selectors is None else selectors
        self.nodes: set[str] = set()
        self.ordered: list[str] = []
        self.passed: set[str] = set()
        self.bad = False

    def pytest_collection_finish(self, session: Any) -> None:
        import pytest
        self.ordered = [item.nodeid for item in session.items]
        self.nodes = set(self.ordered)
        if (not self.selectors or len(self.nodes) < len(self.selectors)
            or len(self.nodes) != len(session.items)
            or any(not any(node == selector or node.startswith(selector + '::')
                           or node.startswith(selector + '[') for node in self.nodes)
                   for selector in self.selectors)
            or session.config.getoption('timeout') != TEST_TIMEOUT
            or session.config.getoption('timeout_method') != 'thread'):
            raise pytest.UsageError('required PG selection or watchdog is missing')

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.skipped or report.failed or hasattr(report, 'wasxfail'):
            self.bad = True
        if report.when == 'call' and report.passed:
            if report.nodeid in self.passed:
                self.bad = True
            self.passed.add(report.nodeid)

    def summary(self, exit_status: int) -> dict[str, Any]:
        if exit_status != 0 or self.bad or not self.nodes or self.nodes != self.passed:
            raise PgAcceptanceError()
        return {'selected': len(self.nodes), 'passed': len(self.passed), 'report_hash': _report_hash(self.passed)}


def verify_resources(manifest: dict[str, Any], *, root: Path = Path('/app'),
                     binding: dict[str, str] | None = None) -> None:
    """Check resources and baked Python modules without importing tooling code."""
    if (receipt_binding(manifest) != (CURRENT_BINDING if binding is None else binding)
        or not isinstance(manifest.get('files'), dict) or not manifest['files']):
        raise PgAcceptanceError()
    for name, expected in manifest['files'].items():
        path = root / name
        if (Path(name).is_absolute() or '..' in Path(name).parts or path.is_symlink()
            or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected):
            raise PgAcceptanceError()
    import app
    if Path(app.__file__).resolve() != root / 'app/__init__.py':
        raise PgAcceptanceError()


def _report_hash(nodes: Any) -> str:
    return hashlib.sha256(json.dumps(sorted(nodes), separators=(',', ':')).encode()).hexdigest()


def run_pytest(*, nightly: bool = False, durations_fd: int | None = None,
               selectors: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Run one selection in this process: the nightly lane and the retained v1 profile."""
    import pytest
    if selectors is None:
        selectors = NIGHTLY_SELECTORS if nightly else SELECTORS
    plugin = RequiredResults(selectors=selectors)
    plugins: list[Any] = [plugin, *_recorders(durations_fd)]
    if durations_fd is not None:
        from app.ops.acceptance_durations import emit_sample
        emit_sample(durations_fd, DURATION_PREFIX, 'start')
    try:
        exit_status = int(pytest.main(pytest_arguments(nightly=nightly, selectors=selectors), plugins=plugins))
    finally:
        if durations_fd is not None:
            emit_sample(durations_fd, DURATION_PREFIX, 'end')
    summary = plugin.summary(exit_status)
    if nightly:
        summary.update(required_selectors=list(selectors), passed_nodeids=sorted(plugin.passed))
    return summary


def _recorders(durations_fd: int | None) -> list[Any]:
    if durations_fd is None:
        return []
    # Imported only after verify_resources has checked the baked modules.
    from app.ops.acceptance_durations import DurationRecorder
    from app.ops.acceptance_failures import FailureRecorder
    return [DurationRecorder(durations_fd, DURATION_PREFIX), FailureRecorder(durations_fd, FAILURE_PREFIX)]


# --- Sharded execution (#6813) --------------------------------------------------------------


def plan_shards(nodes: Sequence[str], shards: int) -> tuple[tuple[str, ...], ...]:
    """Split the collected nodes into at most `shards` parts that cover each node once.

    A file stays together, in collection order, unless it is larger than an even share.
    """
    if shards < 1 or not nodes or len(set(nodes)) != len(nodes):
        raise PgAcceptanceError()
    share = -(-len(nodes) // shards)
    files: dict[str, list[str]] = {}
    for node in nodes:
        files.setdefault(node.split('::', 1)[0], []).append(node)
    units = [group[start:start + share] for group in files.values() for start in range(0, len(group), share)]
    parts: list[list[str]] = [[] for _ in range(min(shards, len(nodes)))]
    for unit in sorted(units, key=len, reverse=True):  # stable, so the plan is deterministic
        min(parts, key=len).extend(unit)
    plan = tuple(tuple(part) for part in parts if part)
    if Counter(node for part in plan for node in part) != Counter(nodes):
        raise PgAcceptanceError()
    return plan


def shard_database_url(url: str, index: int) -> str:
    """Name one shard's scratch database on the disposable loopback server, and no other."""
    parts = urlsplit(url)
    if (parts.scheme not in {'postgresql', 'postgresql+psycopg'} or parts.hostname not in {'127.0.0.1', 'localhost'}
        or parts.path != '/app_test' or parts.query or parts.fragment):
        raise PgAcceptanceError()
    return urlunsplit(parts._replace(path=f'/app_test_{index}'))


def _create_shard_databases(url: str, count: int) -> list[str]:
    """Create `app_test_<n>` with pgvector for every shard."""
    import psycopg
    from psycopg import sql
    urls = [shard_database_url(url, index) for index in range(count)]
    with psycopg.connect(url.replace('+psycopg', '', 1), autocommit=True) as admin:
        for index in range(count):
            name = sql.Identifier(f'app_test_{index}')
            admin.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(name))
            admin.execute(sql.SQL('CREATE DATABASE {}').format(name))
    for shard in urls:
        with psycopg.connect(shard.replace('+psycopg', '', 1), autocommit=True) as connection:
            connection.execute('CREATE EXTENSION IF NOT EXISTS vector')
    return urls


def _collect_worker(task: dict[str, Any]) -> dict[str, Any]:
    import pytest
    plugin = RequiredResults(selectors=tuple(task['selectors']))
    exit_status = int(pytest.main(['--collect-only', *pytest_arguments(selectors=task['selectors'], cache=task['cache'])],
                                  plugins=[plugin, *_recorders(task['durations_fd'])]))
    if exit_status != 0 or plugin.bad or not plugin.nodes:
        raise PgAcceptanceError()
    return {'nodes': plugin.ordered}


def _shard_worker(task: dict[str, Any]) -> dict[str, Any]:
    import pytest
    plugin = RequiredResults(selectors=tuple(task['nodes']))
    exit_status = int(pytest.main(pytest_arguments(selectors=task['nodes'], cache=task['cache']),
                                  plugins=[plugin, *_recorders(task['durations_fd'])]))
    plugin.summary(exit_status)
    return {'nodes': sorted(plugin.nodes), 'passed': sorted(plugin.passed)}


def _worker(path: Path) -> int:
    """One owned child. Without a result file the parent refuses the run."""
    try:
        task = json.loads(path.read_text(encoding='utf-8'))
        result = _collect_worker(task) if task['kind'] == 'collect' else _shard_worker(task)
        path.with_suffix('.result.json').write_text(json.dumps(result), encoding='utf-8')
        return 0
    except Exception as error:
        print('PG acceptance worker refused: ' + type(error).__name__)
        return 78


def _run_workers(directory: Path, tasks: list[dict[str, Any]], environments: list[dict[str, str]],
                 deadline: float) -> list[Any]:
    """Run each task in an owned process group and return its result, or None without one."""
    from app.ops.heavy_acceptance import _cleanup_owned_process
    processes: list[subprocess.Popen[str]] = []
    paths = [directory / f"{task['kind']}-{index}.json" for index, task in enumerate(tasks)]
    try:
        for task, environment, path in zip(tasks, environments, paths, strict=True):
            path.write_text(json.dumps(task), encoding='utf-8')
            descriptor = task['durations_fd']
            with path.with_suffix('.log').open('w', encoding='utf-8') as log:
                processes.append(subprocess.Popen(
                    [sys.executable, '-m', 'app.ops.pg_acceptance', '--worker', str(path)],
                    env={**os.environ, **environment}, stdout=log, stderr=subprocess.STDOUT, text=True,
                    start_new_session=True, pass_fds=() if descriptor is None else (descriptor,)))
        # Every shard finishes even after another one failed, so one run reports every failure.
        while any(process.poll() is None for process in processes):
            if time.monotonic() >= deadline:
                raise PgAcceptanceDeadlineExceeded()
            time.sleep(0.05)
    finally:
        failed = False
        for process in processes:
            try:
                # Leftover descendants are ended here. They cannot change a recorded result.
                _cleanup_owned_process(process)
            except Exception:
                failed = True
        for path in paths:
            log_path = path.with_suffix('.log')
            if log_path.is_file():
                print(f'=== PG acceptance {path.stem} ===\n' + log_path.read_text(encoding='utf-8', errors='replace'),
                      flush=True)
        if failed:
            raise PgAcceptanceError()
    results: list[Any] = []
    for process, path in zip(processes, paths, strict=True):
        result_path = path.with_suffix('.result.json')
        results.append(json.loads(result_path.read_text(encoding='utf-8'))
                       if process.returncode == 0 and result_path.is_file() else None)
    return results


def aggregate_shards(collected: Sequence[str], plan: Sequence[Sequence[str]], results: Sequence[Any]) -> dict[str, Any]:
    """Pass only when the shards together ran and passed exactly the collected nodes, once each."""
    if len(results) != len(plan) or len(set(collected)) != len(collected) or not collected:
        raise PgAcceptanceError()
    passed: list[str] = []
    for planned, result in zip(plan, results, strict=True):
        if (not isinstance(result, dict) or set(result) != {'nodes', 'passed'}
            or result['nodes'] != sorted(planned) or result['passed'] != sorted(planned)):
            raise PgAcceptanceError()
        passed.extend(result['passed'])
    if Counter(passed) != Counter(collected):
        raise PgAcceptanceError()
    return {'selected': len(collected), 'passed': len(passed), 'report_hash': _report_hash(passed)}


def run_sharded(selectors: tuple[str, ...], shards: int, *, durations_fd: int | None = None) -> dict[str, Any]:
    from app.ops.acceptance_durations import emit_sample
    deadline = time.monotonic() + PROFILE_DEADLINE
    url = os.environ.get('DATABASE_URL', '')
    directory = Path(tempfile.mkdtemp(prefix='pg-acceptance-'))
    if durations_fd is not None:
        emit_sample(durations_fd, DURATION_PREFIX, 'start')
    try:
        collected = _run_workers(directory, [{
            'kind': 'collect', 'selectors': list(selectors), 'cache': 'pg-acceptance-cache-collect',
            'durations_fd': durations_fd}], [{}], deadline)[0]
        if not isinstance(collected, dict) or not isinstance(collected.get('nodes'), list):
            raise PgAcceptanceError()
        nodes = collected['nodes']
        plan = plan_shards(nodes, shards)
        environments = []
        for index, database in enumerate(_create_shard_databases(url, len(plan))):
            vault = directory / f'vault-{index}'
            vault.mkdir()
            environments.append({'DATABASE_URL': database, 'DB_DSN': database, 'VAULT_ROOT': str(vault),
                                 'VAULT_ROOT_TEST': str(vault), 'TEST_VAULT_ROOT': str(vault)})
        results = _run_workers(directory, [{
            'kind': 'shard', 'nodes': list(part), 'cache': f'pg-acceptance-cache-{index}',
            'durations_fd': durations_fd} for index, part in enumerate(plan)], environments, deadline)
        return aggregate_shards(nodes, plan, results)
    finally:
        if durations_fd is not None:
            emit_sample(durations_fd, DURATION_PREFIX, 'end')
        shutil.rmtree(directory, ignore_errors=True)


def _require_reaping_parent() -> None:
    # PID 1 never reaps orphans, so an owned process group could not be seen to end.
    if os.getpid() == 1:
        raise PgAcceptanceError()


def _serve_v1_supervisor(durations_fd: int) -> dict[str, Any]:
    """Run exactly the retained v1 selection, in one process, as a v1 image did."""
    if _selection_hash(PROFILE_DEADLINE, selectors=V1_SELECTORS, minimum_selected=V1_PROFILE.minimum_selected,
                       profile_version=V1_PROFILE.version, shards=None) != V1_PROFILE.selection_hash:
        raise PgAcceptanceError()
    return run_pytest(selectors=V1_SELECTORS, durations_fd=durations_fd)


def _run_manifest(path: Path) -> dict[str, Any]:
    manifest = json.loads(path.read_text())
    arguments = (manifest['source_sha'], manifest['image_digest'], manifest['channel'], manifest['operation_id'])
    binding = V1_PROFILE.binding if receipt_binding(manifest) == V1_PROFILE.binding else CURRENT_BINDING
    expected = {**identity(*arguments), 'profile_version': binding['version'],
                'selection_hash': binding['selection_hash']}
    verify_resources(manifest, binding=binding)
    Path('/scratch/vault').mkdir(parents=True, exist_ok=True)
    # Candidate execution has no host network: only its disposable PG
    # server is reachable in the shared network-none namespace.
    # A copy of stdout that pytest's capture cannot redirect carries
    # the streamed duration lines, so they survive an attach deadline.
    durations_fd = os.dup(1)
    try:
        if binding == CURRENT_BINDING:
            _require_reaping_parent()
            outcome = run_sharded(SELECTORS, SHARDS, durations_fd=durations_fd)
        else:
            outcome = _serve_v1_supervisor(durations_fd)
    finally:
        os.close(durations_fd)
    summary = {**expected, **outcome, 'result': 'passed',
               'resource_tree': manifest['resource_tree'], 'app_image_id': manifest['app_image_id']}
    verify_resources(manifest, binding=binding)
    require_historical_pass(summary, *arguments, binding)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--ci', action='store_true')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--nightly', action='store_true')
    selection.add_argument('--builder-system', action='store_true')
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--worker', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker is not None:
        return _worker(args.worker)
    try:
        if args.ci:
            if args.manifest is not None:
                raise PgAcceptanceError()
            if args.nightly:
                summary = run_pytest(nightly=True)
            elif args.builder_system:
                summary = run_sharded(BUILDER_SYSTEM_SELECTORS, BUILDER_SYSTEM_SHARDS)
            else:
                summary = run_sharded(SELECTORS, SHARDS)
        else:
            if args.manifest is None or args.nightly or args.builder_system:
                raise PgAcceptanceError()
            summary = _run_manifest(args.manifest)
        print('YGGDRASIL_PG_ACCEPTANCE=' + json.dumps(summary, sort_keys=True))
        return 0
    except Exception:
        print('YGGDRASIL_PG_ACCEPTANCE=refused')
        return 78


if __name__ == '__main__':
    status = main()
    if '--worker' in sys.argv[1:]:
        # The result file is written or the refusal printed. A thread that a test left
        # behind must not hold this worker until the deadline.
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(status)
    raise SystemExit(status)
