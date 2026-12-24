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
