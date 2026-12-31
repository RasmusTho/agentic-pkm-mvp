"""Start the last committed deployment after a guest reboot (#6784).

This is not a deploy path. It never pulls, migrates, recreates a container or
selects an image. It restores the tmpfs database password and starts the
containers that the last committed deployment already created.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit
import urllib.request
from contextlib import contextmanager
from uuid import UUID, uuid4

from app.ops.host_secret_bootstrap import _resolve_bws_consumer_values
from app.ops.host_secret_contract import load_host_secret_contract
from app.ops.postgres_deploy import DeployPlan, PostgresDeployError

# PROD gets the unit with its first committed deploy from a source that has it.
CHANNELS = frozenset({'dev', 'test', 'prod'})
REQUIRED_SERVICES = ('db', 'api', 'worker', 'watcher')
# Started when the committed deployment created them; never required.
OPTIONAL_SERVICES = ('heimdal-capture-watch', 'companion-ui', 'ollama')
# These do not run the application image, so they carry no revision to match.
_FOREIGN_IMAGE_SERVICES = frozenset({'db', 'ollama'})
_RETRY_SECONDS = 30.0
_ATTEMPT_DEADLINE_SECONDS = 900.0
_HEALTH_SECONDS = 300.0
_POLL_SECONDS = 2.0
_JOIN_SECONDS = 25.0
_CLIENT_DEADLINE_SECONDS = 1500.0
# The launcher retries every other failure; this one was answered and alerted.
REFUSED_EXIT_CODE = 77
_UNIT_DIRECTORY = Path('/etc/systemd/system')
# A failed deployment leaves the previous one startable only when it provably
# ended before it could change durable state. `source_projection` is absent: the
# deploy wrapper uses that name both before and after the migration.
_STAGES_BEFORE_MIGRATION = frozenset({
    'preflight', 'runtime_identity', 'model_access', 'migration_inventory', 'migration_ack',
    'runtime_prepare', 'pin_write', 'image_pull', 'scalar_retirement',
})
# `instance_prepare` ends with authority cutovers, so only its earlier steps count.
_INSTANCE_STEPS_BEFORE_CUTOVER = frozenset({
    'configuration', 'owner_inventory', 'instance_state_init', 'controller_identity',
    'deployment_begin', 'fence_config', 'fence_plan', 'writer_stop', 'db_session_fence',
    'writer_inventory', 'quiescence_delivery', 'deployment_prove', 'owner_inventory_recheck',
    'remote_mcp_retire_failed',
})
_STAGES_FROM_MIGRATION = frozenset({
    'migration_apply', 'service_recreate', 'scalar_runtime', 'embedding_configuration', 'health',
    'version', 'fleet_fitness', 'ui_smoke', 'capture_watch', 'remote_mcp_restore', 'receipt',
})
_INSPECT_FORMAT = (
    '{"id":{{json .Id}},"image":{{json .Config.Image}},'
    '"service":{{json (index .Config.Labels "com.docker.compose.service")}},'
    '"oneoff":{{json (index .Config.Labels "com.docker.compose.oneoff")}},'
    '"state":{{json .State.Status}},'
    '"health":{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}}}'
)


class ChannelBootRefused(PostgresDeployError):
    """A fixed, value-free reason why this channel must not be started."""

    def __init__(self, reason: str) -> None:
        super().__init__()
        self.reason = reason


class ChannelBootUnavailable(PostgresDeployError):
    """A fixed, value-free reason that may clear without an operator."""

    def __init__(self, reason: str) -> None:
        super().__init__()
        self.reason = reason


@contextmanager
def _phase(name: str) -> Iterator[None]:
    """Give an unexpected error the fixed name of the phase it ended."""
    try:
        yield
    except (ChannelBootRefused, ChannelBootUnavailable):
        raise
    except Exception:
        raise ChannelBootUnavailable(name + '_failed') from None


def _require_ended_before_migration(failure: tuple[str, str] | None) -> None:
    stage, step = failure if failure is not None else ('unknown', 'unknown')
    if stage in _STAGES_BEFORE_MIGRATION or (
            stage == 'instance_prepare' and step in _INSTANCE_STEPS_BEFORE_CUTOVER):
        return
    if stage in _STAGES_FROM_MIGRATION:
        raise ChannelBootRefused('failed_deployment_reached_migration')
    raise ChannelBootRefused('failed_deployment_stage_unproven')


def _last_committed(journal: Any) -> list[str]:
    """Return the last committed deployment if every later failure was harmless.

    A later failure also counts when it is not the newest attempt: an earlier one
    may have migrated the database that these containers would use.
    """
    attempts = []
    for path in journal.directory.glob('*.receipt.json'):
        operation_id = path.name.removesuffix('.receipt.json')
        try:
            if str(UUID(operation_id)) != operation_id:
                continue
        except ValueError:
            continue
        retained = journal.operation_receipt(operation_id)
        request = journal.operation_request(operation_id)
        if retained is not None and request is not None and isinstance(request[1], DeployPlan):
            attempts.append((path.stat().st_mtime_ns, operation_id, retained.terminal_result))
    committed = max((item for item in attempts if item[2] == 'committed'), default=None)
    if committed is None:
        raise ChannelBootRefused('deployment_not_committed')
    for finished, operation_id, result in attempts:
        if result == 'failed' and finished >= committed[0]:
            _require_ended_before_migration(journal.deploy_failure(operation_id))
    # An attempt fenced as unknown has a tombstone and no receipt. Where it ended
    # is not known, so only a later commit makes it harmless.
    if any(path.stat().st_mtime_ns >= committed[0] for path in journal.directory.glob('*.unknown.json')):
        raise ChannelBootRefused('failed_deployment_stage_unproven')
    return [committed[1]]


def committed_plans(journal: Any) -> list[DeployPlan]:
    """Return the deployment whose containers may be started.

    An aborted attempt ended before its effects. A failed one may have migrated
    the database, so it must be proven to have ended before that.
    """
    receipt = journal.read(historical=True)
    if receipt is None:
        raise ChannelBootRefused('no_deployment')
    if receipt.terminal_result is None:
        raise ChannelBootRefused('deployment_pending')
    if receipt.terminal_result == 'committed':
        operation_ids = [receipt.operation_id]
    elif receipt.terminal_result in {'aborted', 'failed'}:
        if receipt.terminal_result == 'failed':
            _require_ended_before_migration(journal.deploy_failure(receipt.operation_id))
        operation_ids = _last_committed(journal)
    else:
        raise ChannelBootRefused('deployment_not_committed')
    plans = []
    for operation_id in operation_ids:
        request = journal.operation_request(operation_id)
        if request is not None and isinstance(request[1], DeployPlan):
            plans.append(request[1])
    if not plans:
        raise ChannelBootRefused('deployment_not_committed')
    return plans


def _runs_plan(image: object, plan: DeployPlan) -> bool:
    return (type(image) is str and plan.activation_scope == 'full'
            and re.fullmatch(r'\S+/pkm-app:' + re.escape(plan.revision)
                             + r'(?:@' + re.escape(plan.image_digest or 'sha256:absent') + r')?',
                             image) is not None)


class ChannelBootEffects:
    """The only effects a boot start has on one channel."""

    def __init__(self, config: Any, source: Any, command: Callable[..., str],
                 diagnostic: Callable[[bytes], None]) -> None:
        self.config, self.source = config, source
        self.command, self.diagnostic = command, diagnostic

    def journal(self) -> Any:
        return self.config.journal

    def lock_present(self) -> bool:
        path = self.config.root / 'config/deploy' / (self.config.channel + '.env.lock')
        return bool(os.path.lexists(path))

    def containers(self) -> list[dict[str, Any]]:
        listed = self.command([
            'docker', 'ps', '--all', '--no-trunc', '--filter',
            'label=com.docker.compose.project=pkm-' + self.config.channel, '--format', '{{.ID}}',
        ], timeout=30).split()
        if any(re.fullmatch(r'[0-9a-f]{64}', value) is None for value in listed):
            raise ChannelBootUnavailable('container_census')
        if not listed:
            return []
        rows = self.command(['docker', 'inspect', '--type', 'container', '--format',
                             _INSPECT_FORMAT, *listed], timeout=30)
        return [row for row in map(json.loads, rows.splitlines()) if row['oneoff'] != 'True']

    def read_password(self) -> str:
        return _resolve_bws_consumer_values(
            self.config.channel, 'postgres-db', load_host_secret_contract(), self.config.reader(),
        )['postgres.password']

    def write_password(self, password: str) -> None:
        self.source.materialize(password)

    def start(self, container_id: str) -> None:
        self.command(['docker', 'start', container_id], timeout=120)

    def alert(self, reason: str) -> None:
        """Record locally, then push through the channel's existing alert grant."""
        channel = self.config.channel
        self.diagnostic((
            'PRIORITY=1\nSYSLOG_IDENTIFIER=yggdrasil-channel-boot\n'
            f'MESSAGE=channel {channel} was not started after boot: reason={reason}\n'
        ).encode('ascii'))
        try:
            webhook = _resolve_bws_consumer_values(
                channel, 'heimdal-external-alerts', load_host_secret_contract(), self.config.reader(),
            )['discord.webhook']
            parsed = urlsplit(webhook)
            if (parsed.scheme != 'https' or parsed.hostname not in {'discord.com', 'discordapp.com'}
                    or parsed.username is not None or parsed.query or parsed.fragment
                    or re.fullmatch(r'/api/webhooks/[0-9]+/[A-Za-z0-9._-]+', parsed.path) is None):
                raise ValueError('malformed alert binding')
            request = urllib.request.Request(
                webhook, method='POST',
                data=json.dumps({
                    'content': f'**Yggdrasil {channel.upper()} boot start failed**\n'
                               f'Reason: {reason}. Runbook: docs/runbooks/RUNBOOK_TARS_PLATFORM.md',
                }).encode(),
                headers={'Content-Type': 'application/json', 'User-Agent': 'yggdrasil-channel-boot/1.0'},
            )
            with urllib.request.urlopen(request, timeout=10):
                pass
        except Exception:
            # Never expose the binding or provider response, and never let a
            # failed push hide the refusal itself.
            self.diagnostic((
                'PRIORITY=3\nSYSLOG_IDENTIFIER=yggdrasil-channel-boot\n'
                f'MESSAGE=channel {channel} boot alert push failed\n'
            ).encode('ascii'))


