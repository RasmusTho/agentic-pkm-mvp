"""Source RPC diagnostics and synthetic launcher admission tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import traceback

import pytest


_RPC_EXCEPTION_CLASSES = frozenset({
    'AssertionError', 'CalledProcessError', 'FileNotFoundError', 'KeyError',
    'OSError', 'PermissionError', 'RuntimeError', 'TimeoutError', 'TimeoutExpired',
    'TypeError', 'UnicodeDecodeError', 'ValueError',
})
_RPC_FUNCTION_ROLES = frozenset({
    '_execute_source_installation', '_git_mode', '_git_source_files', '_refuse',
    '_verify_candidate', '_verify_candidate_checkout', '_verify_candidate_git',
    'run', 'run_source_installation', 'verify_caller_checkout',
})
_RPC_GIT_CATEGORIES = frozenset({'clean', 'head', 'object', 'root', 'tree'})
_RPC_GIT_CHECK_LIMIT = 8


def _source_paths_for_copy(repository: Path) -> tuple[Path, ...]:
    """Copy cached and non-ignored worktree source files only."""
    raw_paths = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "app", "scripts"],
        cwd=repository,
    )
    paths = {path for path in raw_paths.split(b"\0") if path.endswith(b".py")}
    return tuple(repository / os.fsdecode(path) for path in sorted(paths))


def _rpc_exception_class(error: BaseException) -> str:
    name = type(error).__name__
    return name if name in _RPC_EXCEPTION_CLASSES else 'other'


def _rpc_numeric(error: BaseException, attribute: str, upper: int | float) -> int | float | None:
    value = getattr(error, attribute, None)
    if (type(value) in (int, float)
            and 0 <= value <= upper):
        return value
    return None


def _rpc_frames(error: BaseException) -> list[tuple[str, str, int]]:
    frames = []
    for frame, line in traceback.walk_tb(error.__traceback__):
        parts = set(Path(frame.f_code.co_filename).parts)
        if not {'app', 'scripts'} & parts:
            continue
        role = frame.f_code.co_name if frame.f_code.co_name in _RPC_FUNCTION_ROLES else 'other'
        frames.append(('app_source' if 'app' in parts else 'launcher_source', role, line))
    return frames[-6:]


def _rpc_exception_summary(error: BaseException) -> dict[str, object]:
    return {
        'class': _rpc_exception_class(error),
        'errno': _rpc_numeric(error, 'errno', 4096),
        'timeout': _rpc_numeric(error, 'timeout', 600),
        'frames': _rpc_frames(error),
    }


def _rpc_failure_diagnostic(error: BaseException, git_checks: list[dict[str, object]]) -> dict[str, object]:
    context = []
    seen: set[int] = set()
    current = error.__context__
    while current is not None and id(current) not in seen and len(context) < 4:
        seen.add(id(current))
        context.append(_rpc_exception_summary(current))
        current = current.__context__
    outer = _rpc_exception_summary(error)
    outer['context'] = context
    outer['git_checks'] = tuple(git_checks)
    return outer


def _record_rpc_failure(state: dict[str, object], error: BaseException) -> None:
    try:
        diagnostic = _rpc_failure_diagnostic(
            error, state.get('rpc_git_checks', []),
        )
    except Exception:
        # Diagnostics must never replace the original RPC failure.
        state.pop('rpc_failure', None)
        return
    state['rpc_failure'] = diagnostic


def _rpc_failure_assertion_context(state: dict[str, object]) -> dict[str, object]:
    checks = state.get('rpc_git_checks', [])
    if isinstance(checks, list):
        checks = tuple(checks[-_RPC_GIT_CHECK_LIMIT:])
    else:
        checks = ()
    dropped = state.get('rpc_git_checks_dropped')
    return {
        'rpc_failure': state.get('rpc_failure') if isinstance(state.get('rpc_failure'), dict) else None,
        'rpc_git_checks': checks,
        'rpc_git_checks_dropped': dropped if type(dropped) is int and dropped >= 0 else None,
    }


def _emit_rpc_failure_diagnostic(state: dict[str, object], error: BaseException) -> None:
    try:
        _record_rpc_failure(state, error)
        context = _rpc_failure_assertion_context(state)
        if context['rpc_failure'] is None:
            return
        sys.stderr.write(json.dumps({
            'schema': 'rpc-failure-diagnostic.v1',
            **context,
        }, sort_keys=True) + '\n')
    except Exception:
        # Diagnostic construction and emission must never replace the original RPC failure.
        pass


def _rpc_git_category(argv: object) -> str | None:
    try:
        words = tuple(str(part) for part in argv)  # noqa: C401 - values are never recorded
    except Exception:
        return None
    if 'git' not in words:
        return None
    if '--show-toplevel' in words:
        return 'root'
    if 'status' in words and '--porcelain=v1' in words:
        return 'clean'
    if 'rev-parse' in words and 'HEAD' in words:
        return 'head'
    if 'ls-tree' in words:
        return 'tree'
    if 'cat-file' in words:
        return 'object'
    return None


def _rpc_git_record(category: str, result: object = None, error: BaseException | None = None,
                    *, expected_root: Path | None = None, expected_revision: str | None = None) -> dict[str, object]:
    if category not in _RPC_GIT_CATEGORIES:
        return {'category': 'other'}
    record: dict[str, object] = {'category': category}
    if error is not None:
        record.update({
            'class': _rpc_exception_class(error),
            'errno': _rpc_numeric(error, 'errno', 4096),
            'timeout': _rpc_numeric(error, 'timeout', 600),
        })
        return record
    return_code = getattr(result, 'returncode', None)
    record['return_code'] = (return_code if type(return_code) is int
                             and -255 <= return_code <= 255 else None)
    stderr = getattr(result, 'stderr', None)
    stdout = getattr(result, 'stdout', None)
    record['stderr_present'] = bool(stderr)
    if category == 'root':
        try:
            record['root'] = (record['return_code'] == 0 and not stderr
                              and Path(os.fsdecode(stdout.rstrip(b'\n'))) == expected_root)
        except Exception:
            record['root'] = False
    elif category == 'head':
        try:
            record['head'] = (record['return_code'] == 0 and not stderr
                              and stdout.rstrip(b'\n').decode('ascii') == expected_revision)
        except Exception:
            record['head'] = False
    elif category == 'clean':
        record['clean'] = record['return_code'] == 0 and not stderr and not stdout
    return record


def _record_rpc_git_check(state: dict[str, object], category: str | None, result: object = None,
                          error: BaseException | None = None, *, expected_root: Path | None = None,
                          expected_revision: str | None = None) -> None:
    try:
        if category is None:
            return
        checks = state.setdefault('rpc_git_checks', [])
        dropped = state.setdefault('rpc_git_checks_dropped', 0)
        if not isinstance(checks, list) or type(dropped) is not int:
            return
        record = _rpc_git_record(
            category, result, error, expected_root=expected_root, expected_revision=expected_revision,
        )
        if len(checks) >= _RPC_GIT_CHECK_LIMIT:
            checks.pop(0)
            state['rpc_git_checks_dropped'] = dropped + 1
        checks.append(record)
    except Exception:
        # Diagnostic recording must never replace the observed result/failure.
        pass


def _rpc_observed_git_run(state: dict[str, object], original_run, expected_root: Path,
                          expected_revision: str, argv, *args, **kwargs):
    category = _rpc_git_category(argv)
    try:
        result = original_run(argv, *args, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _record_rpc_git_check(state, category, error=exc)
        raise
    _record_rpc_git_check(
        state, category, result, expected_root=expected_root, expected_revision=expected_revision,
    )
    return result


def test_rpc_failure_diagnostics_are_redacted_and_cycle_safe() -> None:
    marker = 'PRIVATE_CANARY_RPC_DIAGNOSTIC'
    try:
        try:
            raise OSError(5, marker)
        except OSError as context:
            raise RuntimeError(marker) from context
    except RuntimeError as error:
        diagnostic = _rpc_failure_diagnostic(error, [{
            'category': 'clean', 'return_code': 0, 'stderr_present': False, 'clean': True,
        }])
    assert marker not in repr(diagnostic)
    assert diagnostic['class'] == 'RuntimeError'
    assert diagnostic['context'][0]['class'] == 'OSError'
    assert diagnostic['context'][0]['errno'] == 5
    assert diagnostic['git_checks'][0]['clean'] is True

    cyclic = RuntimeError(marker)
    cyclic.__context__ = cyclic
    assert len(_rpc_failure_diagnostic(cyclic, [])['context']) == 1

    try:
        try:
            raise OSError(6, marker)
        except OSError:
            raise RuntimeError(marker) from None
    except RuntimeError as error:
        suppressed = _rpc_failure_diagnostic(error, [])
    assert suppressed['context'][0]['class'] == 'OSError'


def _prod_runtime(runtime: Path, patch):
    from app.ops import bws_installation_admission as admission
    from scripts import postgres_deploy_service as launcher

    for module in (launcher, admission):
        patch.setattr(module, "_OWNER_UID", os.geteuid())
        patch.setattr(module, "_OWNER_GID", os.getegid())

    def open_owned(path):
        assert path in {runtime, runtime.parent}
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def open_directory(path):
        fd = open_owned(path)
        return fd, os.fstat(fd)

    patch.setattr(launcher, "_RESERVATION_DIRECTORY", runtime)
    patch.setattr(launcher, "_open_owned_directory", open_owned)
    patch.setattr(admission, "_RUNTIME_DIRECTORY", runtime)
    patch.setattr(admission, "_RECEIPT_DIRECTORY", runtime.parent / "receipts")
    patch.setattr(admission, "_open_directory", open_directory)
    return launcher, admission


def _assert_reserved(lock: Path):
    import fcntl

    with lock.open("rb") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        raise AssertionError("an exclusive writer could enter")


def test_prod_stop_hook_has_no_write_path_during_installation(tmp_path, monkeypatch):
    import fcntl
    from types import SimpleNamespace
    from app.ops import postgres_deploy_linux as linux

    root = Path(__file__).resolve().parents[2]
    runtime = tmp_path / "runtime"
    launcher, admission = _prod_runtime(runtime, monkeypatch)
    lock = runtime / admission._GLOBAL_LOCK
    slot = runtime / "prod.source-installation.lock"
    effects = []

    def load(channel):
        assert channel == "prod"
        effects.append("load")
        return SimpleNamespace(password_file=lock)

    def cleanup(*, all_consumers_stopped):
        assert all_consumers_stopped
        _assert_reserved(lock)
        _assert_reserved(slot)
        with lock.open("rb") as caller:
            try:
                fcntl.flock(caller, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("an ordinary caller entered during PROD cleanup")
        effects.append("cleanup")

    monkeypatch.setattr(linux.LinuxConfig, "load", load)
    monkeypatch.setattr(linux, "LinuxEffects", lambda config: SimpleNamespace(
        config=config, compose=lambda *_args: "", quiescent=lambda: True,
        source=SimpleNamespace(cleanup=cleanup),
    ))

    def snapshot():
        return {p.name: (p.lstat().st_ino, p.lstat().st_mode, p.read_bytes() if p.is_file() else None)
                for p in tmp_path.rglob("*")}

    def check(*, safe=False):
        before = snapshot()
        for dispatch in (linux.main, lambda args: launcher._dispatch(root, "prod", args)):
            effects.clear()
            assert dispatch(["cleanup", "prod"]) == 0
            assert effects == (["load", "cleanup"] if safe else [])
            assert snapshot() == before

    check()
    runtime.mkdir(mode=0o700)
    check()
    lock.touch(mode=0o600)
    check()
    slot.touch(mode=0o600)
    for path in (lock, slot):
        path.chmod(0o644)
        check()
        path.chmod(0o600)
        path.write_bytes(b"unknown")
        check()
        path.unlink()
        path.symlink_to(tmp_path / "missing")
        check()
        path.unlink()
        path.touch(mode=0o600)
    for channel in ("dev", "test"):
        owner = runtime / f"{channel}.source-installation.lock"
        owner.touch(mode=0o600)
        owner.write_bytes(b"unresolved")
        check()
        owner.unlink()
    with lock.open("rb") as held:
        for mode in (fcntl.LOCK_EX, fcntl.LOCK_SH):
            fcntl.flock(held, mode | fcntl.LOCK_NB)
            check()
    check(safe=True)

    # Losing admission after the stop probe must not recreate state or run cleanup.
    probe = admission.cleanup_must_skip

    for mode in (fcntl.LOCK_EX, fcntl.LOCK_SH):
        with lock.open("rb") as writer:
            def take_lock(channel):
                assert not probe(channel)
                fcntl.flock(writer, mode | fcntl.LOCK_NB)
                return False

            monkeypatch.setattr(admission, "cleanup_must_skip", take_lock)
            effects.clear()
            assert launcher._dispatch(root, "prod", ["cleanup", "prod"]) == 0
            assert not effects

    def lose_slot(channel):
        assert not probe(channel)
        slot.unlink()
        return False

    monkeypatch.setattr(admission, "cleanup_must_skip", lose_slot)
    effects.clear()
    assert launcher._dispatch(root, "prod", ["cleanup", "prod"]) == 0
    assert not effects and not slot.exists()


def test_prod_reservation_preserves_source_rpc_boundary(tmp_path):
    # A fresh interpreter starts without cached app modules or any real host configuration.
    subprocess.run(
        [sys.executable, "-I", "-B", "-c",
         "import runpy, sys; sys.path.insert(0, sys.argv[1]); "
         "runpy.run_path(sys.argv[2])['_exercise_prod_launcher']()",
         str(Path(__file__).resolve().parents[2]), str(Path(__file__).resolve())],
        cwd=tmp_path, env={"PATH": os.defpath}, check=True, timeout=60,
    )


def _exercise_prod_launcher():
    import fcntl
    import io
    from types import SimpleNamespace
    from unittest.mock import patch
    import pytest
    from scripts import postgres_deploy_service as launcher

    root = Path(__file__).resolve().parents[2]
    runtime = Path.cwd() / "runtime"
    runtime.mkdir(mode=0o700)
    lock = runtime / launcher._GLOBAL_LOCK_NAME
    lock.touch(mode=0o600)
    launcher._RESERVATION_DIRECTORY = runtime
    launcher._OWNER_UID, launcher._OWNER_GID = os.geteuid(), os.getegid()
    launcher._open_owned_directory = lambda path: os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    events = []
    loader = launcher._install_source_loader

    def dispatch(action, rpc_action=None):
        request = {"action": rpc_action}
        if rpc_action in ("source-installation", "source-installation-reconcile"):
            request.update(operation_id="11111111-2222-4333-8444-555555555555",
                           candidate_sha="a" * 40, image_digest="sha256:" + "b" * 64,
                           bundle_name="synthetic-prod")
        with patch.object(sys, "stdin", io.StringIO(json.dumps(request))):
            return launcher._dispatch(root, "prod", [action, "prod"])

    class Listener:
        def __init__(self, path, _handler):
            self.path = Path(path)

        def __enter__(self):
            _assert_reserved(lock)
            self.path.touch(mode=0o600)
            return self

        def __exit__(self, *_args):
            self.path.unlink()

        def serve_forever(self):
            with lock.open("rb") as probe:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            events.append("listening")

    refuse_recovery = False

    def supervisor(channel, request):
        assert channel == "prod"
        _assert_reserved(lock)
        _assert_reserved(runtime / "prod.source-installation.lock")
        events.append(request["action"])
        if refuse_recovery:
            from app.ops.postgres_deploy_linux import UnknownDeployFenceRefused
            raise UnknownDeployFenceRefused("supplied_plan_is_valid")
        return {}

    def install_loader(source_root):
        _assert_reserved(lock)
        finder = loader(source_root)
        events.append("import")
        _prod_runtime(runtime, patches)
        from app.ops import postgres_deploy_linux as linux

        assert getattr(linux, launcher._SOURCE_HASH_ATTRIBUTE)
        patches.setattr(linux, "os", SimpleNamespace(**{**vars(os), "geteuid": lambda: 0}))
        patches.setattr(linux.sys, "platform", "linux")
        patches.setattr(linux.LinuxConfig, "load", lambda channel: SimpleNamespace(
            channel=channel, socket_path=runtime / "prod.sock",
        ))
        patches.setattr(linux, "_root_directory", lambda path: None)
        patches.setattr(linux, "DeploymentSupervisor", lambda _config: object())
        patches.setattr(linux.socketserver, "ThreadingUnixStreamServer", Listener)
        patches.setattr(linux, "_rpc_via_supervisor", supervisor)
        return finder

    launcher._candidate_checkout_root = lambda _sha: root
    launcher._recovery_checkout_root = lambda _sha: pytest.fail("PROD source recovery")
    launcher._consume_start_authorization = lambda *_args: pytest.fail("PROD start grant")
    launcher._install_source_loader = lambda _root: pytest.fail("import during installation")
    with lock.open("rb") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for action in ("serve", "rpc"):
            with pytest.raises(RuntimeError, match="bws_preimport_reservation_refused"):
                dispatch(action, "reconcile-unknown")
        assert dispatch("cleanup") == 0
        assert not events and "app.ops.postgres_deploy_linux" not in sys.modules

    launcher._install_source_loader = install_loader
    with pytest.MonkeyPatch.context() as patches:
        assert dispatch("serve") == 0
        assert events == ["import", "listening"]
        assert dispatch("rpc", "reconcile-unknown") == 0
        assert events[-1] == "reconcile-unknown"
        refuse_recovery = True
        with patch.object(sys, "stdout", io.StringIO()) as reply:
            assert dispatch("rpc", "reconcile-unknown") == 78
            assert json.loads(reply.getvalue()) == {"refused": True, "missing_predicate": "supplied_plan_is_valid"}

        from app.ops import bws_installation_transaction as transaction
        for entrypoint in ("run_source_installation", "reconcile_source_installation"):
            patches.setattr(transaction, entrypoint, lambda *_args: pytest.fail("PROD source transaction"))
        before_unverified_rpc = list(events)
        for action in ("source-installation", "source-installation-reconcile"):
            with pytest.raises(RuntimeError, match="bws_candidate_checkout_refused"):
                dispatch("rpc", action)
            assert events == before_unverified_rpc

        from app.ops import bws_installation_admission as admission
        owner = runtime / "dev.source-installation.lock"
        owner.touch(mode=0o600)
        owner.write_bytes(b"unresolved")
        for action in ("serve", "rpc"):
            with pytest.raises(admission.InstallationAdmissionRefused):
                dispatch(action, "reconcile-unknown")
            assert events[-1] == "import"


def test_prod_source_installation_requires_bound_approval(tmp_path, monkeypatch, capsys):
    import io
    from types import SimpleNamespace
    from tests.deploy.bws_fixture_support import _protected_temp_path
    from tests.deploy.bws_prod_fixture import prod_case, _write
    from app.ops import bws_source_image_cache
    from app.ops import bws_installation_transaction as transaction
    from app.ops import postgres_deploy_linux as linux
    from scripts import postgres_deploy_service as launcher

    with _protected_temp_path(tmp_path, repository_root=Path(__file__).resolve().parents[2]) as work:
        case = prod_case(work, monkeypatch)
        capsys.readouterr()
        monkeypatch.setattr(sys, "path", list(sys.path))
        from app.ops import bws_control_installation, bws_installation_lifecycle, native_journaling_acceptance, pg_acceptance  # noqa: F401
        monkeypatch.setattr(launcher, "__file__", str(case.script))
        monkeypatch.setattr(launcher, "__name__", "__main__")
        calls = []

        def census(_ports, channel):
            assert channel == "prod"
            assert case.owner.stat().st_size and (case.config.root / "config/deploy/prod.env.lock/bws-owner").exists()
            calls.append("admitted")
            raise RuntimeError("synthetic busy host")

        monkeypatch.setattr(transaction._NativePorts, "cleanup_callers", census)
        real_os = linux.os
        root_os = SimpleNamespace(**{**vars(os), "geteuid": lambda: 0})

        def load(channel):
            assert channel == "prod"
            linux.os = real_os
            return case.config

        monkeypatch.setattr(linux.LinuxConfig, "load", load)

        def dispatch():
            monkeypatch.setattr(linux, "os", root_os)
            monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(case.request)))
            code = launcher._dispatch(case.root, "prod", ["rpc", "prod"], caller_checkout=case.root)
            reply = capsys.readouterr()
            assert "Installer operator" not in reply.err + reply.out and str(work) not in reply.err + reply.out
            return code, reply

        def refused():
            code, reply = dispatch()
            assert code == 78 and not reply.out and not calls, (key, reply)
            assert not case.owner.exists() and not case.receipt.exists()
            assert not (case.config.root / "config/deploy/prod.env.lock").exists()

        key = "missing"
        case.grant.unlink()
        refused()
        for key, wrong in (
            ("operation_id", "11111111-2222-4333-8444-555555555555"), ("candidate_sha", "a" * 40),
            ("image_digest", "sha256:" + "f" * 64), ("bundle_name", "wrong"), ("valid_until", 1),
            ("approved_plan_digest", "sha256:" + "b" * 64), ("stable_sha", "e" * 40),
            ("qualification_sha256", "d" * 64), ("functional_receipt_id", "sha256:" + "c" * 64),
        ):
            original = case.approval[key]
            case.approval[key] = wrong
            case.save_approval()
            refused()
            case.approval[key] = original
        case.save_approval()
        key = "missing cached image"
        with monkeypatch.context() as absent:
            absent.setattr(linux, "_command", lambda *a, **kw: "[]")
            absent.setattr(bws_source_image_cache, "require_capacity_guard",
                           lambda: pytest.fail("unavailable image reached pull path"))
            refused()
        deployment = case.config.root / "app/ops/postgres_deploy_linux.py"
        installed = deployment.read_bytes()
        key = "unfenced predecessor"
        deployment.write_bytes(installed.replace(b"if args.channel in {'dev', 'test', 'prod'}:",
                                                 b"if args.channel in {'dev', 'test'}:"))
        refused()
        deployment.write_bytes(installed)
        key = "older launcher bypasses PROD reservation"
        original_launcher = case.old.read_bytes()
        unfenced = original_launcher.replace(
            b'    if channel not in {"dev", "test", "prod"} or os.geteuid()',
            b'    if channel == "prod":\n        return _PreimportReservation(None)\n'
            b'    if channel not in {"dev", "test"} or os.geteuid()',
        )
        assert unfenced != original_launcher
        case.old.write_bytes(unfenced)
        case.approval["qualification_sha256"] = _write(
            case.proof, {**case.qualification, "launcher_sha256": transaction._sha(unfenced)},
        )
        case.save_approval()
        refused()
        case.old.write_bytes(original_launcher)
        case.approval["qualification_sha256"] = _write(case.proof, case.qualification)
        case.save_approval()
        key = "older admission skips PROD owners"
        admission = case.config.root / "app/ops/bws_installation_admission.py"
        trusted = admission.read_bytes()
        admission.write_bytes(trusted.replace(
            b'    with installation_admission(channel, mode="shared", cleanup=cleanup):',
            b'    if channel == "prod":\n        yield\n        return\n'
            b'    with installation_admission(channel, mode="shared", cleanup=cleanup):',
        ))
        assert admission.read_bytes() != trusted
        refused()
        admission.write_bytes(trusted)
        for key, wrong in (("operator", ""), ("valid_until", 1), ("procedure", "deploy"),
                           ("host", "foreign"), ("config_sha256", "d" * 64), ("launcher_sha256", "e" * 64)):
            case.approval["qualification_sha256"] = _write(case.proof, {**case.qualification, key: wrong})
            case.save_approval()
            refused()
        case.approval["qualification_sha256"] = _write(case.proof, case.qualification)
        case.save_approval()
        case.grant.chmod(0o644)
        refused()
        case.grant.chmod(0o600)
        case.proof.rename(case.proof.with_suffix(".original"))
        case.proof.symlink_to(case.proof.with_suffix(".original"))
        refused()
        case.proof.unlink()
        case.proof.with_suffix(".original").rename(case.proof)
        case.release["github"].refs["stable"] = case.release["baseline"]
        refused()
        case.release["github"].refs["stable"] = case.release["merged"]
        case.release["github"].refs["test"] = case.release["baseline"]
        refused()
        case.release["github"].refs["test"] = case.request["candidate_sha"]
        receipt = Path(case.release["evidence"]["functional_evidence"]["receipt"])
        signed = receipt.read_bytes()
        receipt.write_bytes(b"{}")
        refused()
        receipt.write_bytes(signed)
        original = case.plan.read_bytes()
        case.plan.write_bytes(original.replace(b"- [x]", b"- [ ]"))
        refused()
        case.plan.write_bytes(original)

        # A previous ordinary deployment still needs recovery. Its empty
        # channel marker must remain reachable without a competing source hold.
        from app.ops import bws_installation_admission as owners
        retained = case.config.root / "config/deploy/prod.env.lock"
        retained.mkdir(mode=0o700)
        marker = retained / "bws-owner"
        marker.touch(mode=0o600)
        identity = marker.stat().st_ino
        code, reply = dispatch()
        assert code == 78 and not reply.out and not calls
        assert not case.receipt.exists() and not case.owner.exists()
        assert marker.stat().st_ino == identity and marker.read_bytes() == b""
        with owners.shared_caller_reservation("prod"):
            pass
        marker.unlink()
        retained.rmdir()

        code, reply = dispatch()
        assert code == 0, reply.err
        result = json.loads(reply.out)["source_installation"]
        assert calls == ["admitted"]
        assert result["status"] == "refused_before_backup" and result["prebackup_gate"] == "caller_census"
        assert json.loads(case.receipt.read_bytes()) == result


def _prod_rehearsal(tmp_path, fault, generation):
    from tests.deploy.bws_fixture_support import _protected_temp_path

    with _protected_temp_path(tmp_path, repository_root=Path(__file__).resolve().parents[2]) as work:
        subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).with_name("bws_prod_rehearsal.py")), fault, generation],
            cwd=work, env={"PATH": os.defpath, "HOME": str(work)}, check=True, timeout=100,
        )


@pytest.mark.parametrize("generation", ["legacy", "pre-retry", "shared"])
def test_prod_shared_installer_transition_rehearsal(tmp_path, generation):
    _prod_rehearsal(tmp_path, "none", generation)


@pytest.mark.parametrize("fault", [
    "ownership", "template", "duplicate", "database", "grant", "dropin", "stop", "replace", "final", "receipt",
    "shared-restore", "pre-retry-replace",
])
def test_prod_shared_installer_failure_rehearsal(tmp_path, fault):
    if fault in {"shared-restore", "pre-retry-replace"}:
        _prod_rehearsal(tmp_path, "replace", fault.rpartition("-")[0])
    else:
        _prod_rehearsal(tmp_path, fault, "legacy")
