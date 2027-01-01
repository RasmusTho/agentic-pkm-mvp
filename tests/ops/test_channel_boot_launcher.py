"""The fixed launcher must not give up a boot start silently (#7141)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

pytestmark = pytest.mark.not_pg
ROOT = Path(__file__).resolve().parents[2]

# The whole installed invocation runs: `run`, the retry, the pre-import
# reservation with real file locks and the source loader. Only root-owned file
# metadata, the clock and the replaceable application are synthetic.
_HARNESS = r'''
import fcntl, json, os, sys
from pathlib import Path
from types import SimpleNamespace
repository, work, exit_codes, release_after = sys.argv[1], Path(sys.argv[2]), sys.argv[3], int(sys.argv[4])
sys.path.insert(0, repository)
from scripts import postgres_deploy_service as service
import time

service._RESERVATION_DIRECTORY = work / 'state' / 'convergence'
service._RESERVATION_DIRECTORY.mkdir(mode=0o700, parents=True)
service._OWNER_UID, service._OWNER_GID = os.getuid(), service._RESERVATION_DIRECTORY.stat().st_gid
service._open_owned_directory = lambda path: os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
root, config = work / 'checkout', work / 'dev.json'
config.write_text(json.dumps({'root': str(root)}))
config.chmod(0o600)
real_open, real_fstat, real_stat = os.open, os.fstat, Path.stat
config_inode = config.stat().st_ino

def open_config(path, *args, **kwargs):
    return real_open(config if path == Path('/etc/yggdrasil/bws-deploy/dev.json') else path, *args, **kwargs)

def root_owned(info):
    return SimpleNamespace(st_uid=0, st_mode=info.st_mode & ~0o022)

service.os = SimpleNamespace(**{**vars(os), 'open': open_config, 'fstat': lambda fd: (
    root_owned(real_fstat(fd)) if real_fstat(fd).st_ino == config_inode else real_fstat(fd))})
Path.stat = lambda path, **kwargs: (
    root_owned(real_stat(path, **kwargs)) if path == root else real_stat(path, **kwargs))

holder = os.open(service._RESERVATION_DIRECTORY / service._GLOBAL_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
if release_after:
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
clock, sleeps = [0.0], []

def sleep(seconds):
    clock[0] += seconds
    sleeps.append(seconds)
    if len(sleeps) == release_after:
        fcntl.flock(holder, fcntl.LOCK_UN)

time.monotonic, time.sleep = (lambda: clock[0]), sleep
reports = []
service._report_unanswered_boot = reports.append
os.environ['BOOT_EXIT_CODES'], os.environ['BOOT_LOG'] = exit_codes, str(work / 'attempts')
sys.argv = ['yggdrasil-bws-deploy', 'channel-boot', 'dev']
parent = os.getpid()
code = service.run()
if os.getpid() != parent:
    os._exit(code)  # One attempt ends here, as in `raise SystemExit(run())`.
imported = 'app.ops.postgres_deploy_linux' in sys.modules
print(json.dumps({'code': code, 'sleeps': sleeps, 'reports': reports, 'imported': imported}))
'''
_APP = '''
import os
def main(arguments):
    assert arguments == ['channel-boot', 'dev']
    log = os.environ['BOOT_LOG']
    with open(log, 'a') as target:
        target.write(f'{os.getpid()}\\n')
    with open(log) as source:
        attempt = len(source.readlines()) - 1
    codes = os.environ['BOOT_EXIT_CODES'].split(',')
    return int(codes[min(attempt, len(codes) - 1)])
'''


def _launch(tmp_path, exit_codes, *, release_after=0):
    package = tmp_path / 'checkout/app/ops'
    package.mkdir(parents=True)
    (package.parent / '__init__.py').write_text('')
    (package / '__init__.py').write_text('')
    (package / 'postgres_deploy_linux.py').write_text(_APP)
    result = subprocess.run(
        [sys.executable, '-c', _HARNESS, str(ROOT), str(tmp_path), exit_codes, str(release_after)],
        cwd=ROOT, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'},
        capture_output=True, text=True, check=False, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    attempts = tmp_path / 'attempts'
    pids = attempts.read_text().split() if attempts.exists() else []
    return json.loads(result.stdout), pids


def test_refused_attempt_is_retried_in_a_fresh_process(tmp_path):
    # The lock refuses two attempts before import; the third fails after it.
    result, pids = _launch(tmp_path, '78,0', release_after=2)

    assert result == {'code': 0, 'sleeps': [10.0] * 3, 'reports': [], 'imported': False}
    assert len(set(pids)) == 2


def test_lasting_refusal_is_logged_and_alerted_once(tmp_path):
    result, pids = _launch(tmp_path, '0', release_after=10_000)

    assert result['code'] == 78
    assert sum(result['sleeps']) == 180.0
    assert result['reports'] == ['dev']
    assert pids == []


def test_supervisor_refusal_is_final(tmp_path):
    result, pids = _launch(tmp_path, '77')

    assert result == {'code': 78, 'sleeps': [], 'reports': [], 'imported': False}
    assert len(pids) == 1


def test_retry_and_last_attempt_fit_the_unit_timeout():
    from app.ops import channel_boot
    from scripts import postgres_deploy_service as service

    assert service._BOOT_REFUSED == channel_boot.REFUSED_EXIT_CODE
    assert 'TimeoutStartSec=1800\n' in channel_boot.unit_text('dev')
    longest = (service._BOOT_RETRY_WINDOW_SECONDS + service._BOOT_RETRY_SECONDS
               + channel_boot._CLIENT_DEADLINE_SECONDS + channel_boot._POLL_SECONDS + 35 + 35)
    assert longest < 1800


@pytest.mark.parametrize(('answer', 'messages'), [
    (b'{"channel_boot_alert": "requested"}\n', 1), (b'{"refused": true}\n', 2), (None, 2),
])
def test_report_logs_a_fixed_reason_and_a_missing_alert(monkeypatch, answer, messages):
    import io
    import socket

    from scripts import postgres_deploy_service as service

    logged, sent = [], []

    class Transport:
        def __init__(self, _family, _kind):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def setblocking(self, _value):
            pass

        def settimeout(self, _value):
            pass

        def sendto(self, payload, path):
            assert path == '/run/systemd/journal/socket'
            logged.append(payload.decode())

        def connect(self, path):
            assert path == '/run/yggdrasil/bws-deploy/test.sock'
            if answer is None:
                raise ConnectionRefusedError()

        def sendall(self, raw):
            sent.append(json.loads(raw))

        def makefile(self, _mode):
            return io.BytesIO(answer)

    monkeypatch.setattr(socket, 'socket', Transport)
    service._report_unanswered_boot('test')

    assert len(logged) == messages
    assert 'SYSLOG_IDENTIFIER=yggdrasil-channel-boot\n' in logged[0]
    assert 'reason=start_not_admitted\n' in logged[0]
    assert sent == ([] if answer is None else [{'action': 'channel-boot-alert'}])
