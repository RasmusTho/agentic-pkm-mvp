"""A guest reboot must bring back only a committed deployment (#6784)."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
import threading
from uuid import uuid4

import pytest

from app.ops import channel_boot
from app.ops.postgres_deploy import DeployPlan, PostgresDeployError
from app.ops import postgres_deploy_linux as linux

pytestmark = pytest.mark.not_pg
REVISION = 'a' * 40
OTHER = 'b' * 40


def _plan(revision=REVISION):
    plan = object.__new__(DeployPlan)
    for name, value in {'revision': revision, 'image_digest': None, 'activation_scope': 'full'}.items():
        object.__setattr__(plan, name, value)
    return plan


class _Journal:
    def __init__(self, directory, terminal, retained=()):
        self.directory, self.terminal = directory, terminal
        self.operation_id = str(uuid4())
        self.plans = {self.operation_id: _plan()}
        self.retained = {}
        for revision, result in retained:
            operation_id = str(uuid4())
            self.plans[operation_id], self.retained[operation_id] = _plan(revision), result
            (directory / f'{operation_id}.receipt.json').write_text('{}')

    def read(self, *, historical=False):
        assert historical
        if self.terminal == 'absent':
            return None
        return SimpleNamespace(operation_id=self.operation_id, terminal_result=self.terminal)

    def operation_receipt(self, operation_id):
        return SimpleNamespace(terminal_result=self.retained[operation_id])

    def operation_request(self, operation_id):
        return ({}, self.plans[operation_id])


class _Effects:
    def __init__(self, tmp_path, terminal='committed', *, retained=(), revision=REVISION, lock=False,
                 unhealthy=(), extra=()):
        self._journal = _Journal(tmp_path, terminal, retained)
        self.events, self.lock, self.unhealthy = [], lock, set(unhealthy)
        services = ['db', 'api', 'worker', 'watcher', 'companion-ui', *extra]
        self.rows = [{
            'id': f'{name}-id', 'service': name, 'oneoff': 'False', 'state': 'exited', 'health': None,
            'image': ('pgvector/pgvector:pg16' if name == 'db' else f'ghcr.io/x/pkm-app:{revision}'),
        } for name in services]

    def journal(self):
        return self._journal

    def lock_present(self):
        return self.lock

    def containers(self):
        return [dict(row) for row in self.rows]

    def materialize_password(self):
        self.events.append('password')

    def start(self, container_id):
        row = next(row for row in self.rows if row['id'] == container_id)
        row['state'] = 'running'
        row['health'] = 'unhealthy' if row['service'] in self.unhealthy else 'healthy'
        self.events.append('start ' + row['service'])

    def alert(self, reason):
        self.events.append('alert ' + reason)


def _boot(effects):
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    operation = channel_boot.ChannelBoot(
        effects, str(uuid4()), nullcontext, monotonic=lambda: clock[0], sleep=sleep,
    )
    operation.run()
    return operation.result()['channel_boot']


def test_committed_channel_starts_database_first_without_deploying(tmp_path):
    effects = _Effects(tmp_path)

    assert _boot(effects) == {'status': 'started'}
    assert effects.events == ['password', 'start db', 'start api', 'start worker', 'start watcher',
                              'start companion-ui']


def test_already_running_channel_is_left_untouched(tmp_path):
    effects = _Effects(tmp_path)
    for row in effects.rows:
        row.update(state='running', health='healthy')

    assert _boot(effects) == {'status': 'started'}
    assert effects.events == ['password']


@pytest.mark.parametrize(('terminal', 'reason'), [
    (None, 'deployment_pending'), ('failed', 'deployment_not_committed'), ('absent', 'no_deployment'),
    ('aborted', 'deployment_not_committed'),
])
def test_pending_journal_refuses_boot_start(tmp_path, terminal, reason):
    effects = _Effects(tmp_path, terminal)

    assert _boot(effects) == {'status': 'refused', 'reason': reason}
    # One alert, no secret read and no started container.
    assert effects.events == ['alert ' + reason]


def test_aborted_attempt_still_starts_the_committed_deployment_it_did_not_replace(tmp_path):
    effects = _Effects(tmp_path, 'aborted', retained=((REVISION, 'committed'),))

    assert _boot(effects) == {'status': 'started'}


@pytest.mark.parametrize('retained', [((OTHER, 'committed'),), ((REVISION, 'failed'),)])
def test_aborted_attempt_never_starts_an_uncommitted_image(tmp_path, retained):
    effects = _Effects(tmp_path, 'aborted', retained=retained)

    assert _boot(effects)['status'] == 'refused'
    assert not any(event.startswith('start') for event in effects.events)


def test_container_of_another_revision_refuses(tmp_path):
    effects = _Effects(tmp_path, revision=OTHER)

    assert _boot(effects) == {'status': 'refused', 'reason': 'container_image_not_committed'}


def test_missing_container_refuses(tmp_path):
    effects = _Effects(tmp_path)
    effects.rows = [row for row in effects.rows if row['service'] != 'worker']

    assert _boot(effects) == {'status': 'refused', 'reason': 'container_missing'}


@pytest.mark.parametrize(('options', 'reason'), [
    ({'lock': True}, 'channel_lock_held'), ({'unhealthy': ('api',)}, 'not_healthy'),
])
def test_unresolved_condition_is_retried_then_alerts_once(tmp_path, options, reason):
    effects = _Effects(tmp_path, **options)

    assert _boot(effects) == {'status': 'refused', 'reason': reason}
    assert [event for event in effects.events if event.startswith('alert')] == ['alert ' + reason]


def test_unknown_services_are_never_started(tmp_path):
    effects = _Effects(tmp_path, extra=('remote-mcp', 'migrate', 'instance-state-init'))

    assert _boot(effects) == {'status': 'started'}
    assert not {'start remote-mcp', 'start migrate', 'start instance-state-init'} & set(effects.events)


def test_failed_alert_does_not_hide_the_refusal(tmp_path):
    effects = _Effects(tmp_path, None)
    effects.alert = lambda _reason: (_ for _ in ()).throw(RuntimeError('synthetic'))

    assert _boot(effects) == {'status': 'refused', 'reason': 'deployment_pending'}


def test_supervisor_refuses_other_operations_while_booting():
    supervisor = linux.DeploymentSupervisor(SimpleNamespace(channel='test'))
    supervisor.boot = SimpleNamespace(finished=threading.Event())

    with pytest.raises(PostgresDeployError):
        supervisor.request({'action': 'prepare'})


@pytest.mark.parametrize('data', [
    {'operation_id': 'x'}, {'operation_id': str(uuid4()), 'extra': 1}, {},
])
def test_malformed_boot_request_is_refused(data):
    with pytest.raises((PostgresDeployError, ValueError)):
        linux.DeploymentSupervisor(SimpleNamespace(channel='test')).request({'action': 'channel-boot', **data})


def test_prod_has_no_boot_path(tmp_path):
    with pytest.raises(PostgresDeployError):
        channel_boot.install_boot_unit('prod', lambda *_a: '', tmp_path)
    with pytest.raises(PostgresDeployError):
        channel_boot.boot('prod', lambda *_a: {})
    with pytest.raises(PostgresDeployError):
        linux.DeploymentSupervisor(SimpleNamespace(channel='prod')).request(
            {'action': 'channel-boot', 'operation_id': str(uuid4())})


def test_unit_install_is_idempotent_and_refuses_a_symlink(tmp_path):
    calls = []
    channel_boot.install_boot_unit('dev', lambda argv: calls.append(argv) or '', tmp_path)
    channel_boot.install_boot_unit('dev', lambda argv: calls.append(argv) or '', tmp_path)
    path = tmp_path / 'yggdrasil-channel-boot-dev.service'

    assert path.read_text() == channel_boot.unit_text('dev')
    assert [argv[1] for argv in calls] == ['daemon-reload', 'enable', 'enable']
    path.unlink()
    path.symlink_to(tmp_path / 'elsewhere')
    with pytest.raises(PostgresDeployError):
        channel_boot.install_boot_unit('dev', lambda argv: '', tmp_path)


def test_client_waits_for_the_supervisor_and_fails_on_refusal():
    answers = iter([ConnectionRefusedError(), {'channel_boot': {'status': 'pending'}},
                    {'channel_boot': {'status': 'started'}}])

    def rpc(_channel, _request):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    channel_boot.boot('dev', rpc, sleep=lambda _seconds: None)
    with pytest.raises(PostgresDeployError):
        channel_boot.boot('dev', lambda *_a: {'channel_boot': {'status': 'refused', 'reason': 'x'}})
