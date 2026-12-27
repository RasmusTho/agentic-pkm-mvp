"""Regression tests for the instance-state writer inventory.

Issue #4423: `produce_legacy_owners` requires two consecutive snapshots of
unchanged host state to be byte-identical. The per-container fingerprint embeds
the `Mounts` array from `docker inspect`, and Docker does not guarantee that
array's ordering. Those tests pin the fingerprint to mount *content* rather than
to Docker's arbitrary ordering, while keeping the guard's ability to detect a
genuine change.

Issue #4434: `ps`'s `command=` column is a display string — argv joined with
single spaces — not shell syntax. Those tests pin the macOS row parser to that
reading, so an ordinary quoted command line cannot abort the whole native
inventory and thereby fail-close a deploy.

Issue #4518: `InventoryError` refusals from the legacy-owner path named neither
the offending root nor the domain that claimed it, which made a real refusal
undiagnosable without monkeypatching the module. These tests pin every such
refusal to carry a domain, a source, and (where a root is involved) a redacted
identifier for it -- while still never emitting the raw host path.
"""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

import scripts.instance_state_writer_inventory as writer_inventory
from scripts.instance_state_writer_inventory import InventoryError
from tests.helpers.runtime_identity import runtime_reachable_test_root

CONTAINER_ID = "a" * 64

MOUNTS = [
    {"Type": "bind", "Source": "/Users", "Destination": "/Users", "RW": True},
    {"Type": "bind", "Source": "/Volumes", "Destination": "/Volumes", "RW": True},
    {"Type": "volume", "Name": "pkm-dev-tmp", "Destination": "/app/tmp", "RW": True},
    {"Type": "volume", "Name": "pkm-dev-tts", "Destination": "/data/tts", "RW": False},
]

ENV = ["PKM_ENVIRONMENT=dev", "PATH=/usr/local/bin"]


def test_writer_direct_entrypoint_loads_shared_parser_from_outside_repo(tmp_path) -> None:
    script = tmp_path / "instance_state_writer_inventory.py"
    shutil.copy(Path(writer_inventory.__file__).resolve(), script)
    result = subprocess.run(
        [sys.executable, str(script), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout


def test_read_env_bytes_matches_compose_quoted_comment_rules() -> None:
    values = writer_inventory._read_env_bytes(
        b'DESIGN_HANDOFF_APP_LOCAL_SETTINGS="/app/tmp/agentic-pkm/app-local.md" # canonical\n'
        b'VALUE="literal # data" # trailing comment\n'
        b'ESCAPED="prefix\\"suffix" # trailing comment\n'
        b'PLAIN=/app/tmp/runtime.env # canonical\n'
    )

    assert values == {
        "DESIGN_HANDOFF_APP_LOCAL_SETTINGS": "/app/tmp/agentic-pkm/app-local.md",
        "VALUE": "literal # data",
        "ESCAPED": 'prefix"suffix',
        "PLAIN": "/app/tmp/runtime.env",
    }


def test_legacy_inventory_does_not_follow_quoted_channel_directives(tmp_path: Path, monkeypatch) -> None:
    native_settings = tmp_path / "native-app-local.md"
    native_settings.write_bytes(EMPTY_NATIVE_APP_LOCAL_FRONTMATTER)
    monkeypatch.setattr(writer_inventory, "_native_app_local_settings_path", lambda: (native_settings, False))
    _clear_inventory_source_environment(monkeypatch)
    _guard_config_source_reads(tmp_path, monkeypatch)
    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    runtime = tmp_path / "runtime.env"
    runtime.write_text("OTHER=ok\n", encoding="utf-8")
    (deploy / "dev.env").write_text(
        "other.setting: 'unused\n"
        "WATCHER_RUNTIME_ENV_FILE=./missing.env\n"
        "DESIGN_HANDOFF_APP_LOCAL_SETTINGS=/missing.md\n"
        "VAULT_HOST_ROOT=/missing-vault\n"
        "end'\n"
        f"WATCHER_RUNTIME_ENV_FILE={runtime}\n",
        encoding="utf-8",
    )
    owners, _ = writer_inventory._config_legacy_owner_sources(tmp_path, active_channel="dev")
    assert not owners


def test_docker_copy_file_reads_a_complete_tar_after_member_scan(monkeypatch) -> None:
    """Colima's docker-cp tar output remains readable after validation."""

    payload = b"---\npaths:\n  vault: /app/vault\n---\n"
    archive_bytes = io.BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w") as archive:
        member = tarfile.TarInfo("app-local.md")
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))

    class Result:
        returncode = 0
        stdout = archive_bytes.getvalue()
        stderr = b""

    monkeypatch.setattr(writer_inventory.subprocess, "run", lambda *args, **kwargs: Result())

    assert writer_inventory._docker_copy_file("container", "/app-local.md") == payload


QUOTED_CONTAINER_APP_LOCAL_SETTING = (
    b'DESIGN_HANDOFF_APP_LOCAL_SETTINGS="/app/tmp/agentic-pkm/app-local.md" # canonical\n'
)
EMPTY_NATIVE_APP_LOCAL_FRONTMATTER = b"---\nknownVaults: {}\n---\n"


def _native_app_local_frontmatter(vault_root: Path) -> bytes:
    return (
        b"---\nknownVaults:\n  fixture:\n    path: "
        + str(vault_root).encode("utf-8")
        + b"\n---\n"
    )


def _clear_inventory_source_environment(monkeypatch) -> None:
    for name in (
        "VAULT_HOST_ROOT",
        "VAULT_ROOT",
        "WATCHER_VAULT_PATH",
        "VAULT_ROOT_DEV",
        "VAULT_ROOT_TEST",
        "VAULT_ROOT_PROD",
        "WATCHER_RUNTIME_ENV_FILE",
        "INSTANCE_LEGACY_OWNER_CONFIG_PATHS",
    ):
        monkeypatch.delenv(name, raising=False)


