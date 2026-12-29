"""Read-only admission of the host state used by the native deploy worker."""
from __future__ import annotations

import importlib
from importlib import metadata
import json
import os
from pathlib import Path
import re
import stat
from typing import Mapping

from app.ops.postgres_deploy import PostgresDeployError


# Keep the worker's runtime contract aligned with requirements-bws-deploy.txt.
_RUNTIME_PACKAGES = {
    'jsonschema': '4.23.0',
    'referencing': '0.37.0',
    'httpx': '0.27.2',
    'requests': '2.33.0',
}
_REASONS = frozenset({
    'ownership_ledger_missing', 'ownership_ledger_invalid', 'watcher_runtime_env_invalid',
    'database_credentials_refused', 'runtime_dependency_missing', 'runtime_dependency_version_refused',
    'channel_pin_receipt_refused',
})


class NativeHostConfigurationError(PostgresDeployError):
    """A bounded reason safe for the native journal. Never includes host values."""

    def __init__(self, reason: str) -> None:
        super().__init__()
        self.reason = reason if reason in _REASONS else 'channel_pin_receipt_refused'


def require_deploy_runtime_dependencies() -> None:
    for name, expected in _RUNTIME_PACKAGES.items():
        try:
            actual = metadata.version(name)
            importlib.import_module(name)
        except (ImportError, metadata.PackageNotFoundError):
            raise NativeHostConfigurationError('runtime_dependency_missing') from None
        if actual != expected:
            raise NativeHostConfigurationError('runtime_dependency_version_refused')


def require_ownership_ledger(root: Path, uid: int, gid: int) -> None:
    """Check the existing authority without opening its key or creating a ledger."""
    try:
        if not root.is_absolute() or root.resolve(strict=True) != root:
            raise NativeHostConfigurationError('ownership_ledger_invalid')
        directory = root.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != uid
                or directory.st_gid != gid or stat.S_IMODE(directory.st_mode) != 0o700):
            raise NativeHostConfigurationError('ownership_ledger_invalid')
        for name in ('ownership-ledger.json', 'ownership-key.json'):
            info = (root / name).lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_gid != gid
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise NativeHostConfigurationError('ownership_ledger_invalid')
    except FileNotFoundError:
        raise NativeHostConfigurationError('ownership_ledger_missing') from None
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, NativeHostConfigurationError):
            raise
        raise NativeHostConfigurationError('ownership_ledger_invalid') from None


def require_retained_channel_state(
    root: Path, channel: str, target_revision: str, target_digest: str | None, target_scope: str,
    *, source_installation: bool = False,
) -> None:
    """Require the last good receipt and its pin, including a governed interrupted deploy."""
    from scripts.compose_env import channel_records, channel_value

    def read_pin(path: Path) -> tuple[str | None, str | None]:
        if path.is_symlink() or not path.is_file():
            raise ValueError
        records = channel_records(path.read_bytes().decode('utf-8'))
        return (channel_value(records, 'APP_IMAGE_TAG', syntax='image-tag'),
                channel_value(records, 'APP_IMAGE_DIGEST_SUFFIX', syntax='image-digest'))

    try:
        pins = root / 'config/deploy'
        sha, digest = read_pin(pins / (channel + '.env'))
        receipt_path = root / 'ops/deployments' / (channel + '-latest.json')
        if receipt_path.is_symlink() or not receipt_path.is_file():
            raise ValueError
        receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
        fitness = receipt.get('fleet_model_fitness')
        if (not isinstance(sha, str) or re.fullmatch(r'[0-9a-f]{40}', sha) is None
                or not isinstance(digest, str) or re.fullmatch(r'@sha256:[0-9a-f]{64}', digest) is None
                or receipt.get('channel') != channel
                or not isinstance(fitness, dict) or fitness.get('guard') != 'fleet_model_fitness.v1'
                or fitness.get('channel') != channel or fitness.get('model') != 'pinned-image'
                or fitness.get('ok') is not True):
            raise ValueError
        retained = (receipt.get('sha'), '@' + str(receipt.get('image_digest')))
        if source_installation:
            # Even a failed deployment needs the last good pin restored before
            # source maintenance. A committed journal also binds that exact pair.
            if (sha, digest) != retained or (
                target_digest is not None and (sha, digest) != (target_revision, '@' + target_digest)
            ):
                raise ValueError
        elif (sha, digest) != retained:
            # The shell advances the current pin before migrations and the receipt.
            # Only the exact failed target may resume against its last-good pin.
            if (sha != target_revision or not target_digest or digest != '@' + target_digest
                    or read_pin(pins / (channel + '.previous.env')) != retained):
                raise ValueError
            current_records = channel_records((pins / (channel + '.env')).read_bytes().decode('utf-8'))
            current_scope = channel_value(current_records, 'DEPLOY_ACTIVATION_SCOPE', syntax='plain-line') or 'full'
            if current_scope != target_scope:
                raise ValueError
            pending = pins / (channel + '.migration-pending.env')
            if pending.is_symlink():
                raise ValueError
            if pending.exists():
                if not pending.is_file():
                    raise ValueError
                fields: dict[str, str] = {}
                for line in pending.read_text(encoding='utf-8').splitlines():
                    key, sep, value = line.partition('=')
                    if not sep or key not in {'FROM_SHA', 'TARGET_SHA', 'ACK_FORWARD_ONLY'} or key in fields:
                        raise ValueError
                    fields[key] = value
                if (set(fields) != {'FROM_SHA', 'TARGET_SHA', 'ACK_FORWARD_ONLY'}
                        or fields['FROM_SHA'] != retained[0] or fields['TARGET_SHA'] != sha
                        or fields['ACK_FORWARD_ONLY'] not in {'0', '1'}):
                    raise ValueError
    except (OSError, UnicodeError, ValueError, LookupError, TypeError, AttributeError):
        raise NativeHostConfigurationError('channel_pin_receipt_refused') from None


def configured_watcher_path(value: object, environment: Mapping[str, str]) -> Path:
    """Bind the worker and any explicit watcher selector to the same absolute file."""
    try:
        if not isinstance(value, (str, os.PathLike)):
            raise ValueError
        raw = os.fspath(value)
        if not isinstance(raw, str):
            raise ValueError
        path = Path(raw)
        explicit = environment.get('WATCHER_RUNTIME_ENV_FILE')
        if (not path.is_absolute() or path.is_symlink() or not path.is_file()
                or (explicit is not None and (not explicit or Path(explicit) != path))):
            raise ValueError
        # The owner inventory follows the file's own selector and would resolve a
        # relative value against the tooling root, which is not the root it was
        # written for. Refuse it here instead of guessing that root.
        from app.ops.postgres_deploy_linux import _runtime_values

        # The inventory also requires each named file and follows its selector in
        # turn, so check the same bounded chain here.
        current, seen = path, {path.resolve()}
        for _ in range(8):
            nested = _runtime_values(current, {'WATCHER_RUNTIME_ENV_FILE'}).get('WATCHER_RUNTIME_ENV_FILE')
            value = (nested or '').strip()
            if not value:
                return path
            following = Path(value)
            if '$' in value or not following.is_absolute() or not following.is_file():
                raise ValueError
            resolved = following.resolve()
            if resolved in seen:
                return path
            seen.add(resolved)
            current = following
        raise ValueError
    except (OSError, TypeError, ValueError, PostgresDeployError):
        raise NativeHostConfigurationError('watcher_runtime_env_invalid') from None