def _select(rows: list[dict[str, Any]], plans: list[DeployPlan]) -> dict[str, dict[str, Any]]:
    """Bind every started container to one committed deployment, or refuse."""
    by_service: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row['service'] not in (*REQUIRED_SERVICES, *OPTIONAL_SERVICES):
            continue
        if row['service'] in by_service:
            raise ChannelBootRefused('container_census_ambiguous')
        by_service[row['service']] = row
    if any(service not in by_service for service in REQUIRED_SERVICES):
        raise ChannelBootRefused('container_missing')
    required_app = [by_service[name] for name in REQUIRED_SERVICES if name not in _FOREIGN_IMAGE_SERVICES]
    plan = next((plan for plan in plans
                 if all(_runs_plan(row['image'], plan) for row in required_app)), None)
    if plan is None:
        raise ChannelBootRefused('container_image_not_committed')
    return {
        name: by_service[name] for name in (*REQUIRED_SERVICES, *OPTIONAL_SERVICES)
        # A leftover optional container of another revision is left alone.
        if name in by_service and (name in _FOREIGN_IMAGE_SERVICES or _runs_plan(by_service[name]['image'], plan))
    }


def _await_healthy(effects: Any, ids: set[str], monotonic: Callable[[], float],
                   sleep: Callable[[float], None]) -> None:
    deadline = monotonic() + _HEALTH_SECONDS
    while True:
        rows = {row['id']: row for row in effects.containers() if row['id'] in ids}
        if set(rows) == ids and all(
                row['state'] == 'running' and row['health'] in {None, 'healthy'} for row in rows.values()):
            return
        if set(rows) != ids or monotonic() >= deadline:
            raise ChannelBootUnavailable('not_healthy')
        sleep(_POLL_SECONDS)


