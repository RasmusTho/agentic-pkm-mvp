"""A guest reboot must bring back only a committed deployment (#6784)."""

from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path
import socket
import socketserver
import tempfile
import threading
import time
from types import SimpleNamespace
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
        self.retained, self.failures = {}, {}
        # Oldest first, each with a distinct completion time.
        for age, (revision, result, *failure) in enumerate(retained):
            operation_id = str(uuid4())
            self.plans[operation_id], self.retained[operation_id] = _plan(revision), result
            self.failures[operation_id] = failure[0] if failure else None
            path = directory / f'{operation_id}.receipt.json'
            path.write_text('{}')
            os.utime(path, (1000 + age, 1000 + age))

    def read(self, *, historical=False):
        assert historical
        if self.terminal == 'absent':
            return None
        return SimpleNamespace(operation_id=self.operation_id, terminal_result=self.terminal)

    def operation_receipt(self, operation_id):
        return SimpleNamespace(terminal_result=self.retained[operation_id])

    def deploy_failure(self, operation_id):
        return self.failures.get(operation_id)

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

    def read_password(self):
        return 'synthetic'

    def write_password(self, _password):
        self.events.append('password')

    def start(self, container_id):
        row = next(row for row in self.rows if row['id'] == container_id)
        row['state'] = 'running'
        row['health'] = 'unhealthy' if row['service'] in self.unhealthy else 'healthy'
        self.events.append('start ' + row['service'])

    def alert(self, reason):
        self.events.append('alert ' + reason)


