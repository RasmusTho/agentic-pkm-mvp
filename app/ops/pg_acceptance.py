"""The retained PG acceptance selection, shared by Actions and native verification."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any
from uuid import UUID

PROFILE_VERSION = 'postmerge-pg.v1'
TEST_TIMEOUT = 120
PROFILE_DEADLINE = 5400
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
    'tests/builderops/test_owner_fact_producers.py',
    'tests/api/test_devui_owner_facts.py',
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
LEGACY_PROFILE_VERSION = 'postmerge-pg.v1'
LEGACY_PROFILE_DEADLINE = 3600
LEGACY_TEST_TIMEOUT = 120
LEGACY_MINIMUM_SELECTED = 65
LEGACY_POSTGRES_IMAGE = (
    'mirror.gcr.io/pgvector/pgvector:pg16@'
    'sha256:7b822b0aac60967beb1ea5e576b8602c94c300a157d187f385ae3e0da199b90a'
)


def _selection_hash(
    deadline: int, *, selectors: tuple[str, ...] = SELECTORS,
    test_timeout: int = TEST_TIMEOUT, minimum_selected: int = MINIMUM_SELECTED,
    postgres_image: str = POSTGRES_IMAGE, profile_version: str = PROFILE_VERSION,
) -> str:
    return hashlib.sha256(json.dumps(
        [profile_version, selectors, 'pg', test_timeout, 'thread', minimum_selected, postgres_image, deadline],
        separators=(',', ':'),
    ).encode()).hexdigest()


SELECTION_HASH = _selection_hash(PROFILE_DEADLINE)
# The previous finite profile is retained only for authenticated terminal reads.
# New admission and every newly written receipt remain bound to SELECTION_HASH.
# This is the immutable C2 envelope hash. It is deliberately pinned rather
# than recomputed from today's selector inventory: a future selector change
# must not silently reinterpret retained terminal history.
LEGACY_SELECTION_HASH = 'ee37e3f865bfcdcb3de2345030bc5df7ab396a72de55d94f280e961887e4c381'


def _legacy_policy_is_unchanged() -> bool:
    """Fail closed if current source no longer describes the retained C2 policy."""
    return (
        len(SELECTORS) == LEGACY_MINIMUM_SELECTED
        and _selection_hash(
            LEGACY_PROFILE_DEADLINE,
            test_timeout=LEGACY_TEST_TIMEOUT,
            minimum_selected=LEGACY_MINIMUM_SELECTED,
            postgres_image=LEGACY_POSTGRES_IMAGE,
            profile_version=LEGACY_PROFILE_VERSION,
        ) == LEGACY_SELECTION_HASH
    )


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


def _profile_identity(
    sha: str, digest: str, channel: str, operation_id: str, selection_hash: str,
) -> dict[str, str]:
    if selection_hash not in {SELECTION_HASH, LEGACY_SELECTION_HASH}:
        raise PgAcceptanceError()
    if selection_hash == LEGACY_SELECTION_HASH:
        if not _legacy_policy_is_unchanged():
            raise PgAcceptanceError()
        # Keep the shared identity grammar (SHA, digest, channel and UUID)
        # even though the policy fields below are pinned to C2.
        current = identity(sha, digest, channel, operation_id)
        expected = {
            'profile_version': LEGACY_PROFILE_VERSION,
            'selection_hash': LEGACY_SELECTION_HASH,
            'source_sha': sha, 'image_digest': digest,
            'channel': channel, 'operation_id': operation_id,
        }
        if any(current[key] != expected[key] for key in ('source_sha', 'image_digest', 'channel', 'operation_id')):
            raise PgAcceptanceError()
    else:
        expected = identity(sha, digest, channel, operation_id)
    return {**expected, 'selection_hash': selection_hash}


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
    if (not isinstance(verification_profile, dict)
        or set(verification_profile) != {'version', 'selection_hash'}
        or verification_profile.get('selection_hash') not in {SELECTION_HASH, LEGACY_SELECTION_HASH}
        or (
            verification_profile.get('selection_hash') == SELECTION_HASH
            and verification_profile.get('version') != PROFILE_VERSION
        )
        or (
            verification_profile.get('selection_hash') == LEGACY_SELECTION_HASH
            and verification_profile.get('version') != LEGACY_PROFILE_VERSION
        )):
        raise PgAcceptanceError()
    expected = _profile_identity(
        sha, digest, channel, operation_id, verification_profile['selection_hash'],
    )
    if verification_profile != {
        'version': expected['profile_version'], 'selection_hash': expected['selection_hash'],
    }:
        raise PgAcceptanceError()
    _require_pass_for_identity(
        result, expected,
        minimum_selected=LEGACY_MINIMUM_SELECTED
        if verification_profile['selection_hash'] == LEGACY_SELECTION_HASH else MINIMUM_SELECTED,
    )


def pytest_arguments(*, nightly: bool = False) -> list[str]:
    selectors = NIGHTLY_SELECTORS if nightly else SELECTORS
    config = ['-c', '/dev/null', '--rootdir=.'] if nightly else []
    return [*config, '-vv', '--durations=20', '-m', 'pg', *selectors, '--tb=short',
            '-p', 'timeout', '--timeout=' + str(TEST_TIMEOUT), '--timeout-method=thread',
            '-o', 'cache_dir=/tmp/pg-acceptance-cache']


class RequiredResults:
    """No empty/missing selector, skip, xfail, collection error or timeout is a pass."""
    def __init__(self, *, selectors: tuple[str, ...] | None = None) -> None:
        self.selectors = SELECTORS if selectors is None else selectors
        self.nodes: set[str] = set()
        self.passed: set[str] = set()
        self.bad = False

    def pytest_collection_finish(self, session: Any) -> None:
        import pytest
        self.nodes = {item.nodeid for item in session.items}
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
        report_hash = hashlib.sha256(json.dumps(sorted(self.passed), separators=(',', ':')).encode()).hexdigest()
        return {'selected': len(self.nodes), 'passed': len(self.passed), 'report_hash': report_hash}


def verify_resources(manifest: dict[str, Any], *, root: Path = Path('/app')) -> None:
    """Check resources and baked Python modules without importing tooling code."""
    if (manifest.get('profile_version') != PROFILE_VERSION
        or manifest.get('selection_hash') != SELECTION_HASH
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


def run_pytest(*, nightly: bool = False, durations_fd: int | None = None) -> dict[str, Any]:
    import pytest
    selectors = NIGHTLY_SELECTORS if nightly else SELECTORS
    plugin = RequiredResults(selectors=selectors)
    plugins: list[Any] = [plugin]
    if durations_fd is not None:
        # Imported only after verify_resources has checked the baked modules.
        from app.ops.acceptance_durations import DurationRecorder, emit_sample
        from app.ops.acceptance_failures import FailureRecorder
        emit_sample(durations_fd, DURATION_PREFIX, 'start')
        plugins.append(DurationRecorder(durations_fd, DURATION_PREFIX))
        plugins.append(FailureRecorder(durations_fd, FAILURE_PREFIX))
    try:
        exit_status = int(pytest.main(pytest_arguments(nightly=nightly), plugins=plugins))
    finally:
        if durations_fd is not None:
            emit_sample(durations_fd, DURATION_PREFIX, 'end')
    summary = plugin.summary(exit_status)
    if nightly:
        summary.update(required_selectors=list(selectors), passed_nodeids=sorted(plugin.passed))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--ci', action='store_true')
    parser.add_argument('--nightly', action='store_true')
    parser.add_argument('--manifest', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.ci:
            if args.manifest is not None:
                raise PgAcceptanceError()
            summary = run_pytest(nightly=args.nightly)
        else:
            if args.manifest is None or args.nightly:
                raise PgAcceptanceError()
            manifest = json.loads(args.manifest.read_text())
            expected = identity(manifest['source_sha'], manifest['image_digest'],
                                manifest['channel'], manifest['operation_id'])
            verify_resources(manifest)
            Path('/scratch/vault').mkdir(parents=True, exist_ok=True)
            # Candidate execution has no host network: only its disposable PG
            # server is reachable in the shared network-none namespace.
            # A copy of stdout that pytest's capture cannot redirect carries
            # the streamed duration lines, so they survive an attach deadline.
            durations_fd = os.dup(1)
            try:
                summary = {**expected, **run_pytest(durations_fd=durations_fd), 'result': 'passed',
                           'resource_tree': manifest['resource_tree'], 'app_image_id': manifest['app_image_id']}
            finally:
                os.close(durations_fd)
            verify_resources(manifest)
            require_pass(summary, manifest['source_sha'], manifest['image_digest'],
                         manifest['channel'], manifest['operation_id'])
        print('YGGDRASIL_PG_ACCEPTANCE=' + json.dumps(summary, sort_keys=True))
        return 0
    except Exception:
        print('YGGDRASIL_PG_ACCEPTANCE=refused')
        return 78


if __name__ == '__main__':
    raise SystemExit(main())