def start_committed(effects: Any, *, monotonic: Callable[[], float] = time.monotonic,
                    sleep: Callable[[float], None] = time.sleep) -> None:
    """One idempotent attempt to bring the committed deployment back."""
    if effects.lock_present():
        raise ChannelBootUnavailable('channel_lock_held')
    with _phase('journal'):
        plans = committed_plans(effects.journal())
    with _phase('census'):
        selected = _select(effects.containers(), plans)
    with _phase('secret_read'):
        password = effects.read_password()
    with _phase('password_write'):
        effects.write_password(password)
    del password
    for group in (('db',), tuple(name for name in selected if name != 'db')):
        for name in group:
            if selected[name]['state'] != 'running':
                with _phase('container_start'):
                    effects.start(selected[name]['id'])
        with _phase('health'):
            _await_healthy(effects, {selected[name]['id'] for name in group if name in REQUIRED_SERVICES},
                           monotonic, sleep)


class ChannelBoot:
    """One supervised boot start. RPC disconnects neither cancel nor repeat it."""

    def __init__(self, effects: Any, operation_id: str, reservation: Callable[[], Any], *,
                 monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.effects, self.operation_id, self.reservation = effects, operation_id, reservation
        self._monotonic, self._sleep = monotonic, sleep
        self.finished = threading.Event()
        self.reason: str | None = None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def _attempt(self) -> None:
        """Run one attempt without letting the reservation rename its outcome.

        The admission context replaces every exception that crosses it with its
        own value-free refusal. The outcome is therefore carried out by hand.
        """
        outcome: Exception | None = None
        with _phase('reservation'):
            with self.reservation():
                try:
                    start_committed(self.effects, monotonic=self._monotonic, sleep=self._sleep)
                except Exception as exc:
                    outcome = exc
        if outcome is not None:
            raise outcome

    def run(self) -> None:
        try:
            deadline = self._monotonic() + _ATTEMPT_DEADLINE_SECONDS
            while True:
                try:
                    self._attempt()
                    self.reason = None
                    return
                except ChannelBootRefused as exc:
                    self.reason = exc.reason
                    break
                except ChannelBootUnavailable as exc:
                    self.reason = exc.reason
                except Exception:
                    self.reason = 'start_failed'
                if self._monotonic() >= deadline:
                    break
                self._sleep(_RETRY_SECONDS)
            self.effects.alert(self.reason)
        except Exception:
            self.reason = self.reason or 'start_failed'
        finally:
            self.finished.set()

    def result(self) -> dict[str, Any]:
        self.finished.wait(_JOIN_SECONDS)
        if not self.finished.is_set():
            return {'channel_boot': {'status': 'pending'}}
        if self.reason is not None:
            return {'channel_boot': {'status': 'refused', 'reason': self.reason}}
        return {'channel_boot': {'status': 'started'}}


def unit_text(channel: str) -> str:
    supervisor = f'yggdrasil-bws-deploy@{channel}.service'
    # The unit holds no reader token; the root-only supervisor socket does.
    return (f'[Unit]\nDescription=Start the committed Yggdrasil deployment after boot ({channel})\n'
            f'Requires=docker.service {supervisor}\nAfter=docker.service {supervisor}\n'
            f'Before=yggdrasil-karakeep-{channel}.service\nPartOf=docker.service\n'
            '[Service]\nType=oneshot\nRemainAfterExit=yes\nTimeoutStartSec=1800\n'
            f'ExecStart=/usr/local/libexec/yggdrasil-bws-deploy channel-boot {channel}\n'
            'StandardOutput=null\nStandardError=null\n'
            '[Install]\nWantedBy=multi-user.target docker.service\n')


def install_boot_unit(channel: str, command: Callable[..., str],
                      directory: Path = _UNIT_DIRECTORY) -> None:
    """Install or refresh the fixed unit. Enabling it starts nothing now."""
    if channel not in CHANNELS:
        raise PostgresDeployError()
    path = directory / f'yggdrasil-channel-boot-{channel}.service'
    text = unit_text(channel)
    if path.is_symlink():
        raise PostgresDeployError()
    if not path.exists() or path.read_text() != text:
        descriptor, temporary = tempfile.mkstemp(dir=directory, prefix='.' + path.name)
        try:
            with os.fdopen(descriptor, 'w') as target:
                os.fchmod(target.fileno(), 0o644)
                target.write(text)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        command(['systemctl', 'daemon-reload'])
    command(['systemctl', 'enable', path.name])


def install_boot_unit_after_commit(receipt: Any, channel: str, command: Callable[..., str],
                                   diagnostic: Callable[[bytes], None]) -> None:
    """Best effort: a missing boot unit must not change a committed deployment."""
    if (receipt is None or receipt.terminal_result != 'committed' or channel not in CHANNELS
            or sys.platform != 'linux' or os.geteuid() != 0):
        return
    try:
        install_boot_unit(channel, command)
    except Exception:
        diagnostic((
            'PRIORITY=3\nSYSLOG_IDENTIFIER=yggdrasil-channel-boot\n'
            f'MESSAGE=channel {channel} boot unit could not be installed\n'
        ).encode('ascii'))


def boot(channel: str, rpc: Callable[[str, dict[str, Any]], dict[str, Any]], *,
         monotonic: Callable[[], float] = time.monotonic,
         sleep: Callable[[float], None] = time.sleep) -> None:
    """Ask the supervisor for one boot start and follow it to its end."""
    if channel not in CHANNELS:
        raise PostgresDeployError()
    request = {'action': 'channel-boot', 'operation_id': str(uuid4())}
    deadline = monotonic() + _CLIENT_DEADLINE_SECONDS
    while True:
        try:
            result = rpc(channel, request)['channel_boot']
        except (OSError, PostgresDeployError):
            # The supervisor may not serve yet, or another operation is active.
            result = {'status': 'pending'}
        if result == {'status': 'started'}:
            return
        if result.get('status') == 'refused':
            raise ChannelBootRefused(str(result.get('reason')))
        if result.get('status') != 'pending' or monotonic() >= deadline:
            raise PostgresDeployError()
        sleep(_POLL_SECONDS)
