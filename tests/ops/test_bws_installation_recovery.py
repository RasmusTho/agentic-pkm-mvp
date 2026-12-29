"""A refused supervisor upgrade must return to a running old supervisor (#6785)."""

from __future__ import annotations

import pytest

from app.ops import bws_installation_transaction as transaction
from tests.ops.test_bws_installation_transaction import _transaction_fixture

_PERMIT_LAUNCHER = b"bws-source-installation-start.v1 restored-old launcher"


def _recoverable(*, start_error=False, consume_error=False, drift_after_start=False,
                 final_error=False, stop_error=False, socket_error=False, dead=False, **options):
    request, ports, admission, service, events, old_state, _candidate = _transaction_fixture(
        profile_mismatch=True, **options,
    )
    service.launcher_before = _PERMIT_LAUNCHER

    def start_restored_old():
        assert service.phase in {"stopped_checked", "new_stopped_checked"}
        assert admission.start_authorization is not None
        service.phase = "restore_start_requested"
        events.append("start_restored_old")
        if start_error:
            raise RuntimeError("synthetic start failure")

    def require_restored_old_kernel():
        assert service.phase == "restore_start_requested"
        if dead:
            raise RuntimeError("synthetic exited process")
        service.phase = "old_kernel_restored"
        events.append("restored_old_kernel")

    def require_same_restored_old_kernel():
        assert service.phase == "old_kernel_restored"
        events.append("same_restored_old_kernel")
        if final_error and "runtime_close" in events:
            raise RuntimeError("synthetic late drift")

    def stop_restored_old():
        assert service.phase == "old_kernel_restored"
        if stop_error:
            raise RuntimeError("synthetic stop failure")
        service.phase = "restored_stopped_checked"
        events.append("stop_restored_old")

    def stop_unproved_restored_start():
        assert service.phase == "restore_start_requested"
        if stop_error:
            raise RuntimeError("synthetic stop failure")
        service.phase = "restored_stopped_checked"
        events.append("stop_unproved_start")

    def require_supervisor_socket(_channel):
        events.append("socket_ready")
        if socket_error:
            raise OSError("synthetic refused socket")

    ports.require_supervisor_socket = require_supervisor_socket
    service.stop_unproved_restored_start = stop_unproved_restored_start
    service.start_restored_old = start_restored_old
    service.require_restored_old_kernel = require_restored_old_kernel
    service.require_same_restored_old_kernel = require_same_restored_old_kernel
    service.stop_restored_old = stop_restored_old
    service.require_stopped = lambda: events.append("require_stopped")

    confirm = admission.confirm_service_start_consumed

    def consumed(phase, generation):
        if consume_error and phase == "restored-old":
            raise RuntimeError("synthetic unconsumed permit")
        confirm(phase, generation)

    admission.confirm_service_start_consumed = consumed
    if drift_after_start:
        ports.old_state = lambda *_args: (
            {**old_state, "disk_state_sha256": "0" * 64} if "start_restored_old" in events else old_state
        )
    return request, ports, admission, service, events, old_state


def test_refused_new_supervisor_restores_running_old():
    request, ports, admission, service, events, _old = _recoverable()

    receipt = transaction._execute_source_installation("dev", request, ports)["source_installation"]

    assert receipt["status"] == "compensated_restored"
    assert service.phase == "old_kernel_restored"
    assert "stop_restored_old" not in events
    assert events.index("stop_new") < events.index("compensate_same_handle") < events.index("handle_close")
    assert events.index("handle_close") < events.index("authorize_start_restored-old")
    assert events.index("start_restored_old") < events.index("consume_start_restored-old")
    assert events.index("runtime_close") < events.index("admission_complete")
    assert events.index("admission_complete") < events.index("retire_channel_owner")
    assert admission.receipt == receipt