def _guard_config_source_reads(fixture_root: Path, monkeypatch) -> list[Path]:
    allowed_root = fixture_root.resolve()
    original_read_source = writer_inventory._read_source
    read_paths: list[Path] = []

    def guarded_read_source(path: Path, *, required: bool) -> bytes | None:
        resolved = Path(path).expanduser().resolve(strict=False)
        if not resolved.is_relative_to(allowed_root):
            raise AssertionError(
                "config source reader attempted a read outside its synthetic fixture"
            )
        read_paths.append(resolved)
        return original_read_source(path, required=required)

    monkeypatch.setattr(writer_inventory, "_read_source", guarded_read_source)
    return read_paths


def _run_quoted_container_config_setup(
    fixture_root: Path, monkeypatch
) -> tuple[list[writer_inventory.LegacyOwnerRecord], Path, list[Path]]:
    repo_root = fixture_root / "repo"
    repo_root.mkdir(parents=True)
    (repo_root / ".env.dev.local").write_bytes(QUOTED_CONTAINER_APP_LOCAL_SETTING)

    native_settings = fixture_root / "declared-native-input" / "app-local.md"
    native_settings.parent.mkdir()
    native_settings.write_bytes(EMPTY_NATIVE_APP_LOCAL_FRONTMATTER)
    monkeypatch.setattr(
        writer_inventory,
        "_native_app_local_settings_path",
        lambda native_settings=native_settings: (native_settings, False),
    )
    _clear_inventory_source_environment(monkeypatch)
    read_paths = _guard_config_source_reads(fixture_root, monkeypatch)

    owners, _ = writer_inventory._config_legacy_owner_sources(
        repo_root, active_channel="dev"
    )
    return owners, native_settings, read_paths


def test_config_sources_accept_quoted_container_app_local_setting(tmp_path, monkeypatch) -> None:
    owners, native_settings, read_paths = _run_quoted_container_config_setup(
        tmp_path, monkeypatch
    )

    assert owners == []
    assert native_settings.resolve() in read_paths


def test_quoted_container_config_source_fixture_is_independent_of_ambient_native_settings(
    tmp_path, monkeypatch
) -> None:
    for case_name in ("absent", "nonempty", "malformed"):
        case_root = tmp_path / case_name
        case_root.mkdir()
        ambient_native_settings = case_root / "ambient-native-app-local.md"
        if case_name == "nonempty":
            ambient_native_settings.write_bytes(
                _native_app_local_frontmatter(case_root / "ambient-vault")
            )
        elif case_name == "malformed":
            ambient_native_settings.write_bytes(MALFORMED_APP_LOCAL_FRONTMATTER)

        with monkeypatch.context() as case_monkeypatch:
            case_monkeypatch.setenv(
                "DESIGN_HANDOFF_APP_LOCAL_SETTINGS", str(ambient_native_settings)
            )
            selected_ambient_settings, required = (
                writer_inventory._native_app_local_settings_path()
            )
            assert selected_ambient_settings == ambient_native_settings.resolve()
            assert required

            owners, declared_native_settings, read_paths = (
                _run_quoted_container_config_setup(case_root, case_monkeypatch)
            )

        assert owners == []
        assert declared_native_settings.resolve() in read_paths
        assert ambient_native_settings.resolve() not in read_paths


def _inspect_payload(mounts, *, env=None):
    return [
        {
            "Id": CONTAINER_ID,
            "Config": {
                "Env": list(ENV if env is None else env),
                "Labels": {
                    "com.docker.compose.project": "pkm-dev",
                    "com.docker.compose.service": "api",
                },
            },
            "Mounts": [dict(mount) for mount in mounts],
        }
    ]


@pytest.fixture
def docker_stub(monkeypatch):
    """Drive `_docker_legacy_owner_sources` from a scripted sequence of mount orders."""

    state = {"orders": [], "calls": 0, "env": list(ENV)}

    def fake_run_checked(command, *, label, env=None):
        command = list(command)
        if command[:2] == ["docker", "ps"]:
            return f"{CONTAINER_ID}\n"
        if command[:2] == ["docker", "inspect"]:
            index = min(state["calls"], len(state["orders"]) - 1)
            state["calls"] += 1
            return json.dumps(
                _inspect_payload(state["orders"][index], env=state["env"])
            )
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(writer_inventory, "_run_checked", fake_run_checked)
    monkeypatch.setattr(writer_inventory, "_docker_copy_file", lambda *_args: None)
    return state


def test_docker_env_preserves_literal_hash_in_resolved_vault_root(docker_stub):
    """Docker inspect values are literal data, not dotenv source text."""

    vault_mount = {
        "Type": "bind",
        "Source": "/Volumes/Vault #1",
        "Destination": "/app/Vault #1",
        "RW": True,
    }
    docker_stub["orders"] = [[vault_mount]]
    docker_stub["env"] = ["PKM_ENVIRONMENT=dev", "VAULT_ROOT=/app/Vault #1"]

    owners, _ = writer_inventory._docker_legacy_owner_sources()

    assert [(owner.channel_id, owner.root, owner.source) for owner in owners] == [
        ("dev", "/Volumes/Vault #1", "docker_env")
    ]


def test_docker_legacy_owner_fingerprint_is_mount_order_invariant(docker_stub):
    """Reordered mounts describe the same host state and must hash identically."""

    reordered = [MOUNTS[2], MOUNTS[3], MOUNTS[0], MOUNTS[1]]
    docker_stub["orders"] = [MOUNTS, reordered]

    _, first = writer_inventory._docker_legacy_owner_sources()
    _, second = writer_inventory._docker_legacy_owner_sources()

    assert first == second


