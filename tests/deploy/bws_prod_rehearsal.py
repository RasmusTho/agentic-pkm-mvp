"""One disposable interpreter for both sides of the synthetic PROD profile RPC."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext, redirect_stdout, redirect_stderr
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import sys
import tempfile
from types import SimpleNamespace
import zipfile

import pytest

REPOSITORY = Path(__file__).resolve().parents[2]
BOOTSTRAP = "scripts/postgres_deploy_service.py"
READER = "app/ops/bws_installation_admission.py"
CONTRACT = "config/secrets/host_secret_contract.json"
TOOLING = {
    "scripts/deploy_channel.sh": 0o755,
    "scripts/lib/deploy_channel_compose.sh": 0o644,
    "scripts/lib/instance_state_deployment.sh": 0o644,
    "docker-compose.yaml": 0o644,
    "docker-compose.prod.yml": 0o644,
}
OTHER = ("docker-compose.dev.yml", "docker-compose.test.yml")


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _prepare_checkout(root):
    """Use a small real import closure instead of copying the entire repository."""
    from tests.deploy.bws_prod_fixture import _git

    # Keep module names literal so the test selector can follow static consumers.
    importlib.import_module("app.ops.bws_control_installation")
    importlib.import_module("app.ops.native_host_configuration")
    importlib.import_module("app.ops.native_source_admission")
    importlib.import_module("app.ops.native_source_bootstrap")
    importlib.import_module("app.ops.native_journaling_acceptance")
    importlib.import_module("app.ops.pg_acceptance")
    importlib.import_module("app.ops.heavy_acceptance")
    importlib.import_module("app.ops.karakeep_deploy")
    importlib.import_module("app.instance.mvr05_cutover")
    importlib.import_module("app.config.activation_scope")
    importlib.import_module("scripts.compose_env")
    for name, module in tuple(sys.modules.items()):
        if name.partition(".")[0] not in {"app", "scripts"} or not getattr(module, "__file__", None):
            continue
        source = Path(module.__file__)
        target = root / source.relative_to(REPOSITORY)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, target)
    for name in (*TOOLING, *OTHER, CONTRACT):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPOSITORY / name, target)
    _git(root, "add", CONTRACT, *OTHER, *TOOLING)


@contextmanager
def _sources(root, cache=None):
    """Load this side's actual modules, without borrowing the other side's cache."""
    from tests.deploy.bws_prod_fixture import launcher

    def unload():
        return {key: sys.modules.pop(key) for key in tuple(sys.modules)
                if key.partition(".")[0] in {"app", "scripts"}}

    saved = unload()
    if cache is not None:
        sys.modules.update(cache)
    original = sys.path[:]
    sys.path.insert(0, str(root))
    finder = launcher._install_source_loader(root)
    try:
        yield
    finally:
        sys.meta_path.remove(finder)
        sys.path[:] = original
        loaded = unload()
        if cache is not None:
            cache.update(loaded)
        sys.modules.update(saved)


def _installed_ports(case, control):
    from app.ops import bws_installation_transaction as transaction
    from app.ops import bws_installation_admission as admission
    from tests.deploy import bws_prod_fixture as fixture

    for name in ("_OWNER_UID", "_OWNER_GID", "_RUNTIME_DIRECTORY", "_RECEIPT_DIRECTORY",
                 "_HOST_CONFIGURATION", "_FIXED_LAUNCHER", "_FIXED_RUNTIME", "_PROC", "os", "_open_directory"):
        setattr(admission, name, getattr(fixture.admission, name))
    transaction._OWNER_UID, transaction._OWNER_GID = os.geteuid(), os.getegid()
    transaction._CONTROL_DIRECTORY = control
    transaction._LAUNCHER = case.old


def _root_fixture_mount(lifecycle, base):
    """Let the disposable tree stand in for the host root filesystem.

    The heavy container has a read-only root, so its only writable trees are
    separate mounts. Report the one mount that holds the fixture as the root
    mount. Every other mount keeps its real ID and is still refused.
    """
    observe = lifecycle._control_path_mount

    def mount(path):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return observe(fd, mode="path_selected", role="control")
        finally:
            os.close(fd)

    root, fixture = mount("/"), mount(base)
    if fixture != root:
        lifecycle._control_path_mount = lambda fd, **context: (
            root if (actual := observe(fd, **context)) == fixture else actual
        )


def _setup_host(case, base, patch, journal_root):
    from app.ops import native_host_configuration as native, postgres_deploy_linux as linux
    from tests.ops.test_bws_installation_transaction import _ordinary_terminal_installation_fixture
    from tests.deploy import bws_prod_fixture as fixture

    root = case.config.root
    (root / "config/deploy").rmdir()  # Empty until the terminal journal is installed.
    terminal = _ordinary_terminal_installation_fixture(
        base, patch, "prod", application_root=root, journal_root=journal_root,
    )
    assert not terminal.journal.directory.is_relative_to(base)
    config_path = case.proof.parent / "prod.json"
    case.qualification["config_sha256"] = fixture._write(config_path, terminal.native_config)
    def read_config(path):
        assert path == Path("/etc/yggdrasil/bws-deploy/prod.json")
        return json.loads(config_path.read_bytes())

    linux._private_json = read_config
    # No Docker, journal socket, package installation or deployment.
    docker = linux._command
    linux._command = lambda argv, **kw: (
        fixture.linux._command(argv, **kw) if argv[1] == "--host" else docker(argv, **kw)
    )
    linux._emit_native_diagnostic = lambda payload: None
    native.metadata = SimpleNamespace(version=native._RUNTIME_PACKAGES.__getitem__)
    ledger = base / "ownership"
    ledger.mkdir(mode=0o700)
    for name in ("ownership-ledger.json", "ownership-key.json"):
        (ledger / name).touch(mode=0o600)
    if not os.geteuid() or not os.getegid():
        # The temporary files belong to the test process even under root-run CI.
        check = native.require_ownership_ledger
        native.require_ownership_ledger = lambda path, uid, gid: check(path, os.geteuid(), os.getegid())
    revision, digest = terminal.plan.revision, terminal.plan.image_digest
    terminal.pin.write_text(terminal.pin.read_text() + f"APP_IMAGE_TAG={revision}\nAPP_IMAGE_DIGEST_SUFFIX=@{digest}\n")
    receipt = root / "ops/deployments/prod-latest.json"
    receipt.write_text(json.dumps({**json.loads(receipt.read_bytes()), "sha": revision, "image_digest": digest}))
    for name in (*TOOLING, *OTHER):
        target = root / name
        target.write_bytes(b"# synthetic installed generation\n" + target.read_bytes())
    return terminal, ledger, receipt


def _record(path):
    info = path.lstat()
    assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    assert (info.st_uid, info.st_gid) == (os.geteuid(), os.getegid())
    return path.read_bytes(), stat.S_IMODE(info.st_mode), info.st_ino, info.st_mtime_ns


def _snapshot(paths):
    return {path: _record(path) for path in paths}


def _verify_backup(bundle, originals, targets):
    assert stat.S_IMODE(bundle.stat().st_mode) == 0o700
    manifest, mode, *_ = _record(bundle / "manifest.json")
    assert mode == 0o600
    rows = json.loads(manifest)
    assert len(rows) == len(originals) == len(list(bundle.iterdir())) - 1
    assert {(row["root"], row["path"]) for row in rows} == set(originals)
    for row in rows:
        key = row["root"], row["path"]
        before = row["before"]
        payload, mode = originals[key]
        assert _record(bundle / before["file"])[:2] == (payload, 0o600)
        assert before["sha256"] == _digest(payload) and before["mode"] == mode
        after, mode = targets[key]
        assert row["after_sha256"] == _digest(after) and row["mode"] == mode
    return _digest(manifest)


def _exercise(base, fault, generation, journal_root):
    archived = {"legacy": "bws-prod-7059.zip", "pre-retry": "bws-prod-7087.zip"}.get(generation)
    # PROD never restarts a restored generation whose launcher was replaced.
    legacy = archived is not None
    from tests.deploy import bws_prod_fixture as fixture
    from app.release_channels import promotion_receipt
    from tests.deploy.bws_prod_fixture import launcher

    patch = pytest.MonkeyPatch()
    with redirect_stdout(io.StringIO()):
        case = fixture.prod_case(base, patch, prepare_candidate=_prepare_checkout)
    root = case.config.root
    backup, control = base / "backup", base / "control"
    backup.mkdir(mode=0o700)
    control.mkdir(mode=0o755)
    if legacy:
        with zipfile.ZipFile(REPOSITORY / "tests/deploy/fixtures" / archived) as archive:
            old_launcher, old_reader = archive.read(BOOTSTRAP), archive.read(READER)
        assert (_digest(old_launcher), _digest(old_reader)) in fixture.transaction._PROD_FENCED_PREDECESSORS
        case.old.write_bytes(old_launcher)
        (root / READER).write_bytes(old_reader)
        (root / BOOTSTRAP).write_bytes(old_launcher)
    else:
        case.old.write_bytes(case.script.read_bytes())
    case.qualification["launcher_sha256"] = _digest(case.old.read_bytes())
    launcher.__file__, launcher.__name__ = str(case.script), "__main__"
    sys.pycache_prefix = "/dev/null"
    sys.dont_write_bytecode = True
    os.chdir(root)
    with _sources(case.root):
        from tests.ops.test_bws_installation_lifecycle import configure_control_path_service, configure_preserved_dropin
        from app.ops import bws_control_installation as files, bws_installation_admission as owners
        from app.ops import bws_installation_lifecycle as lifecycle
        from app.ops import bws_installation_transaction as transaction
        from app.ops import postgres_deploy_linux as linux
        from app.release_channels import stable_promotion as release, promotion_receipt as receipts

        _installed_ports(case, control)
        release.channels._api, release._github = case.release["api"], case.release["github"].archive
        release.datetime = fixture.stable_promotion.datetime
        receipts._fetch_authoritative_prod_baseline = promotion_receipt._fetch_authoritative_prod_baseline
        transaction._BACKUP_DIRECTORY = backup
        # The platform and finite resource census are external inputs to the real FD guard.
        files._source_descriptor_capacity_snapshot = lambda: (10, 10000, 10000)
        files.os = SimpleNamespace(**{**vars(os), "listdir": lambda path:
            [str(os.getpid())] if path == "/proc/self/task" else os.listdir(path)})
        host, ledger, receipt = _setup_host(case, base, patch, journal_root)
        case.approval["qualification_sha256"] = fixture._write(case.proof, case.qualification)
        case.save_approval()
        state = {"events": []}
        owner = f"INSTANCE_OWNERSHIP_HOST_STATE_DIR={ledger}"
        properties = configure_control_path_service(
            lifecycle, patch, state, control, root, base / "runtime", case.old, "prod",
            [f"PATH=/usr/bin:{control}/lookup:/bin", owner],
        )
        _root_fixture_mount(lifecycle, base)
        path_conf = configure_preserved_dropin(lifecycle, patch, base, properties, "prod")
        ownership_conf = path_conf.with_name("ownership.conf")
        assignment = f'"{owner}"' if legacy else owner
        ownership_conf.write_text(f'[Service]\nEnvironment={assignment}\n')
        properties["Unit", "DropInPaths"].append(str(ownership_conf))
        events = state["events"]
        if fault == "template":
            template = base / "systemd/yggdrasil-bws-deploy@.service.d"
            template.mkdir()
            ownership_conf = ownership_conf.rename(template / ownership_conf.name)
            properties["Unit", "DropInPaths"][-1] = str(ownership_conf)
        if fault == "duplicate":
            duplicate = ownership_conf.with_name("duplicate.conf")
            duplicate.write_bytes(ownership_conf.read_bytes())
            properties["Unit", "DropInPaths"].append(str(duplicate))
        if fault == "ownership":
            properties["Service", "Environment"][-1] += "-wrong"
        if fault == "database":
            host.runtime.write_text("DB_DSN=postgresql://app:synthetic@db/app\n")

        retained = _snapshot([
            path_conf, ownership_conf, *ledger.iterdir(), host.pin, host.runtime, receipt,
            case.proof.parent / "prod.json", *(root / name for name in OTHER),
        ])
        launcher_key = ("launcher", case.old.name)
        deployed = {launcher_key: case.old}
        for name in (*TOOLING, CONTRACT, "app/ops/postgres_deploy_linux.py"):
            deployed["application", name] = root / name
        if legacy:
            if (root / READER).read_bytes() != (case.root / READER).read_bytes():
                deployed["application", READER] = root / READER
            deployed["application", BOOTSTRAP] = root / BOOTSTRAP
        originals = {key: _record(path)[:2] for key, path in deployed.items()}
        targets = {key: _record(case.root / (BOOTSTRAP if key == launcher_key else key[1]))[:2]
                   for key in deployed}
        bundle = backup / case.request["bundle_name"]
        channel_owner = root / "config/deploy/prod.env.lock/bws-owner"
        observed = {}

        def connect(path):
            assert path == "/run/yggdrasil/bws-deploy/prod.sock"
            events.append("socket")

        # A restored common generation must also prove listener readiness.
        transaction.socket = SimpleNamespace(
            AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM,
            socket=lambda *args: nullcontext(SimpleNamespace(connect=connect, settimeout=lambda seconds: None)),
        )

        def systemd(argv):
            if argv[0] == "systemctl":
                assert argv[-1] == "yggdrasil-bws-deploy@prod.service"
                if not events:
                    assert argv[-2] == "stop"
                    observed["owner"] = _record(case.owner)
                    observed["channel"] = _record(channel_owner)
                    observed["backup"] = _snapshot(bundle.iterdir())
                    assert _record(case.old)[:2] == targets[launcher_key]
                    assert all(_record(path)[:2] == originals[key]
                               for key, path in deployed.items() if key != launcher_key)
                assert launcher._dispatch(root, "prod", ["cleanup", "prod"]) == 0
            answer = transport(argv)
            if fault == "stop" and argv[0] == "systemctl":
                raise OSError("stop response lost")
            return answer

        transport = lifecycle._run
        lifecycle._run = systemd

        def replace(src, dst, **kwargs):
            os.replace(src, dst, **kwargs)
            if fault in {"grant", "dropin"} and dst == case.old.name and not observed:
                observed["backup"] = _snapshot(bundle.iterdir())
                if fault == "grant":
                    case.approval["operator"] = "Substitute"
                    case.save_approval()
                else:
                    # Even a byte-identical new inode invalidates the retained proof.
                    observed["owner"] = _record(case.owner)
                    observed["channel"] = _record(channel_owner)
                    replacement = ownership_conf.with_suffix(".replacement")
                    replacement.write_bytes(ownership_conf.read_bytes())
                    replacement.replace(ownership_conf)
                    assert _record(ownership_conf)[2] != retained[ownership_conf][2]
                    retained[ownership_conf] = _record(ownership_conf)
            if fault == "replace" and dst == "deploy_channel_compose.sh" and not observed.get("interrupted"):
                assert events == ["stop"]
                assert _record(root / "scripts/lib" / dst)[:2] == targets["application", "scripts/lib/" + dst]
                observed["interrupted"] = True
                raise OSError("response lost after rename")

        files.os.replace = replace
        if fault == "receipt":
            publish = owners._write_operation_receipt

            def drop_reply(operation_id, raw):
                publish(operation_id, raw)
                raise OSError("response lost after receipt publication")

            owners._write_operation_receipt = drop_reply

        def consume():
            with patch.context() as service:
                service.setattr(launcher, "os", SimpleNamespace(**{**vars(os), "getpid": lambda: 456}))
                assert launcher._preimport_reservation("prod", "serve").authorized_start
                events.append("permit")

        state["consume_start"] = consume

        cache = {}
        supervisor = None

        def profile(channel, request):
            nonlocal supervisor
            assert channel == "prod" and request["action"] == "source-installation-profile"
            events.append("profile")
            if fault == "final" and events.count("profile") == 3:
                # A valid JSON contract with different bytes after the file handle closed.
                contract = root / CONTRACT
                contract.write_bytes(contract.read_bytes() + b"\n")
            with _sources(root, cache):
                _installed_ports(case, control)
                from app.ops import bws_installation_lifecycle as installed, postgres_deploy_linux as server
                installed.LAUNCHER, installed.os = str(case.old), lifecycle.os
                server._private_json = linux._private_json
                if supervisor is None:
                    supervisor = server.DeploymentSupervisor(server.LinuxConfig.load(channel))
                response = supervisor.request({**request, "_peer_credentials": (os.getpid(), os.geteuid(), os.getegid())})
                actual = response["source_installation_profile"]
                assert {row["path"] for row in actual["modules"]} >= {
                    READER, "app/ops/postgres_deploy_linux.py", "app/ops/bws_installation_lifecycle.py",
                }
                assert actual["contract_sha256"] == _digest((root / CONTRACT).read_bytes())
                return response

        linux._rpc_via_supervisor = profile
        real_os = linux.os
        original_load = linux.LinuxConfig.load

        def load(channel):
            linux.os = real_os
            return original_load(channel)

        linux.LinuxConfig.load = load

        def dispatch(request, *, refused=False):
            linux.os = SimpleNamespace(**{**vars(os), "geteuid": lambda: 0})
            sys.stdin = io.StringIO(json.dumps(request))
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                code = launcher._dispatch(root, "prod", ["rpc", "prod"], caller_checkout=case.root)
            reply = out.getvalue()
            assert str(base) not in reply + err.getvalue() and "Installer operator" not in reply + err.getvalue()
            if refused:
                assert code == 78 and not reply
                return None
            assert code == 0, (code, events, err.getvalue())
            return json.loads(reply)["source_installation"]

        expected = {
            "none": "installed", "ownership": "refused_before_backup", "database": "refused_before_backup",
            "template": "refused_before_backup", "duplicate": "refused_before_backup",
            "grant": "refused_before_stop", "stop": None, "dropin": None,
            "replace": "compensated_stopped" if legacy else "compensated_restored",
            "final": "unknown", "receipt": "installed",
        }[fault]
        result = dispatch(case.request, refused=fault in {"receipt", "stop", "dropin"})
        recovery = {**case.request, "action": "source-installation-reconcile"}
        assert _snapshot(retained) == retained
        if fault == "receipt":
            assert _record(case.owner) == observed["owner"] and _record(channel_owner) == observed["channel"]
            assert dispatch({**recovery, "bundle_name": "wrong"})["status"] == "unresolved"
            assert _record(case.owner) == observed["owner"] and _record(channel_owner) == observed["channel"]
            # Recovery uses the original binding even after the host grant expires.
            case.grant.unlink()
            result = dispatch(recovery)
        if expected is not None:
            assert result["status"] == expected, (result, events)
            assert result == json.loads(case.receipt.read_bytes())
            assert result["operation_id"] == case.request["operation_id"]
            assert result["candidate_sha"] == case.request["candidate_sha"]
            assert result["image_digest"] == case.request["image_digest"]
            if "owner" in observed:
                assert result["owner_sha256"] == _digest(observed["owner"][0])
        else:
            assert not case.receipt.exists()
        if expected == "refused_before_backup":
            assert not events and not list(backup.iterdir())
            assert result["backup_manifest_sha256"] is None
            if fault == "database":
                assert result["prebackup_gate"] == "current_writer_snapshot"
            else:
                assert result["prebackup_gate"].startswith("old_kernel_initial_root_control")
        else:
            assert _snapshot(bundle.iterdir()) == observed["backup"]
            manifest = _verify_backup(bundle, originals, targets)
            if result:
                assert result["backup_manifest_sha256"] == manifest
        if expected == "installed":
            assert events == ["stop", "start", "permit", "profile", "profile", "profile"]
            assert result["old_generation_sha256"] != result["new_generation_sha256"]
            assert all(_record(path)[:2] == targets[key] for key, path in deployed.items())
            assert _record(case.old)[1] == 0o755
            assert {name: _record(root / name)[1] for name in TOOLING} == TOOLING
        elif fault == "final":
            assert events == ["stop", "start", "permit", "profile", "profile", "profile", "stop"]
        elif fault == "stop":
            assert events == ["stop"]
            assert _record(case.old)[:2] == targets[launcher_key]
            assert all(_record(path)[:2] == originals[key] for key, path in deployed.items() if key != launcher_key)
        else:
            if fault == "replace":
                assert events == (["stop"] if legacy else ["stop", "start", "permit", "socket"])
            else:
                assert not events
            assert fault != "replace" or observed["interrupted"]
            assert all(_record(path)[:2] == originals[key] for key, path in deployed.items())

        # Neither the wrong recovery binding, an exact retry nor repeated reconciliation can replay effects.
        held = fault in {"stop", "dropin", "final"} or expected == "compensated_stopped"
        if held:
            assert _record(case.owner) == observed["owner"] and _record(channel_owner) == observed["channel"]
            assert owners.cleanup_must_skip("prod")
            assert launcher._dispatch(root, "prod", ["cleanup", "prod"]) == 0
        else:
            assert not channel_owner.parent.exists() and not case.owner.read_bytes()
        before = _snapshot([*deployed.values(), *retained, *case.runtime.iterdir(), *backup.glob("*/*")])
        before_events = list(events)
        assert dispatch({**recovery, "bundle_name": "wrong"})["status"] == "unresolved"
        assert dispatch(recovery) == (result or {"status": "unresolved", "reason": "receipt_invalid"})
        dispatch(case.request, refused=True)
        assert before_events == events and _snapshot(before) == before
        if held:
            assert _record(channel_owner) == observed["channel"]
        else:
            assert not channel_owner.parent.exists()


if __name__ == "__main__":
    sys.path.insert(0, str(REPOSITORY))
    # Protected checkout fixtures can be inside Git on Linux. The durable
    # journal must be outside any checkout even when the host files are there.
    with tempfile.TemporaryDirectory(prefix="bws-journal-") as directory:
        _exercise(Path.cwd(), sys.argv[1], sys.argv[2], Path(directory).resolve())
