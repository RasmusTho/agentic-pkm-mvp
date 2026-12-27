"""Exercise source installation with the real channel census and synthetic Docker rows."""
from copy import deepcopy

import pytest

from app.ops import bws_installation_transaction as transaction
from app.ops.postgres_deploy import PostgresDeployError
from tests.ops.test_bws_installation_transaction import _ordinary_terminal_installation_fixture


def _add_container(fixture, service, *, running=True):
    row = deepcopy(fixture.rows[0])
    index = len(fixture.rows) + 1
    row["Id"] = f"{index:064x}"
    row["Config"]["Labels"]["com.docker.compose.service"] = service
    row["State"].update(Status="running" if running else "exited", Running=running,
                        Pid=index if running else 0)
    fixture.rows.append(row)
    return row


@pytest.mark.parametrize("channel", ["dev", "test"])
@pytest.mark.parametrize("running", [True, False], ids=["running", "stopped"])
def test_census_accepts_known_remote_mcp_services(tmp_path, monkeypatch, channel, running):
    fixture = _ordinary_terminal_installation_fixture(tmp_path, monkeypatch, channel)
    for service in ("remote-ingress", "remote-mcp", "remote-consent"):
        _add_container(fixture, service, running=running)

    result = transaction._execute_source_installation(channel, fixture.request, fixture.ports)

    assert result["source_installation"]["status"] == "installed"
    assert len(fixture.preflights) == 4 and len(set(fixture.preflights)) == 1
    snapshot = fixture.preflights[0]
    assert snapshot.running_writers == snapshot.existing_writers == ("api", "watcher", "worker")


@pytest.mark.parametrize("service", ["unknown", "remote-mcp-extra", "remote-admin"])
def test_census_refuses_unknown_service(tmp_path, monkeypatch, service):
    fixture = _ordinary_terminal_installation_fixture(tmp_path, monkeypatch, "dev")
    _add_container(fixture, "remote-mcp")
    _add_container(fixture, service, running=False)

    result = transaction._execute_source_installation("dev", fixture.request, fixture.ports)

    assert result["source_installation"]["status"] == "refused_before_backup"
    assert result["source_installation"]["prebackup_gate"] == "current_writer_snapshot"
    assert "prepare" not in fixture.events


@pytest.mark.parametrize("fault", ["duplicate", "foreign", "oneoff", "paused"])
def test_census_checks_known_remote_mcp_containers(tmp_path, monkeypatch, fault):
    fixture = _ordinary_terminal_installation_fixture(tmp_path, monkeypatch, "test")
    row = _add_container(fixture, "remote-mcp")
    if fault == "duplicate":
        _add_container(fixture, "remote-mcp", running=False)
    elif fault == "foreign":
        row["Config"]["Labels"]["com.docker.compose.project"] = "pkm-dev"
    elif fault == "oneoff":
        row["Config"]["Labels"]["com.docker.compose.oneoff"] = "True"
    else:
        row["State"]["Paused"] = True

    result = transaction._execute_source_installation("test", fixture.request, fixture.ports)

    assert result["source_installation"]["status"] == "refused_before_backup"
    assert result["source_installation"]["prebackup_gate"] == "current_writer_snapshot"


@pytest.mark.parametrize("change", ["replace", "restart", "remove"])
def test_census_detects_remote_mcp_drift(tmp_path, monkeypatch, change):
    fixture = _ordinary_terminal_installation_fixture(tmp_path, monkeypatch, "dev")
    row = _add_container(fixture, "remote-ingress", running=change != "replace")
    preflight = fixture.ports.preflight

    def change_after_baseline(effects, request):
        baseline = preflight(effects, request)
        if len(fixture.preflights) == 1:
            if change == "replace":
                row["Id"] = "f" * 64
            elif change == "restart":
                row["State"]["StartedAt"] = "restarted"
            else:
                fixture.rows.remove(row)
        return baseline

    fixture.ports.preflight = change_after_baseline
    result = transaction._execute_source_installation("dev", fixture.request, fixture.ports)

    assert result["source_installation"]["status"] == "refused_before_backup"
    assert result["source_installation"]["prebackup_gate"] == "qualified_writer_snapshot"
    assert "prepare" not in fixture.events


def test_non_install_source_snapshot_still_refuses_remote_mcp(tmp_path, monkeypatch):
    fixture = _ordinary_terminal_installation_fixture(tmp_path, monkeypatch, "dev")
    effects = fixture.ports.effects(fixture.ports.configuration("dev"))
    effects.source_identity_runtime_snapshot(None, require_running_capture=False, current_state=True)
    _add_container(fixture, "remote-consent")
    with pytest.raises(PostgresDeployError):
        effects.source_identity_runtime_snapshot(None, require_running_capture=False, current_state=True)