def test_docker_legacy_owner_fingerprint_detects_mount_change(docker_stub):
    """A real mount change must still move the fingerprint."""

    changed = [dict(mount) for mount in MOUNTS]
    changed[0]["Source"] = "/Users/someone-else"
    docker_stub["orders"] = [MOUNTS, changed]

    _, first = writer_inventory._docker_legacy_owner_sources()
    _, second = writer_inventory._docker_legacy_owner_sources()

    assert first != second

    docker_stub["calls"] = 0
    docker_stub["orders"] = [MOUNTS, MOUNTS[:-1]]

    _, full = writer_inventory._docker_legacy_owner_sources()
    _, dropped = writer_inventory._docker_legacy_owner_sources()

    assert full != dropped


@pytest.fixture
def stub_config_sources(monkeypatch):
    """Pin the config half of the snapshot so the docker half is what varies."""

    monkeypatch.setattr(
        writer_inventory,
        "_config_legacy_owner_sources",
        lambda repo_root, *, active_channel: ([], ["config:stub"]),
    )


def test_produce_legacy_owners_tolerates_mount_reordering(
    docker_stub, stub_config_sources, tmp_path
):
    """The production entrypoint must not report a race for reordered mounts."""

    docker_stub["orders"] = [MOUNTS, [MOUNTS[3], MOUNTS[1], MOUNTS[2], MOUNTS[0]]]
    output = tmp_path / "legacy-owners.json"

    writer_inventory.produce_legacy_owners(
        repo_root=Path.cwd(), active_channel="dev", output=output
    )

    # Real-path assertion: the production call site wrote its inventory receipt,
    # rather than the helper merely returning a stable value in isolation.
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["schema"] == writer_inventory.LEGACY_OWNER_INVENTORY_SCHEMA
    assert payload["inventory_complete"] is True
    assert payload["source_probe_count"] == 2
    assert docker_stub["calls"] == 2


def test_produce_legacy_owners_still_detects_real_race(
    docker_stub, stub_config_sources, tmp_path
):
    """A genuine change between the two probes must still fail closed."""

    raced = [dict(mount) for mount in MOUNTS]
    raced[1]["Source"] = "/Volumes/OtherDisk"
    docker_stub["orders"] = [MOUNTS, raced]
    output = tmp_path / "legacy-owners.json"

    with pytest.raises(InventoryError, match="incomplete or racing"):
        writer_inventory.produce_legacy_owners(
            repo_root=Path.cwd(), active_channel="dev", output=output
        )

    assert not output.exists()


def test_established_ledger_enriches_owner_receipt_with_binding_ids(
    tmp_path, monkeypatch
):
    """An established host ledger supplies exact IDs for remount admission."""

    vault = tmp_path / "vault"
    vault.mkdir()
    ownership = tmp_path / "ownership"
    ownership.mkdir()
    record = writer_inventory.LegacyOwnerRecord(
        "dev", str(vault), source="config_env"
    )
    monkeypatch.setattr(
        writer_inventory,
        "_docker_legacy_owner_sources",
        lambda: ([record], ["docker:stable"]),
    )
    monkeypatch.setattr(
        writer_inventory,
        "_config_legacy_owner_sources",
        lambda repo_root, *, active_channel: ([], ["config:stable"]),
    )
    monkeypatch.setenv("INSTANCE_OWNERSHIP_HOST_STATE_DIR", str(ownership))

    from app.instance.ownership_ledger import LegacyOwner, OwnershipLedger
    from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY

    ledger = OwnershipLedger(ownership)
    ledger.bootstrap_legacy_owners(
        [
            LegacyOwner(
                "dev",
                "binding-established",
                vault,
                *writer_inventory._owner_identity_material(
                    vault, domain="dev", source="config_env"
                ),
            )
        ],
        inventory_complete=True,
        writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )

    snapshot = writer_inventory._legacy_owner_snapshot(
        Path.cwd(), active_channel="dev"
    )

    assert snapshot["owners"] == [
        {
            "channel_id": "dev",
            "root": str(vault.resolve()),
            "vault_binding_id": "binding-established",
        }
    ]
    assert snapshot["source_evidence"]["owners"] == snapshot["owners"]
    assert snapshot["source_evidence"]["owner_identities"][0][
        "vault_binding_id"
    ] == "binding-established"