def _boot(effects, reservation=nullcontext):
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    operation = channel_boot.ChannelBoot(
        effects, str(uuid4()), reservation, monotonic=lambda: clock[0], sleep=sleep,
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
    (None, 'deployment_pending'), ('failed', 'failed_deployment_stage_unproven'), ('absent', 'no_deployment'),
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


def _failed_after_commit(tmp_path, failure, *, earlier=(), **options):
    effects = _Effects(tmp_path, 'failed', retained=((REVISION, 'committed'), *earlier), **options)
    journal = effects.journal()
    journal.failures[journal.operation_id] = failure
    return effects


@pytest.mark.parametrize('failure', [
    ('preflight', 'command_failed'), ('image_pull', 'command_failed'),
    ('instance_prepare', 'writer_inventory'),
])
def test_failure_before_migration_starts_the_last_committed_deployment(tmp_path, failure):
    assert _boot(_failed_after_commit(tmp_path, failure)) == {'status': 'started'}


@pytest.mark.parametrize(('failure', 'reason'), [
    (None, 'failed_deployment_stage_unproven'),
    (('unknown', 'command_failed'), 'failed_deployment_stage_unproven'),
    # The wrapper uses this stage both before and after the migration.
    (('source_projection', 'source_worker_failed'), 'failed_deployment_stage_unproven'),
    (('instance_prepare', 'command_failed'), 'failed_deployment_stage_unproven'),
    (('instance_prepare', 'principal_cutover'), 'failed_deployment_stage_unproven'),
    (('migration_apply', 'command_failed'), 'failed_deployment_reached_migration'),
    (('health', 'command_failed'), 'failed_deployment_reached_migration'),
])
def test_failure_not_proven_before_migration_stays_down(tmp_path, failure, reason):
    effects = _failed_after_commit(tmp_path, failure)

    assert _boot(effects) == {'status': 'refused', 'reason': reason}
    assert effects.events == ['alert ' + reason]


@pytest.mark.parametrize('terminal', ['failed', 'aborted'])
def test_an_earlier_failure_after_the_commit_also_blocks(tmp_path, terminal):
    effects = _Effects(tmp_path, terminal, retained=(
        (REVISION, 'committed'), (OTHER, 'failed', ('migration_apply', 'command_failed'))))
    journal = effects.journal()
    journal.failures[journal.operation_id] = ('preflight', 'command_failed')

    assert _boot(effects) == {'status': 'refused', 'reason': 'failed_deployment_reached_migration'}


def test_a_failure_older_than_the_commit_does_not_block(tmp_path):
    effects = _Effects(tmp_path, 'aborted', retained=((OTHER, 'failed'), (REVISION, 'committed')))

    assert _boot(effects) == {'status': 'started'}


def test_an_unknown_deployment_after_the_commit_blocks_until_the_next_commit(tmp_path):
    """The real journal keeps a fenced deployment as a tombstone, without a receipt."""
    from app.ops.postgres_deploy import DeployJournal

    directory = tmp_path / 'journal'
    directory.mkdir(mode=0o700)
    journal = DeployJournal(directory, 'dev')
    clock = iter(range(1, 1000))

    def age():
        # Only the order matters; keep it independent of the clock resolution.
        for path in sorted(directory.iterdir(), key=lambda path: path.stat().st_mtime_ns):
            if path.name not in aged:
                aged.add(path.name)
                stamp = next(clock)
                os.utime(path, (stamp, stamp))

    aged = set()

    def deploy(revision, *stages):
        operation_id, plan = str(uuid4()), DeployPlan('dev', revision, ('db', 'api'), ('postgres-db', 'postgres-api'))
        journal.bind_request(operation_id, plan, False, create=True)
        for stage in ('prepared', 'preflighted', *stages):
            journal.write(operation_id, stage)
        age()
        return operation_id, plan

    deploy(REVISION, 'materialized', 'activating', 'committed')
    unknown, plan = deploy(OTHER, 'materialized', 'activating')
    journal.fence_unknown(unknown, plan, channel_lock_identity=(1, 2, 3))
    age()
    deploy('c' * 40, 'aborted')
    with pytest.raises(channel_boot.ChannelBootRefused) as refused:
        channel_boot.committed_plans(journal)
    assert refused.value.reason == 'failed_deployment_stage_unproven'

    deploy('d' * 40, 'materialized', 'activating', 'committed')
    deploy('e' * 40, 'aborted')
    assert [plan.revision for plan in channel_boot.committed_plans(journal)] == ['d' * 40]


def test_mixed_images_refuse_after_a_harmless_failure(tmp_path):
    effects = _failed_after_commit(tmp_path, ('preflight', 'command_failed'))
    next(row for row in effects.rows if row['service'] == 'worker')['image'] = f'ghcr.io/x/pkm-app:{OTHER}'

    assert _boot(effects) == {'status': 'refused', 'reason': 'container_image_not_committed'}


@pytest.fixture
def real_reservation(tmp_path, monkeypatch):
    """The admission context the supervisor uses, on private test state."""
    from app.ops import bws_installation_admission as admission

    directory = tmp_path.resolve() / 'convergence'
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(admission, '_RUNTIME_DIRECTORY', directory)
    monkeypatch.setattr(admission, '_RECEIPT_DIRECTORY', directory)
    monkeypatch.setattr(admission, '_OWNER_UID', os.geteuid())
    monkeypatch.setattr(admission, '_OWNER_GID', directory.stat().st_gid)

    def open_directory(path):
        # Only the root-owned ancestor walk is replaced; the context is real.
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        return descriptor, os.fstat(descriptor)

    monkeypatch.setattr(admission, '_open_directory', open_directory)
    return lambda: admission.shared_caller_reservation('dev')


def test_refusal_keeps_its_reason_through_the_real_reservation(tmp_path, real_reservation):
    effects = _Effects(tmp_path, None)
    attempts = []
    journal = effects.journal
    effects.journal = lambda: attempts.append(1) or journal()

    assert _boot(effects, real_reservation) == {'status': 'refused', 'reason': 'deployment_pending'}
    # A refusal ends the boot at once instead of retrying for 15 minutes.
    assert len(attempts) == 1


def test_unavailable_reason_survives_the_real_reservation(tmp_path, real_reservation):
    assert _boot(_Effects(tmp_path, lock=True), real_reservation)['reason'] == 'channel_lock_held'


def test_committed_channel_starts_through_the_real_reservation(tmp_path, real_reservation):
    assert _boot(_Effects(tmp_path), real_reservation) == {'status': 'started'}


@pytest.mark.parametrize(('effect', 'reason'), [
    ('journal', 'journal_failed'), ('containers', 'census_failed'),
    ('read_password', 'secret_read_failed'), ('write_password', 'password_write_failed'),
    ('start', 'container_start_failed'),
])
def test_unexpected_error_names_its_phase(tmp_path, real_reservation, effect, reason):
    effects = _Effects(tmp_path)

    def broken(*_args):
        raise RuntimeError('secret-canary')

    setattr(effects, effect, broken)
    assert _boot(effects, real_reservation) == {'status': 'refused', 'reason': reason}


def test_refused_reservation_names_its_phase(tmp_path):
    def refused():
        raise RuntimeError('synthetic')

    assert _boot(_Effects(tmp_path), refused) == {'status': 'refused', 'reason': 'reservation_failed'}


def test_failed_deploy_retains_its_fixed_stage(tmp_path, monkeypatch):
    from app.ops.postgres_deploy import DeployJournal

    directory = tmp_path / 'journal'
    directory.mkdir(mode=0o700)
    journal, operation_id = DeployJournal(directory, 'dev'), str(uuid4())
    monkeypatch.setattr(linux, '_emit_native_diagnostic', lambda _payload: None)
    monkeypatch.setattr(linux.subprocess, 'run', lambda *_a, **_k: SimpleNamespace(
        returncode=1, stdout='', stderr='secret-canary\nYGGDRASIL_DEPLOY_FAILURE_STAGE=image_pull\n'))

    with pytest.raises(PostgresDeployError):
        linux._command(['x'], deploy_diagnostics=True, retain_deploy_failure=(
            lambda stage, step: journal.record_deploy_failure(operation_id, stage, step)))

    assert journal.deploy_failure(operation_id) == ('image_pull', 'command_failed')
    assert journal.deploy_failure(str(uuid4())) is None
    assert 'secret-canary' not in ''.join(path.read_text() for path in directory.iterdir())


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


def test_prod_boot_unit_is_installed_after_commit(tmp_path, monkeypatch):
    calls, diagnostics = [], []
    install = channel_boot.install_boot_unit
    monkeypatch.setattr(channel_boot, 'install_boot_unit',
                        lambda channel, command: install(channel, command, tmp_path))
    monkeypatch.setattr(channel_boot, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(channel_boot.os, 'geteuid', lambda: 0)

    channel_boot.install_boot_unit_after_commit(
        SimpleNamespace(terminal_result='committed'), 'prod',
        lambda argv: calls.append(argv) or '', diagnostics.append,
    )

    text = (tmp_path / 'yggdrasil-channel-boot-prod.service').read_text()
    assert text == channel_boot.unit_text('prod')
    assert 'Requires=docker.service yggdrasil-bws-deploy@prod.service' in text
    assert 'ExecStart=/usr/local/libexec/yggdrasil-bws-deploy channel-boot prod' in text
    assert calls == [['systemctl', 'daemon-reload'],
                     ['systemctl', 'enable', 'yggdrasil-channel-boot-prod.service']]
    assert diagnostics == []


@pytest.mark.usefixtures("real_reservation")
def test_prod_boot_request_is_served(tmp_path, monkeypatch):
    from app.ops import bws_installation_admission as admission

    effects = _Effects(tmp_path)
    write_password = effects.write_password

    def write_under_reservation(password):
        assert admission.cleanup_must_skip('prod')
        write_password(password)

    monkeypatch.setattr(effects, 'write_password', write_under_reservation)
    monkeypatch.setattr(channel_boot, '_ATTEMPT_DEADLINE_SECONDS', 0)
    monkeypatch.setattr(channel_boot, 'ChannelBootEffects', lambda *_args: effects)
    monkeypatch.setattr(linux, 'PasswordSource', lambda _config: None)
    supervisor = linux.DeploymentSupervisor(SimpleNamespace(channel='prod'))
    monkeypatch.setattr(supervisor, '_require_current_config', lambda: None)
    channels = []

    def rpc(channel, request):
        channels.append(channel)
        return supervisor.request(request)

    channel_boot.boot('prod', rpc, sleep=lambda _seconds: None)

    assert set(channels) == {'prod'}
    assert effects.events[:2] == ['password', 'start db']
    assert supervisor.boot.reason is None
    assert not admission.cleanup_must_skip('prod')


def test_unknown_channel_has_no_boot_path(tmp_path):
    with pytest.raises(PostgresDeployError):
        channel_boot.install_boot_unit('stage', lambda *_a: '', tmp_path)
    with pytest.raises(PostgresDeployError):
        channel_boot.boot('stage', lambda *_a: {})
    with pytest.raises(PostgresDeployError):
        linux.DeploymentSupervisor(SimpleNamespace(channel='stage')).request(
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


@pytest.mark.parametrize(('answer', 'code'), [
    ('started', 0), ('refused', channel_boot.REFUSED_EXIT_CODE), ('not_admitted', 78),
])
def test_client_exit_code_separates_an_answer_from_a_refused_admission(monkeypatch, answer, code):
    from app.ops import bws_installation_admission as admission

    monkeypatch.setattr(admission, 'shared_caller_reservation', lambda _channel: nullcontext())

    def rpc(_channel, _request):
        if answer == 'not_admitted':
            raise admission.InstallationAdmissionRefused('synthetic')
        return {'channel_boot': {'status': answer, **({} if answer == 'started' else {'reason': 'x'})}}

    monkeypatch.setattr(linux, 'rpc', rpc)
    assert linux.main(['channel-boot', 'dev']) == code


@pytest.mark.parametrize(('boot', 'answer', 'alerts'), [
    (None, 'requested', ['start_not_admitted']),
    # An earlier start that succeeded says nothing about this one.
    (('finished', None), 'requested', ['start_not_admitted']),
    (('finished', 'deployment_pending'), 'already_owned', []),
    (('running', None), 'already_owned', []),
])
def test_unanswered_boot_alert_is_pushed_without_a_reservation(monkeypatch, boot, answer, alerts):
    """The real socket server answers while every reservation is refused."""
    from app.ops import bws_installation_admission as admission

    def refused(_channel):
        raise admission.InstallationAdmissionRefused('synthetic')

    pushed = []
    monkeypatch.setattr(admission, 'shared_caller_reservation', refused)
    monkeypatch.setattr(linux.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(linux.sys, 'platform', 'linux')
    monkeypatch.setattr(linux, '_root_directory', lambda _path: None)
    monkeypatch.setattr(channel_boot.ChannelBootEffects, 'alert', lambda _self, reason: pushed.append(reason))
    supervisor = linux.DeploymentSupervisor(SimpleNamespace(channel='dev'))
    if boot is not None:
        finished = threading.Event()
        if boot[0] == 'finished':
            finished.set()
        supervisor.boot = SimpleNamespace(finished=finished, reason=boot[1])
    monkeypatch.setattr(linux, 'DeploymentSupervisor', lambda _config: supervisor)
    servers = []
    activate = socketserver.UnixStreamServer.server_activate
    monkeypatch.setattr(socketserver.UnixStreamServer, 'server_activate',
                        lambda self: (servers.append(self), activate(self)))

    def ask(path, action):
        deadline = time.monotonic() + 10
        while True:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(10)
                try:
                    connection.connect(str(path))
                except OSError:
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                    continue
                connection.sendall((json.dumps({'action': action}) + '\n').encode())
                with connection.makefile('rb') as stream:
                    return json.loads(stream.readline())

    # A Unix socket path must stay short, so it cannot live under tmp_path.
    with tempfile.TemporaryDirectory(dir='/tmp') as directory:
        path = Path(directory) / 'dev.sock'
        thread = threading.Thread(target=linux.serve, daemon=True, args=(
            SimpleNamespace(channel='dev', socket_path=path),))
        thread.start()
        try:
            assert ask(path, 'channel-boot-alert') == {'channel_boot_alert': answer}
            assert ask(path, 'channel-boot') == {'refused': True}
        finally:
            # `serve` narrows the process umask until it ends.
            for server in servers:
                server.shutdown()
            thread.join(10)
        assert not thread.is_alive()
    assert pushed == alerts
