"""A deploy journal read that overlaps an atomic replacement (#6840).

Writers replace these files with a rename. A reader that opened the previous
version just before the rename holds an unlinked file (``st_nlink == 0``).
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.ops import postgres_deploy as deploy
from app.ops import postgres_deploy_host as host
from app.ops import postgres_deploy_linux as linux
from app.ops.host_secret_controller import HostSecretController
from app.ops.postgres_deploy import (
    AuthorityCutover, DeployJournal, DeployPlan, DeployReceipt, PostgresDeployError,
    TestRecoveryRequest as RecoveryRequest,
)

READERS = (
    'journal_read', 'journal_read_json', 'journal_bind_request', 'journal_bound_request',
    'linux_private_json', 'linux_private_recovery_json', 'host_test_recovery_marker',
)


@dataclass
class _Reader:
    """One production reader; only the current payload gives the expected result."""

    path: Path
    previous: dict[str, Any]
    current: dict[str, Any]
    read: Callable[[], Any]
    expected: Any
    owner: int


def _replace(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_name(path.name + '.' + uuid4().hex)
    temporary.write_text(json.dumps(payload))
    temporary.chmod(0o600)
    os.replace(temporary, path)


def _reader(name: str, tmp_path: Path) -> _Reader:
    directory = tmp_path.resolve() / 'journal'
    directory.mkdir(mode=0o700)
    journal = DeployJournal(directory, 'dev')
    owner = os.geteuid()
    previous_id, current_id = str(uuid4()), str(uuid4())
    plan = DeployPlan('dev', 'a' * 40, ('db',), ('postgres-db',))
    requests = [
        {'operation_id': operation_id, 'plan': json.loads(json.dumps(plan.payload())), 'bootstrap': False}
        for operation_id in (previous_id, current_id)
    ]
    receipts = [
        DeployReceipt(current_id, 'dev', 'deploy', stage, None) for stage in ('prepared', 'preflighted')
    ]
    states: list[dict[str, Any]] = [{'state': 'previous'}, {'state': 'current'}]
    if name == 'journal_read':
        case = _Reader(directory / 'dev.json', receipts[0].payload(), receipts[1].payload(),
                       journal.read, receipts[1], owner)
    elif name == 'journal_read_json':
        case = _Reader(directory / 'state.json', *states,
                       lambda: journal._read_json('state.json', limit=4096), states[1], owner)
    elif name == 'journal_bind_request':
        case = _Reader(directory / 'dev.request.json', *requests,
                       lambda: journal.bind_request(current_id, plan, False), None, owner)
    elif name == 'journal_bound_request':
        case = _Reader(directory / 'dev.request.json', *requests,
                       lambda: journal.bound_plan(current_id), plan, owner)
    elif name == 'linux_private_json':
        path = directory / 'root.json'
        case = _Reader(path, *states, lambda: linux._private_json(path), states[1], 0)
    elif name == 'linux_private_recovery_json':
        path = directory / 'recovery.json'
        case = _Reader(path, *states, lambda: linux._private_recovery_json(path, owner), states[1], owner)
    else:
        controller = HostSecretController(directory)
        request = RecoveryRequest(
            previous_id,
            DeployPlan('test', 'd' * 40, ('db',), ('postgres-db',), False, 'sha256:' + '4' * 64, True),
            AuthorityCutover('test-binding', '/srv/ygg/test-vault', '/srv/ygg/test-state'),
        )
        path = host._test_recovery_marker_path(controller, request)
        markers = []
        for state in ('resetting', 'ready'):
            host._write_test_recovery_marker(controller, request, state, current_id)
            markers.append(json.loads(path.read_text()))

        def read_state() -> str:
            marker = host._read_test_recovery_marker(controller, request)
            assert marker is not None
            return marker['state']

        case = _Reader(path, markers[0], markers[1], read_state, 'ready', owner)
    _replace(case.path, case.previous)
    return case


class _Interleaving:
    """Act between ``open`` and ``fstat`` of the file that currently has the name."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, case: _Reader) -> None:
        self.opens = 0
        self.before_fstat: Callable[[], None] = lambda: None
        self.owner = case.owner
        real_open, real_fstat = os.open, os.fstat

        def traced_open(path, *args, **kwargs):
            self.opens += os.path.basename(os.fspath(path)) == case.path.name
            return real_open(path, *args, **kwargs)

        def traced_fstat(descriptor):
            info = real_fstat(descriptor)
            named = os.stat(case.path)
            if (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino):
                return info
            owner = self.owner
            self.before_fstat()
            info = real_fstat(descriptor)
            return SimpleNamespace(
                st_mode=info.st_mode, st_nlink=info.st_nlink, st_size=info.st_size, st_uid=owner,
            )

        monkeypatch.setattr(os, 'open', traced_open)
        monkeypatch.setattr(os, 'fstat', traced_fstat)


UNTRUSTED = ('hard_linked', 'wrong_owner', 'wrong_mode', 'oversize')


def _distrust(kind: str, case: _Reader, interleaving: _Interleaving) -> None:
    if kind == 'hard_linked':
        os.link(case.path, case.path.with_name('second-name'))
    elif kind == 'wrong_owner':
        interleaving.owner = os.geteuid() + 1
    elif kind == 'wrong_mode':
        case.path.chmod(0o640)
    else:
        # Trailing spaces keep the JSON valid, so only the size can refuse it.
        with case.path.open('a') as target:
            target.write(' ' * 70000)


@pytest.mark.parametrize('name', READERS)
def test_read_during_replacement_returns_current_version(name, tmp_path, monkeypatch):
    case = _reader(name, tmp_path)
    interleaving = _Interleaving(monkeypatch, case)

    def replace_once() -> None:
        interleaving.before_fstat = lambda: None
        _replace(case.path, case.current)

    interleaving.before_fstat = replace_once
    assert case.read() == case.expected
    assert interleaving.opens >= 2


@pytest.mark.parametrize('name', READERS)
def test_read_refuses_after_retry_limit(name, tmp_path, monkeypatch):
    case = _reader(name, tmp_path)
    interleaving = _Interleaving(monkeypatch, case)
    interleaving.before_fstat = lambda: _replace(case.path, case.current)
    with pytest.raises(PostgresDeployError):
        case.read()
    assert interleaving.opens == deploy.REPLACED_FILE_OPEN_ATTEMPTS


@pytest.mark.parametrize('kind', UNTRUSTED)
@pytest.mark.parametrize('name', READERS)
def test_untrusted_file_is_refused_without_retry(name, kind, tmp_path, monkeypatch):
    case = _reader(name, tmp_path)
    _replace(case.path, case.current)
    interleaving = _Interleaving(monkeypatch, case)
    _distrust(kind, case, interleaving)
    with pytest.raises(PostgresDeployError):
        case.read()
    assert interleaving.opens == 1


@pytest.mark.parametrize('kind', UNTRUSTED)
@pytest.mark.parametrize('name', READERS)
def test_untrusted_replacement_is_refused(name, kind, tmp_path, monkeypatch):
    case = _reader(name, tmp_path)
    interleaving = _Interleaving(monkeypatch, case)

    def replace_once() -> None:
        interleaving.before_fstat = lambda: None
        _replace(case.path, case.current)
        _distrust(kind, case, interleaving)

    interleaving.before_fstat = replace_once
    with pytest.raises(PostgresDeployError):
        case.read()
    assert interleaving.opens == 2
