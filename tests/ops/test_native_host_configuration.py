"""Native host admission uses synthetic files only and never contacts a host."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.ops import native_host_configuration as native
from app.ops.postgres_deploy_linux import LinuxConfig, LinuxEffects, SupervisedOperation


@pytest.fixture
def host(tmp_path, monkeypatch):
    root = tmp_path.resolve() / 'checkout'
    pin = root / 'config/deploy/prod.env'
    pin.parent.mkdir(parents=True)
    sha, digest = 'a' * 40, 'sha256:' + 'b' * 64
    pin.write_text(f'APP_IMAGE_TAG={sha}\nAPP_IMAGE_DIGEST_SUFFIX=@{digest}\n')
    receipt = root / 'ops/deployments/prod-latest.json'
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({
        'channel': 'prod', 'sha': sha, 'image_digest': digest,
        'fleet_model_fitness': {
            'guard': 'fleet_model_fitness.v1', 'channel': 'prod', 'model': 'pinned-image', 'ok': True,
        },
    }))
    runtime = tmp_path.resolve() / 'runtime.env'
    runtime.write_text('')
    ledger = tmp_path.resolve() / 'ownership'
    ledger.mkdir(mode=0o700)
    for name in ('ownership-ledger.json', 'ownership-key.json'):
        file = ledger / name
        file.write_text('synthetic fixture')
        file.chmod(0o600)
    monkeypatch.setenv('INSTANCE_OWNERSHIP_HOST_STATE_DIR', str(ledger))
    for key in ('WATCHER_RUNTIME_ENV_FILE', 'DATABASE_URL', 'DB_DSN', 'POSTGRES_PASSWORD',
                'PGPASSWORD', 'PGPASSFILE', 'PGSERVICE', 'PGSERVICEFILE', 'BWS_ACCESS_TOKEN',
                'XDG_STATE_HOME', 'BWS_DEPLOY_RUNTIME_ENV_FILE'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(native, 'require_deploy_runtime_dependencies', lambda: None)
    cfg = LinuxConfig('prod', root, tmp_path.resolve(), os.getuid(), os.getgid(),
                      '00000000-0000-0000-0000-000000000001',
                      '00000000-0000-0000-0000-000000000002', runtime)
    return SimpleNamespace(cfg=cfg, effects=LinuxEffects(cfg), ledger=ledger, runtime=runtime,
                           pin=pin, receipt=receipt, sha=sha, digest=digest)


def assert_refused_before_journal(host, reason):
    journal = Mock()
    journal.read.return_value = None
    # Exercise the actual supervised entrypoint with only the journal substituted.
    host.effects.config = SimpleNamespace(**vars(host.cfg), journal=journal)
    operation = SimpleNamespace(effects=host.effects, operation_id='fixture-operation',
                                plan=SimpleNamespace(channel='prod', revision=host.sha, image_digest=host.digest, activation_scope='full'), bootstrap=False)
    with pytest.raises(native.NativeHostConfigurationError) as error:
        SupervisedOperation._run_locked(operation)
    assert error.value.reason == reason
    journal.bind_request.assert_not_called()
    journal.write.assert_not_called()


def test_missing_ownership_ledger_path_refused_before_mutation(host, monkeypatch):
    rendered = host.effects.environment()
    assert rendered['INSTANCE_OWNERSHIP_HOST_STATE_DIR'] == str(host.ledger)
    assert rendered['WATCHER_RUNTIME_ENV_FILE'] == str(host.runtime)
    assert rendered['BWS_DEPLOY_RUNTIME_ENV_FILE'] == str(host.runtime)
    assert native is not None
    (host.ledger / 'ownership-ledger.json').unlink()
    assert_refused_before_journal(host, 'ownership_ledger_missing')
    assert not (host.ledger / 'ownership-ledger.json').exists()
    monkeypatch.setenv('INSTANCE_OWNERSHIP_HOST_STATE_DIR', str(host.ledger / 'absent'))
    assert_refused_before_journal(host, 'ownership_ledger_missing')


@pytest.mark.parametrize('invalid,reason', [
    ('relative_watcher', 'watcher_runtime_env_invalid'),
    ('credential_dsn', 'database_credentials_refused'),
    ('missing_package', 'runtime_dependency_missing'),
    ('wrong_version', 'runtime_dependency_version_refused'),
])
def test_invalid_host_configuration_refused_with_reason(host, monkeypatch, invalid, reason):
    if invalid == 'relative_watcher':
        monkeypatch.setenv('WATCHER_RUNTIME_ENV_FILE', './runtime.env')
    elif invalid == 'credential_dsn':
        host.runtime.write_text('DB_DSN=postgresql://app:synthetic@db/app\n')
    else:
        monkeypatch.undo()
        # Restore the fixture's selections after removing the dependency stub.
        monkeypatch.setenv('INSTANCE_OWNERSHIP_HOST_STATE_DIR', str(host.ledger))
        for key in ('WATCHER_RUNTIME_ENV_FILE', 'DATABASE_URL', 'DB_DSN', 'POSTGRES_PASSWORD',
                    'PGPASSWORD', 'PGPASSFILE', 'PGSERVICE', 'PGSERVICEFILE'):
            monkeypatch.delenv(key, raising=False)
        def version(name):
            if name == 'httpx':
                if invalid == 'missing_package':
                    raise native.metadata.PackageNotFoundError(name)
                return '0.0.0'
            return native._RUNTIME_PACKAGES[name]
        monkeypatch.setattr(native.metadata, 'version', version)
        monkeypatch.setattr(native, 'importlib', SimpleNamespace(import_module=lambda _: None))
    assert_refused_before_journal(host, reason)


def test_native_host_configuration_preserves_current_pin_and_receipt(host):
    before = host.pin.read_bytes(), host.receipt.read_bytes()
    host.effects.require_native_host_configuration(host.sha, host.digest, 'full')
    assert (host.pin.read_bytes(), host.receipt.read_bytes()) == before
    host.receipt.unlink()
    assert_refused_before_journal(host, 'channel_pin_receipt_refused')


def test_mismatched_pin_and_receipt_refused(host):
    value = json.loads(host.receipt.read_text())
    value['sha'] = 'c' * 40
    host.receipt.write_text(json.dumps(value))
    assert_refused_before_journal(host, 'channel_pin_receipt_refused')


def test_ledger_symlink_and_insecure_mode_refused(host):
    key = host.ledger / 'ownership-key.json'
    key.chmod(0o644)
    assert_refused_before_journal(host, 'ownership_ledger_invalid')
    key.unlink()
    key.symlink_to(host.runtime)
    assert_refused_before_journal(host, 'ownership_ledger_invalid')


def test_deploy_runtime_pins_match_admission_contract():
    requirements = Path(__file__).resolve().parents[2] / 'requirements-bws-deploy.txt'
    pins = dict(line.split('==', 1) for line in requirements.read_text().splitlines()
                if '==' in line and not line.startswith('#'))
    assert {name: pins[name] for name in native._RUNTIME_PACKAGES} == native._RUNTIME_PACKAGES


def test_interrupted_deploy_retains_last_good_pin_and_receipt(host):
    target = 'c' * 40
    previous = host.pin.with_name('prod.previous.env')
    previous.write_bytes(host.pin.read_bytes())
    host.pin.write_text(f'APP_IMAGE_TAG={target}\nAPP_IMAGE_DIGEST_SUFFIX=@sha256:{"d" * 64}\n')
    pending = host.pin.with_name('prod.migration-pending.env')
    pending.write_text(f'FROM_SHA={host.sha}\nTARGET_SHA={target}\nACK_FORWARD_ONLY=0\n')
    host.effects.require_native_host_configuration(target, 'sha256:' + 'd' * 64, 'full')
    with pytest.raises(native.NativeHostConfigurationError):
        host.effects.require_native_host_configuration('e' * 40, 'sha256:' + 'd' * 64, 'full')
    with pytest.raises(native.NativeHostConfigurationError):
        host.effects.require_native_host_configuration(target, 'sha256:' + 'e' * 64, 'full')
    with pytest.raises(native.NativeHostConfigurationError):
        host.effects.require_native_host_configuration(target, 'sha256:' + 'd' * 64, 'text-capture')
    pending.write_text(f'FROM_SHA={"e" * 40}\nTARGET_SHA={target}\nACK_FORWARD_ONLY=0\n')
    with pytest.raises(native.NativeHostConfigurationError):
        host.effects.require_native_host_configuration(target, 'sha256:' + 'd' * 64, 'full')
    pending.unlink()
    host.effects.require_native_host_configuration(target, 'sha256:' + 'd' * 64, 'full')
    previous.unlink()
    with pytest.raises(native.NativeHostConfigurationError):
        host.effects.require_native_host_configuration(target, 'sha256:' + 'd' * 64, 'full')