def test_unproven_restore_stays_stopped():
    request, ports, _admission, service, events, old_state = _recoverable()
    ports.old_state = lambda *_args: (
        {**old_state, "disk_state_sha256": "0" * 64}
        if "compensate_same_handle" in events else old_state
    )

    receipt = transaction._execute_source_installation("dev", request, ports)["source_installation"]

    assert receipt["status"] == "compensated_stopped"
    assert service.phase == "new_stopped_checked"
    assert "start_restored_old" not in events
    assert "retire_channel_owner" not in events


@pytest.mark.parametrize("fault", [
    "start_error", "consume_error", "dead", "socket_error", "drift_after_start",
])
def test_failed_restart_stops_the_restored_process_and_retains_owner(fault):
    request, ports, admission, service, events, _old = _recoverable(**{fault: True})

    receipt = transaction._execute_source_installation("dev", request, ports)["source_installation"]

    assert receipt["status"] == "compensated_stopped"
    assert service.phase == "restored_stopped_checked"
    assert ("stop_unproved_start" in events) is (fault in {"start_error", "consume_error", "dead"})
    assert ("stop_restored_old" in events) is (fault in {"socket_error", "drift_after_start"})
    assert "retire_channel_owner" not in events
    assert admission.start_authorization is None


def test_restored_process_that_cannot_be_stopped_never_gets_a_receipt():
    request, ports, admission, _service, events, _old = _recoverable(
        drift_after_start=True, stop_error=True,
    )

    with pytest.raises(RuntimeError):
        transaction._execute_source_installation("dev", request, ports)

    assert admission.receipt is None
    assert "retire_channel_owner" not in events


@pytest.mark.parametrize("option", [{"final_error": True}, {"preflight_drift_at": 4}])
def test_late_drift_stops_the_restored_process(option):
    request, ports, _admission, service, events, _old = _recoverable(**option)

    receipt = transaction._execute_source_installation("dev", request, ports)["source_installation"]

    assert receipt["status"] == "unknown"
    assert service.phase == "restored_stopped_checked"
    assert "retire_channel_owner" not in events


def test_unreadable_disk_state_before_restart_stays_stopped():
    request, ports, _admission, service, events, old_state = _recoverable()

    def unreadable_after_compensation(*_args):
        if "compensate_same_handle" in events:
            raise RuntimeError("synthetic scan failure")
        return old_state

    ports.old_state = unreadable_after_compensation
    receipt = transaction._execute_source_installation("dev", request, ports)["source_installation"]

    assert receipt["status"] == "compensated_stopped"
    assert "start_restored_old" not in events


def test_launcher_without_start_permit_support_stays_stopped():
    request, ports, _admission, service, events, _old = _recoverable()
    service.launcher_before = b"legacy launcher bytes"

    receipt = transaction._execute_source_installation("dev", request, ports)["source_installation"]

    assert receipt["status"] == "compensated_stopped"
    assert "start_restored_old" not in events