def test_pending_mvr05_inventory_captures_retired_root_identity(
    tmp_path, monkeypatch
):
    """The fenced producer receipt binds the identity of retired roots too."""
    active_root = tmp_path / "active-vault"
    retired_root = tmp_path / "retired-vault"
    active_root.mkdir()
    retired_root.mkdir()
    ownership = tmp_path / "ownership"
    ownership.mkdir()
    monkeypatch.setattr(
        writer_inventory,
        "_docker_legacy_owner_sources",
        lambda: ([], ["docker:empty"]),
    )
    monkeypatch.setattr(
        writer_inventory,
        "_config_legacy_owner_sources",
        lambda repo_root, *, active_channel: ([], ["config:stable"]),
    )
    monkeypatch.setenv("INSTANCE_OWNERSHIP_HOST_STATE_DIR", str(ownership))

    from app.instance.ownership_ledger import (
        LEGACY_LEDGER_SCHEMA,
        ROTATION_SCHEMA,
        OwnershipLedger,
    )
    from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY

    ledger = OwnershipLedger(ownership)
    for binding_id, root in (
        ("binding-active", active_root),
        ("binding-retired", retired_root),
    ):
        ledger.reserve(
            channel_id="dev",
            vault_binding_id=binding_id,
            root=root,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        ledger.activate(binding_id, _capability=STORAGE_MUTATION_CAPABILITY)
    ledger.release_to_tombstone(
        "binding-retired", _capability=STORAGE_MUTATION_CAPABILITY
    )
    legacy_payload = json.loads(ledger.path.read_text(encoding="utf-8"))
    legacy_payload["schema"] = LEGACY_LEDGER_SCHEMA
    rotation_journal = {
        "schema": ROTATION_SCHEMA,
        "key": json.loads(ledger.key_path.read_text(encoding="utf-8")),
        "ledger": legacy_payload,
    }
    ledger.rotation_path.write_text(json.dumps(rotation_journal) + "\n", encoding="utf-8")
    ledger.rotation_path.chmod(0o600)

    snapshot = writer_inventory._legacy_owner_snapshot(
        Path.cwd(), active_channel="dev"
    )
    identity, ancestors, legacy_ancestors = writer_inventory._owner_identity_material(
        retired_root, domain="dev", source="test"
    )

    assert snapshot["source_evidence"]["retired_owner_identities"] == [
        {
            "channel_id": "dev",
            "vault_binding_id": "binding-retired",
            "root": str(retired_root.resolve()),
            "identity": identity,
            "ancestor_identities": sorted(ancestors),
            "legacy_ancestor_identities": list(legacy_ancestors),
        }
    ]
    assert snapshot["source_digest"] == hashlib.sha256(
        json.dumps(
            snapshot["source_evidence"], sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def test_pending_mvr05_inventory_rejects_missing_retired_root(tmp_path, monkeypatch):
    active_root = tmp_path / "active-vault"
    retired_root = tmp_path / "retired-vault"
    active_root.mkdir()
    retired_root.mkdir()
    ownership = tmp_path / "ownership"
    ownership.mkdir()
    monkeypatch.setattr(
        writer_inventory,
        "_docker_legacy_owner_sources",
        lambda: ([], ["docker:empty"]),
    )
    monkeypatch.setattr(
        writer_inventory,
        "_config_legacy_owner_sources",
        lambda repo_root, *, active_channel: ([], ["config:stable"]),
    )
    monkeypatch.setenv("INSTANCE_OWNERSHIP_HOST_STATE_DIR", str(ownership))

    from app.instance.ownership_ledger import LEGACY_LEDGER_SCHEMA, OwnershipLedger
    from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY

    ledger = OwnershipLedger(ownership)
    for binding_id, root in (
        ("binding-active", active_root),
        ("binding-retired", retired_root),
    ):
        ledger.reserve(
            channel_id="dev",
            vault_binding_id=binding_id,
            root=root,
            _capability=STORAGE_MUTATION_CAPABILITY,
        )
        ledger.activate(binding_id, _capability=STORAGE_MUTATION_CAPABILITY)
    ledger.release_to_tombstone(
        "binding-retired", _capability=STORAGE_MUTATION_CAPABILITY
    )
    legacy_payload = json.loads(ledger.path.read_text(encoding="utf-8"))
    legacy_payload["schema"] = LEGACY_LEDGER_SCHEMA
    ledger.path.write_text(json.dumps(legacy_payload) + "\n", encoding="utf-8")
    ledger.path.chmod(0o600)
    retired_root.rmdir()
    ledger_before = ledger.path.read_bytes()

    with pytest.raises(InventoryError, match="legacy owner root is missing or invalid"):
        writer_inventory._legacy_owner_snapshot(Path.cwd(), active_channel="dev")

    assert ledger.path.read_bytes() == ledger_before


def test_legacy_bootstrap_without_established_ledger_does_not_mint_binding_id(
    tmp_path, monkeypatch
):
    """A fresh legacy host remains a binding-less bootstrap candidate."""

    vault = tmp_path / "vault"
    vault.mkdir()
    record = writer_inventory.LegacyOwnerRecord(
        "dev", str(vault), source="config_env"
    )
    monkeypatch.setattr(
        writer_inventory,
        "_docker_legacy_owner_sources",
        lambda: ([record], ["docker:stable"]),
    )
    monkeypatch.setattr(
        writer_inventory,
        "_config_legacy_owner_sources",
        lambda repo_root, *, active_channel: ([], ["config:stable"]),
    )
    monkeypatch.setenv("INSTANCE_OWNERSHIP_HOST_STATE_DIR", str(tmp_path / "fresh"))

    snapshot = writer_inventory._legacy_owner_snapshot(
        Path.cwd(), active_channel="dev"
    )

    assert snapshot["owners"] == [
        {"channel_id": "dev", "root": str(vault.resolve())}
    ]


def test_direct_cli_established_ledger_works_for_produce_and_validate(tmp_path):
    """The deployment wrapper's direct helper path must load app imports."""

    vault = tmp_path / "vault"
    vault.mkdir()
    ownership = tmp_path / "ownership"
    ownership.mkdir()
    docker_bin = tmp_path / "bin"
    docker_bin.mkdir()
    container_id = "b" * 64
    (docker_bin / "docker").write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  ps) printf '%s\\n' '" + container_id + "' ;;\n"
        "  inspect) printf '%s\\n' '"
        + json.dumps(
            [
                {
                    "Id": container_id,
                    "Config": {
                        "Env": [
                            "PKM_ENVIRONMENT=dev",
                            "VAULT_ROOT=/app/vault",
                        ],
                        "Labels": {
                            "com.docker.compose.project": "pkm-dev",
                            "com.docker.compose.service": "api",
                        },
                    },
                    "Mounts": [
                        {
                            "Type": "bind",
                            "Source": str(vault),
                            "Destination": "/app/vault",
                            "RW": True,
                        }
                    ],
                }
            ]
        ).replace("'", "'\\''")
        + "' ;;\n"
        "  cp) printf '%s\\n' 'no such file' >&2; exit 1 ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    (docker_bin / "docker").chmod(0o755)

    from app.instance.ownership_ledger import (
        LEGACY_LEDGER_SCHEMA,
        LegacyOwner,
        OwnershipLedger,
    )
    from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY

    ledger = OwnershipLedger(ownership)
    ledger.bootstrap_legacy_owners(
        [
            LegacyOwner(
                "dev",
                "binding-direct-cli",
                vault,
                *writer_inventory._owner_identity_material(
                    vault, domain="dev", source="docker_env"
                ),
            )
        ],
        inventory_complete=True,
        writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    legacy_payload = json.loads(ledger.path.read_text(encoding="utf-8"))
    legacy_payload["schema"] = LEGACY_LEDGER_SCHEMA
    ledger.path.write_text(json.dumps(legacy_payload) + "\n", encoding="utf-8")

    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment.update(
        {
            "PATH": f"{docker_bin}{os.pathsep}{environment['PATH']}",
            "HOME": str(tmp_path),
            "XDG_DATA_HOME": str(tmp_path / "xdg"),
            "INSTANCE_OWNERSHIP_HOST_STATE_DIR": str(ownership),
        }
    )
    script = str(Path(writer_inventory.__file__).resolve())
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    inventory = tmp_path / "legacy-owners.json"
    produced = subprocess.run(
        [
            sys.executable,
            script,
            "produce-legacy-owners",
            "--repo-root",
            str(repo_root),
            "--active-channel",
            "dev",
            "--output",
            str(inventory),
            "--host-global-root",
            str(ownership),
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert produced.returncode == 0, produced.stderr
    assert json.loads(inventory.read_text(encoding="utf-8"))["owners"] == [
        {
            "channel_id": "dev",
            "root": str(vault.resolve()),
            "vault_binding_id": "binding-direct-cli",
        }
    ]

    validated = tmp_path / "validated-owners.json"
    validation = subprocess.run(
        [
            sys.executable,
            script,
            "validate-legacy-owners",
            "--repo-root",
            str(repo_root),
            "--active-channel",
            "dev",
            "--inventory",
            str(inventory),
            "--output",
            str(validated),
            "--host-global-root",
            str(ownership),
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert validation.returncode == 0, validation.stderr
    assert json.loads(validated.read_text(encoding="utf-8"))["owners"] == json.loads(
        inventory.read_text(encoding="utf-8")
    )["owners"]


def test_root_inventory_uses_runtime_identity_for_established_ledger(
    tmp_path, monkeypatch, request: pytest.FixtureRequest
):
    """Exercise dispatch and, when root, the actual supervisor-to-runtime drop."""

    from app.instance.ownership_ledger import LegacyOwner, OwnershipLedger
    from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY

    actual_root = os.geteuid() == 0
    runtime_uid = 65534 if actual_root else os.getuid()
    runtime_gid = 65534 if actual_root else os.getgid()
    test_root = runtime_reachable_test_root(tmp_path, request)
    vault = test_root / "vault"
    vault.mkdir()
    ownership = test_root / "ownership"
    ownership.mkdir(mode=0o700)
    identity = writer_inventory._owner_identity_material(
        vault, domain="dev", source="docker_env"
    )
    ledger = OwnershipLedger(ownership)
    ledger.bootstrap_legacy_owners(
        [LegacyOwner("dev", "binding-runtime-owner", vault, *identity)],
        inventory_complete=True,
        writers_drained=True,
        _capability=STORAGE_MUTATION_CAPABILITY,
    )
    with pytest.raises(RuntimeError, match="key_commit"):
        ledger.rotate_key(
            precondition=lambda *_args: None,
            crash_after="key_commit",
            _capability=STORAGE_MUTATION_CAPABILITY,
    )
    assert ledger.rotation_path.is_file()

    if actual_root:
        for path in ownership.iterdir():
            os.chown(path, runtime_uid, runtime_gid)
        os.chown(ownership, runtime_uid, runtime_gid)

    monkeypatch.setenv("INSTANCE_OWNERSHIP_HOST_STATE_DIR", str(ownership))
    monkeypatch.setenv("LOCAL_UID", str(runtime_uid))
    monkeypatch.setenv("LOCAL_GID", str(runtime_gid))
    if not actual_root:
        # Exercise the root dispatch branch while this process keeps its real
        # UID; the privileged keyword arguments are captured below.
        monkeypatch.setattr(writer_inventory, "_effective_uid", lambda: 0)
        monkeypatch.setattr(writer_inventory, "_effective_gid", lambda: 0)
    real_run = subprocess.run
    handoff = {}

    def run_as_runtime(command, *args, **kwargs):
        if command and str(command[-1]) == "_ownership-ledger-runtime":
            handoff.update(kwargs)
            if not actual_root:
                # Unprivileged runners cannot call setgroups, even with an
                # empty list. The separate root run below preserves the real
                # identity transition and all kwargs.
                kwargs.pop("user")
                kwargs.pop("group")
                kwargs.pop("extra_groups")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(writer_inventory.subprocess, "run", run_as_runtime)
    response = writer_inventory._run_ownership_ledger_as_runtime(
        {
            "operation": "enrich",
            "ownership_root": str(ownership),
            "owners": [{"channel_id": "dev", "root": str(vault.resolve())}],
            "owner_identities": [
                {
                    "channel_id": "dev",
                    "root": str(vault.resolve()),
                    "identity": identity[0],
                    "ancestor_identities": sorted(identity[1]),
                    "legacy_ancestor_identities": list(identity[2]),
                }
            ],
        }
    )

    assert handoff["user"] == runtime_uid
    assert handoff["group"] == runtime_gid
    assert handoff["extra_groups"] == []
    assert response["owners"] == [
        {
            "channel_id": "dev",
            "root": str(vault.resolve()),
            "vault_binding_id": "binding-runtime-owner",
        }
    ]
    assert not ledger.rotation_path.exists()
    for path in (ledger.path, ledger.key_path, ledger.lock_path):
        metadata = path.stat()
        assert metadata.st_uid == runtime_uid
        assert metadata.st_gid == runtime_gid
        assert metadata.st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("runtime_uid", "runtime_gid"),
    (("4294967295", "1001"), ("1000", "4294967296")),
)
def test_inventory_rejects_out_of_range_runtime_identity(
    monkeypatch, runtime_uid: str, runtime_gid: str
) -> None:
    monkeypatch.setenv("LOCAL_UID", runtime_uid)
    monkeypatch.setenv("LOCAL_GID", runtime_gid)
    monkeypatch.setattr(writer_inventory, "_effective_uid", lambda: 0)
    monkeypatch.setattr(writer_inventory, "_effective_gid", lambda: 0)

    with pytest.raises(InventoryError, match="runtime identity is out of range"):
        writer_inventory._ownership_state_runtime_identity()


# --- Issue #4434: macOS ps row parsing --------------------------------------

LSTART = "Thu Jul 30 16:59:37 2026"


def _ps_row(command, pid=98262, ppid=98128, pgid=98262):
    return f"{pid} {ppid} {pgid} {LSTART} {command}"


def test_parse_macos_ps_row_accepts_unbalanced_quotes():
    """An ordinary command line with an odd apostrophe count must still parse.

    This is the exact shape that aborted a real deploy: one agent process whose
    natural-language prompt contained three apostrophes.
    """

    command = "claude --flag You are the hub coordinator. Don't stop; it's fine"
    record = writer_inventory._parse_macos_ps_row(_ps_row(command))

    assert record.pid == 98262
    assert record.argv[0] == "claude"
    assert record.argv == tuple(command.split())


def test_parse_macos_ps_row_preserves_literal_quotes():
    """Quote characters are argument content here, not syntax to be consumed."""

    command = "python -c print('hi') \"double\""
    record = writer_inventory._parse_macos_ps_row(_ps_row(command))

    assert "print('hi')" in record.argv
    assert '"double"' in record.argv


def test_enumerate_macos_survives_quoted_command_row(monkeypatch):
    """One quoted row must not abort the whole native inventory."""

    rows = [
        _ps_row("/sbin/launchd", pid=1, ppid=0, pgid=1),
        _ps_row("claude --flag it's a prompt", pid=98262),
        _ps_row("python -m app.cli watcher run", pid=4242, ppid=1, pgid=4242),
    ]

    def fake_run_checked(command, *, label, env=None):
        assert list(command)[:1] == ["ps"]
        return "\n".join(rows) + "\n"

    monkeypatch.setattr(writer_inventory, "_run_checked", fake_run_checked)

    records = writer_inventory._enumerate_macos()

    assert [record.pid for record in records] == [1, 98262, 4242]


def test_native_role_classifies_known_writers():
    """Whitespace splitting must not lose any writer shape the guard detects."""

    cases = {
        ("python", "-m", "app.cli", "watcher", "run"): "watcher",
        ("python3", "-m", "app.cli", "heimdal", "capture-watch"): "heimdal-capture-watch",
        ("python", "-m", "app.cli.outbox_worker"): "outbox-worker",
        ("python", "-m", "app.future_writer"): "app-python-module",
        ("python", "-m", "uvicorn", "app.api.app:app"): "uvicorn",
        ("python", "-m", "celery", "worker"): "celery",
        ("/usr/bin/uvicorn", "app.api.app:app"): "uvicorn",
        ("/bin/bash", "scripts/deploy_channel.sh", "deploy"): "deploy_channel",
    }
    for argv, expected in cases.items():
        assert writer_inventory._native_role(argv) == expected, argv

    assert writer_inventory._native_role(("claude", "--flag", "it's")) is None


@pytest.mark.parametrize(
    "row",
    [
        "not a ps row at all",
        f"98262 98128 98262 {LSTART}",
        f"0 1 1 {LSTART} /sbin/launchd",
        "98262 98128 98262 Thu Jul 30 16:59:37 /sbin/launchd",
    ],
)
def test_parse_macos_ps_row_still_rejects_malformed_rows(row):
    """Structurally malformed rows must keep failing closed."""

    with pytest.raises(InventoryError):
        writer_inventory._parse_macos_ps_row(row)


# --- Issue #4538: a running deployment must not observe its own subshells ---

CONTROLLER_PID = 900
CONTROLLER_PGID = 900
CONTROLLER_TOKEN = "linux:" + "a" * 64


def _controller_record(argv=("deploy_channel.sh",)):
    return writer_inventory.ProcessRecord(
        pid=CONTROLLER_PID,
        ppid=1,
        pgid=CONTROLLER_PGID,
        start_token=CONTROLLER_TOKEN,
        argv=argv,
    )


def test_controller_subshell_is_not_a_native_writer(monkeypatch):
    """A forked child of the controller that shares the controller's argv (the
    shape of `deploy_channel_compose()`'s `( ... )` subshell) and process group
    must not be reported as a native writer, even though it is not the
    controller pid itself.
    """

    fork = writer_inventory.ProcessRecord(
        pid=CONTROLLER_PID + 1,
        ppid=CONTROLLER_PID,
        pgid=CONTROLLER_PGID,
        start_token="linux:" + "b" * 64,
        argv=("/bin/bash", "scripts/deploy_channel.sh", "deploy"),
    )
    monkeypatch.setattr(
        writer_inventory, "_native_processes", lambda *, linux_boot_id=None: [fork]
    )

    writers = writer_inventory._native_writers(
        controller_pid=CONTROLLER_PID,
        controller_start_token=CONTROLLER_TOKEN,
        controller_pgid=CONTROLLER_PGID,
        linux_boot_id=None,
    )

    assert writers == []


def test_foreign_deployment_is_still_detected(monkeypatch):
    """A `deploy_channel` process outside the controller's process tree (its
    own, distinct process group) must still be reported as a live writer.
    """

    foreign = writer_inventory.ProcessRecord(
        pid=7777,
        ppid=1,
        pgid=7777,
        start_token="linux:" + "c" * 64,
        argv=("/bin/bash", "scripts/deploy_channel.sh", "deploy"),
    )
    monkeypatch.setattr(
        writer_inventory, "_native_processes", lambda *, linux_boot_id=None: [foreign]
    )

    writers = writer_inventory._native_writers(
        controller_pid=CONTROLLER_PID,
        controller_start_token=CONTROLLER_TOKEN,
        controller_pgid=CONTROLLER_PGID,
        linux_boot_id=None,
    )

    assert writers == [
        {
            "domain": "native",
            "role": "deploy_channel",
            "pid": 7777,
            "start_token": "linux:" + "c" * 64,
        }
    ]


def test_non_launcher_writer_sharing_controller_process_group_is_still_detected(
    monkeypatch,
):
    """The process-group exclusion is scoped to launcher roles only. A
    non-launcher native writer (watcher, worker, uvicorn, celery, heimdal
    capture-watch) that happens to share the controller's process group must
    still be reported -- the exclusion must not widen to any process merely
    because it matches a writer role.
    """

    same_group_uvicorn = writer_inventory.ProcessRecord(
        pid=CONTROLLER_PID + 2,
        ppid=CONTROLLER_PID,
        pgid=CONTROLLER_PGID,
        start_token="linux:" + "e" * 64,
        argv=("uvicorn", "app.api.app:app"),
    )
    monkeypatch.setattr(
        writer_inventory,
        "_native_processes",
        lambda *, linux_boot_id=None: [same_group_uvicorn],
    )

    writers = writer_inventory._native_writers(
        controller_pid=CONTROLLER_PID,
        controller_start_token=CONTROLLER_TOKEN,
        controller_pgid=CONTROLLER_PGID,
        linux_boot_id=None,
    )

    assert writers == [
        {
            "domain": "native",
            "role": "uvicorn",
            "pid": CONTROLLER_PID + 2,
            "start_token": "linux:" + "e" * 64,
        }
    ]


@pytest.fixture
def _proof_stubs(monkeypatch):
    """Stub the platform-specific probes `prove_quiescent` -> `_snapshot` calls."""

    monkeypatch.setattr(writer_inventory, "_read_linux_boot_id", lambda: "boot-fixture")
    monkeypatch.setattr(
        writer_inventory,
        "_record_for_pid",
        lambda pid, *, linux_boot_id=None: _controller_record(),
    )
    monkeypatch.setattr(writer_inventory, "_docker_writers", lambda: [])
    monkeypatch.setattr(writer_inventory, "controller_namespace_digest", lambda pid: "a" * 64)


def test_prove_quiescent_ignores_own_process_tree(monkeypatch, tmp_path, _proof_stubs):
    """`prove_quiescent` must produce a proof when the only matching native
    processes belong to the controller's own tree.
    """

    fork = writer_inventory.ProcessRecord(
        pid=CONTROLLER_PID + 1,
        ppid=CONTROLLER_PID,
        pgid=CONTROLLER_PGID,
        start_token="linux:" + "b" * 64,
        argv=("/bin/bash", "scripts/deploy_channel.sh", "deploy"),
    )
    monkeypatch.setattr(
        writer_inventory,
        "_native_processes",
        lambda *, linux_boot_id=None: [_controller_record(), fork],
    )
    output = tmp_path / "inventory.json"

    writer_inventory.prove_quiescent(
        controller_pid=CONTROLLER_PID,
        controller_start_token=CONTROLLER_TOKEN,
        output=output,
    )

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["inventory_complete"] is True
    assert payload["domains"] == {"dev": [], "native": [], "prod": [], "test": []}


def test_prove_quiescent_still_detects_native_writers(monkeypatch, tmp_path, _proof_stubs):
    """`prove_quiescent` must still fail closed when a non-launcher native
    writer is running in a foreign process group.
    """

    foreign_writer = writer_inventory.ProcessRecord(
        pid=555,
        ppid=1,
        pgid=555,
        start_token="linux:" + "d" * 64,
        argv=("uvicorn", "app.api.app:app"),
    )
    monkeypatch.setattr(
        writer_inventory,
        "_native_processes",
        lambda *, linux_boot_id=None: [_controller_record(), foreign_writer],
    )
    output = tmp_path / "inventory.json"

    with pytest.raises(InventoryError, match="live or racing"):
        writer_inventory.prove_quiescent(
            controller_pid=CONTROLLER_PID,
            controller_start_token=CONTROLLER_TOKEN,
            output=output,
        )

    assert not output.exists()


def test_prove_quiescent_is_deterministic_across_probes(monkeypatch, tmp_path, _proof_stubs):
    """Repeated `prove_quiescent` invocations on identical host state must
    return the same verdict.
    """

    fork = writer_inventory.ProcessRecord(
        pid=CONTROLLER_PID + 1,
        ppid=CONTROLLER_PID,
        pgid=CONTROLLER_PGID,
        start_token="linux:" + "b" * 64,
        argv=("/bin/bash", "scripts/deploy_channel.sh", "deploy"),
    )
    monkeypatch.setattr(
        writer_inventory,
        "_native_processes",
        lambda *, linux_boot_id=None: [_controller_record(), fork],
    )
    first_output = tmp_path / "inventory-1.json"
    second_output = tmp_path / "inventory-2.json"

    writer_inventory.prove_quiescent(
        controller_pid=CONTROLLER_PID,
        controller_start_token=CONTROLLER_TOKEN,
        output=first_output,
    )
    writer_inventory.prove_quiescent(
        controller_pid=CONTROLLER_PID,
        controller_start_token=CONTROLLER_TOKEN,
        output=second_output,
    )

    first_payload = json.loads(first_output.read_text(encoding="utf-8"))
    second_payload = json.loads(second_output.read_text(encoding="utf-8"))
    assert first_payload["snapshot_digests"] == second_payload["snapshot_digests"]
    assert first_payload["domains"] == second_payload["domains"]


# --- Issue #4518: refusals name domain, source, and a redacted root identity -

MALFORMED_APP_LOCAL_FRONTMATTER = b"---\nnot a mapping line\n---\n"


def test_inventory_errors_name_domain_and_source():
    """Every `InventoryError` this module raises must name which domain and
    which of the four owner sources produced the offending record, so a real
    refusal is diagnosable from the message alone.
    """

    with pytest.raises(InventoryError) as excinfo:
        writer_inventory._parse_app_local_roots(
            MALFORMED_APP_LOCAL_FRONTMATTER, domain="dev", source="config_app_local"
        )

    message = str(excinfo.value)
    assert "domain=dev" in message
    assert "source=config_app_local" in message


def test_native_app_local_config_reader_retains_validation_and_owner_detection(
    tmp_path, monkeypatch
):
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    native_settings = tmp_path / "synthetic-native-input" / "app-local.md"
    native_settings.parent.mkdir()
    native_vault = tmp_path / "synthetic-native-vault"
    native_vault.mkdir()
    native_settings.write_bytes(_native_app_local_frontmatter(native_vault))

    monkeypatch.setattr(
        writer_inventory,
        "_native_app_local_settings_path",
        lambda: (native_settings, False),
    )
    _clear_inventory_source_environment(monkeypatch)
    read_paths = _guard_config_source_reads(tmp_path, monkeypatch)

    owners, _ = writer_inventory._config_legacy_owner_sources(
        repo_root, active_channel="dev"
    )
    assert [(owner.channel_id, owner.root, owner.source) for owner in owners] == [
        ("native", str(native_vault), "native_app_local")
    ]
    assert native_settings.resolve() in read_paths

    native_settings.write_bytes(MALFORMED_APP_LOCAL_FRONTMATTER)
    with pytest.raises(InventoryError) as excinfo:
        writer_inventory._config_legacy_owner_sources(
            repo_root, active_channel="dev"
        )

    message = str(excinfo.value)
    assert "domain=native" in message
    assert "source=native_app_local" in message
    assert str(native_settings) not in message
    assert str(native_vault) not in message
    assert native_settings.resolve() in read_paths


def test_missing_and_non_directory_roots_are_distinguishable(tmp_path):
    """A vanished root and a root that exists but is not a directory must
    raise distinguishable reasons, not the same bare message.
    """

    vanished = tmp_path / "does-not-exist"
    not_a_directory = tmp_path / "a-file"
    not_a_directory.write_text("not a directory", encoding="utf-8")

    with pytest.raises(InventoryError) as vanished_excinfo:
        writer_inventory._owner_identity_material(vanished, domain="dev", source="config_env")

    with pytest.raises(InventoryError) as file_excinfo:
        writer_inventory._owner_identity_material(
            not_a_directory, domain="dev", source="config_env"
        )

    vanished_message = str(vanished_excinfo.value)
    file_message = str(file_excinfo.value)
    assert vanished_message != file_message
    assert "reason=vanished" in vanished_message
    assert "reason=not-a-directory" in file_message
    for message in (vanished_message, file_message):
        assert "domain=dev" in message
        assert "source=config_env" in message


def test_collision_error_names_both_domains(tmp_path):
    """A cross-domain collision (two channels claiming the same host root, the
    ADR-0055-adjacent shape this module refuses) must name both domains and a
    redacted identifier for the shared root.
    """

    shared_root = tmp_path / "shared-vault"
    shared_root.mkdir()
    records = [
        writer_inventory.LegacyOwnerRecord("dev", str(shared_root), source="config_env"),
        writer_inventory.LegacyOwnerRecord("prod", str(shared_root), source="config_env"),
    ]

    with pytest.raises(InventoryError, match="collide across domains") as excinfo:
        writer_inventory._normalize_legacy_owners(records)

    message = str(excinfo.value)
    assert "domain_a=dev" in message
    assert "domain_b=prod" in message
    assert "id=inode:" in message
    assert str(shared_root) not in message


def test_nested_roots_collide_across_domains(tmp_path):
    parent_root = tmp_path / "parent-vault"
    child_root = parent_root / "child-vault"
    child_root.mkdir(parents=True)
    records = [
        writer_inventory.LegacyOwnerRecord("dev", str(child_root), source="config_env"),
        writer_inventory.LegacyOwnerRecord("prod", str(parent_root), source="config_env"),
    ]

    with pytest.raises(InventoryError, match="collide across domains") as excinfo:
        writer_inventory._normalize_legacy_owners(records)

    message = str(excinfo.value)
    assert "domain_a=dev" in message
    assert "domain_b=prod" in message
    assert str(parent_root) not in message
    assert str(child_root) not in message


def test_inventory_errors_never_emit_raw_paths(tmp_path):
    """No emitted error, log line, or receipt may contain a raw host path,
    vault name, or operator name. This asserts against the strings the
    deploy path actually raises, not a redaction helper's return value.
    """

    vanished = tmp_path / "operator-name" / "does-not-exist"

    with pytest.raises(InventoryError) as excinfo:
        writer_inventory._owner_identity_material(vanished, domain="dev", source="config_env")

    message = str(excinfo.value)
    assert str(vanished) not in message
    assert str(tmp_path) not in message
    assert "operator-name" not in message

    with pytest.raises(InventoryError) as parse_excinfo:
        writer_inventory._parse_app_local_roots(
            MALFORMED_APP_LOCAL_FRONTMATTER, domain="dev", source="native_app_local"
        )

    assert "not a mapping line" not in str(parse_excinfo.value)