@pytest.mark.parametrize("outcome", ["lost_response", "interrupted", "unknown", "compensated_stopped", "refused"])
def test_prod_source_recovery_is_operation_bound(tmp_path, monkeypatch, outcome):
    import json
    import os
    from pathlib import Path
    import sys
    from app.ops import bws_installation_admission as owners
    from app.ops import postgres_deploy_linux as linux
    from scripts import postgres_deploy_service as launcher
    from tests.deploy.bws_fixture_support import _protected_temp_path
    from tests.deploy.bws_prod_fixture import prod_case

    with _protected_temp_path(tmp_path, repository_root=Path(__file__).resolve().parents[2]) as work:
        case = prod_case(work, monkeypatch)
        request = case.request
        monkeypatch.setattr(sys, "_yggdrasil_bws_source_rpc_process", os.getpid(), raising=False)
        monkeypatch.setattr(sys, "_yggdrasil_bws_candidate_checkout", str(case.root), raising=False)
        ports = transaction._NativePorts()
        ports.configuration("prod")
        effects = linux.LinuxEffects(case.config)
        effects.operation_id = request["operation_id"]
        owner = {"kind": "bws-source-installation", "channel": "prod", "operation_id": request["operation_id"],
                 "candidate_sha": request["candidate_sha"], "image_digest": request["image_digest"]}
        lock = case.config.root / "config/deploy/prod.env.lock/bws-owner"
        recovery = {**request, "action": "source-installation-reconcile"}

        def reconcile(**change):
            return transaction.reconcile_source_installation("prod", {**recovery, **change})["source_installation"]

        with pytest.raises(linux.PostgresDeployError):
            with effects.channel_lock(journal=case.config.journal, owner_marker=owner, retire_terminal=False):
                pytest.fail("unowned channel lock")
        with pytest.raises(ConnectionError):
            with ports.admission("prod", request) as lease:
                with effects.channel_lock(journal=case.config.journal, owner_marker=owner, retire_terminal=False,
                                          source_admission=lease):
                    assert reconcile()["reason"] == "global_lock_active"
                    if outcome != "interrupted":
                        receipt = transaction._receipt(
                            {**request, "channel": "prod"},
                            status={"lost_response": "installed", "refused": "refused_before_stop"}.get(outcome, outcome),
                            old_generation="1" * 64, new_generation="2" * 64, backup_manifest="3" * 64,
                        )
                        expected = lease.complete(receipt)
                    raise ConnectionError
        original = case.owner.read_bytes()
        assert owners.cleanup_must_skip("prod")
        original_lock = lock.read_bytes()
        for change in ({"operation_id": "11111111-2222-4333-8444-555555555555"}, {"candidate_sha": "f" * 40},
                       {"image_digest": "sha256:" + "f" * 64}, {"bundle_name": "other"}):
            assert reconcile(**change)["reason"] == "owner_mismatch"
            assert lock.read_bytes() == original_lock and case.owner.read_bytes() == original

        # No fresh production authority or service/image effects during readback.
        case.grant.unlink()
        case.proof.unlink()
        monkeypatch.setattr(linux, "_command", lambda *_a, **_kw: pytest.fail("unexpected recovery effect"))
        if outcome == "lost_response":
            config = case.grant.parent / "prod.json"
            original_config = config.read_bytes()
            original_root = case.config.root
            replacement = work / "other-root"
            (replacement / "config/deploy").mkdir(parents=True)
            case.config.root = replacement
            config.write_text(json.dumps({"root": str(replacement)}))
            assert reconcile()["status"] == "unresolved"
            assert lock.read_bytes() == original_lock and case.owner.read_bytes() == original
            case.config.root = original_root
            config.write_bytes(original_config)
            parent = lock.parent.parent
            parent.rename(parent.with_name("saved"))
            parent.mkdir()
            assert reconcile()["status"] == "unresolved"
            assert case.owner.read_bytes() == original
            parent.rmdir()
            parent.with_name("saved").rename(parent)
        if outcome == "interrupted":
            assert reconcile()["status"] == "unresolved" and not case.receipt.exists()
        else:
            assert reconcile() == expected
            assert reconcile() == expected
        if outcome in {"lost_response", "refused"}:
            assert not lock.parent.exists() and not owners.cleanup_must_skip("prod")
            # A pre-#7060 caller cannot read a nonempty PROD owner, even a terminal one.
            assert case.owner.read_bytes() == b""
            assert (case.runtime / f"bws-source-installation-{request['operation_id']}.terminal-owner.json").read_bytes() == original
            return
        assert case.owner.read_bytes() == original and lock.read_bytes() == original_lock
        assert owners.cleanup_must_skip("prod")
        assert launcher._dispatch(case.root, "prod", ["cleanup", "prod"]) == 0
        with pytest.raises(owners.InstallationAdmissionRefused):
            with owners.shared_caller_reservation("dev"):
                pytest.fail("uncertain production operation no longer fenced")
