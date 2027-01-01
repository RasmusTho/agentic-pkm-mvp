"""Native deployment keeps YouTube bindings on dedicated consumer handles."""

from __future__ import annotations

import os

import pytest

from app.ops.bws_secret_reader import BwsItemAbsent
from app.ops.host_secret_contract import DATABASE_CONSUMERS, youtube_runtime_consumers
from app.ops.host_secret_controller import HostSecretController, TerminalEvidence
from app.ops.postgres_deploy import DeployPlan, DeployReceipt, host_deploy_image_binding, vm_selected_values
from app.ops.postgres_deploy_linux import LinuxEffects, PostgresDeployError, _compose_env_value


@pytest.fixture(autouse=True)
def _isolate_native_deploy_environment(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


class _Reader:
    def __init__(self) -> None:
        self.lookups: list[tuple[str, str]] = []

    def lookup(self, project: str, identity: str) -> str:
        self.lookups.append((project, identity))
        if identity.endswith("/postgres.password"):
            return "fixture-postgres-password"
        if identity == "shared/youtube.oauth-client-id":
            return "fixture-client-id"
        if identity == "shared/youtube.oauth-client-secret":
            return "fixture-client-secret"
        if identity.endswith("/youtube.token-store-key"):
            return "0" * 64
        raise BwsItemAbsent()


@pytest.mark.parametrize("channel", ["dev", "test", "prod"])
def test_youtube_runtime_delivery_preserves_native_consumer_boundary(channel: str) -> None:
    revision = "a" * 40
    consumers = (
        *DATABASE_CONSUMERS,
        "heimdal-api-ingress",
        *youtube_runtime_consumers(channel),
    )
    plan = DeployPlan(
        channel,
        revision,
        tuple(DATABASE_CONSUMERS.values()),
        consumers,
        False,
    )
    reader = _Reader()
    values = vm_selected_values(plan, reader)

    assert values["postgres-api"] == {"postgres.password": "fixture-postgres-password"}
    assert values["youtube-runtime-api"] == {
        "youtube.oauth-client-id": "fixture-client-id",
        "youtube.oauth-client-secret": "fixture-client-secret",
        "youtube.token-store-key": "0" * 64,
    }
    assert values["youtube-runtime-watcher"] == values["youtube-runtime-api"]
    assert "youtube-runtime-worker" not in values
    assert all("youtube." not in value for value in values["postgres-api"])
    assert {project for project, _ in reader.lookups} == {"prod" if channel == "prod" else "non-prod"}
    assert {identity for _, identity in reader.lookups if "/youtube." in identity} == {
        "shared/youtube.oauth-client-id",
        "shared/youtube.oauth-client-secret",
        f"{channel}/youtube.token-store-key",
    }


def test_test_recovery_v2_marker_accepts_legacy_candidate_upgrade(tmp_path) -> None:
    from uuid import uuid4

    from app.ops import postgres_deploy_host as host
    from app.ops.host_secret_controller import HostSecretController
    from app.ops.postgres_deploy import AuthorityCutover, TestRecoveryRequest

    controller = HostSecretController(tmp_path / "controller")
    controller.directory.mkdir(parents=True, mode=0o700)
    failed_operation_id = str(uuid4())
    failed_successor_operation_id = str(uuid4())
    next_operation_id = str(uuid4())
    digest = "sha256:" + "4" * 64
    old_plan = DeployPlan(
        "test", "d" * 40, tuple(DATABASE_CONSUMERS.values()),
        (*DATABASE_CONSUMERS, "heimdal-api-ingress"), False, digest, True,
    )
    current_plan = DeployPlan(
        "test", old_plan.revision, old_plan.services,
        (*old_plan.consumers, *youtube_runtime_consumers("test")),
        old_plan.ack_forward_only, old_plan.image_digest, old_plan.automatic,
    )
    authority = AuthorityCutover(
        "test-binding", "/srv/ygg/test-vault", "/srv/ygg/test-state",
    )
    source_request = TestRecoveryRequest(failed_operation_id, old_plan, authority)
    host._write_test_recovery_marker(
        controller, source_request, "ready", failed_successor_operation_id,
    )
    host._write_test_recovery_repair_marker(
        controller, source_request,
        failed_successor_operation_id=failed_successor_operation_id,
        candidate_plan=old_plan, next_operation_id=next_operation_id,
        instance_state_reconstructed=False,
    )
    host._write_test_recovery_repair_marker(
        controller, source_request,
        failed_successor_operation_id=failed_successor_operation_id,
        candidate_plan=current_plan, next_operation_id=next_operation_id,
        instance_state_reconstructed=True,
    )
    marker = host._read_test_recovery_marker(
        controller,
        TestRecoveryRequest(failed_operation_id, current_plan, authority),
    )
    assert marker is not None and marker["instance_state_reconstructed"] is True
    assert marker["repair"]["candidate_plan_object"] == current_plan


@pytest.mark.parametrize("channel", ["unknown", "production", ""])
def test_youtube_native_grants_reject_unknown_channels(channel: str) -> None:
    assert youtube_runtime_consumers(channel) == ()


@pytest.mark.parametrize("value", ["client$interpolated", "client'quoted", 'client"quoted', "client\\escaped", "client#comment", "client\nline"])
def test_youtube_compose_env_serialization_rejects_interpolation_and_quote_sentinels(value: str) -> None:
    with pytest.raises(PostgresDeployError):
        _compose_env_value(value)


def test_new_nonproduction_native_plan_requires_youtube_consumer_parity(tmp_path) -> None:
    from types import SimpleNamespace
    from uuid import uuid4

    cfg = SimpleNamespace(channel="dev", root=tmp_path)
    effects = LinuxEffects(cfg)
    effects.operation_id = str(uuid4())
    legacy = DeployPlan(
        "dev", "a" * 40, tuple(DATABASE_CONSUMERS.values()),
        (*DATABASE_CONSUMERS, "heimdal-api-ingress"), False,
    )
    with pytest.raises(PostgresDeployError):
        effects.validate_plan(legacy)


def test_new_production_native_plan_requires_both_youtube_consumers(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from uuid import uuid4
    from app.ops import postgres_deploy_linux as linux

    cfg = SimpleNamespace(channel="prod", root=tmp_path, uid=1000, gid=1000)
    effects = LinuxEffects(cfg)
    effects.operation_id = str(uuid4())
    # This test isolates consumer parity; host admission has its own integration tests.
    monkeypatch.setattr(effects, "require_native_host_configuration", lambda *_args: None)
    monkeypatch.setattr(linux, "database_input_files", lambda _cfg: [tmp_path / "pin", tmp_path / "runtime"])
    monkeypatch.setattr(linux, "validate_database_inputs", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(linux, "require_file_protocol", lambda *_args: None)
    monkeypatch.setattr(effects, "qualify_authority_cutover", lambda _plan: None)
    plan = DeployPlan(
        "prod", "a" * 40, tuple(DATABASE_CONSUMERS.values()),
        (*DATABASE_CONSUMERS, "heimdal-api-ingress"), False,
    )
    from dataclasses import replace

    with pytest.raises(PostgresDeployError):
        effects.validate_plan(plan)
    with pytest.raises(PostgresDeployError):
        effects.validate_plan(replace(plan, consumers=(*plan.consumers, "youtube-runtime-api")))
    effects.validate_plan(replace(plan, consumers=(*plan.consumers, *youtube_runtime_consumers("prod"))))


def test_retained_historical_nonproduction_plan_requires_exact_terminal_binding(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from uuid import uuid4
    from app.ops import postgres_deploy_linux as linux

    revision = "a" * 40
    plan = DeployPlan(
        "dev", revision, tuple(DATABASE_CONSUMERS.values()),
        (*DATABASE_CONSUMERS, "heimdal-api-ingress"), False,
    )
    operation_id = str(uuid4())

    class _Journal:
        def operation_request(self, selected_id):
            return ({"operation_id": selected_id}, plan)

        def operation_receipt(self, selected_id):
            return SimpleNamespace(terminal_result="committed")

    cfg = SimpleNamespace(channel="dev", root=tmp_path, uid=1000, gid=1000, journal=_Journal())
    effects = LinuxEffects(cfg)
    effects.operation_id = operation_id
    monkeypatch.setattr(linux, "database_input_files", lambda _cfg: [tmp_path / "pin", tmp_path / "runtime"])
    monkeypatch.setattr(linux, "validate_database_inputs", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(linux, "require_file_protocol", lambda *_args: None)
    monkeypatch.setattr(effects, "qualify_authority_cutover", lambda _plan: None)
    effects.validate_plan(plan)


@pytest.mark.parametrize("channel", ["dev", "test", "prod"])
def test_historical_terminal_reconciliation_preserves_old_consumer_fingerprint(tmp_path, monkeypatch, channel) -> None:
    from types import SimpleNamespace
    from uuid import uuid4
    from app.ops import postgres_deploy_linux as linux

    operation_id = str(uuid4())
    historical = DeployPlan(
        channel, "a" * 40, tuple(DATABASE_CONSUMERS.values()),
        (*DATABASE_CONSUMERS, "heimdal-api-ingress"),
        image_digest="sha256:" + "b" * 64, automatic=channel != "prod",
        promotion_plan="/tmp/approved.md" if channel == "prod" else None,
    )
    current = DeployPlan(
        channel, "a" * 40, tuple(DATABASE_CONSUMERS.values()),
        (*DATABASE_CONSUMERS, "heimdal-api-ingress", *youtube_runtime_consumers(channel)),
        image_digest="sha256:" + "b" * 64, automatic=channel != "prod",
        promotion_plan="/tmp/approved.md" if channel == "prod" else None,
    )
    receipt = DeployReceipt(operation_id, channel, "deploy", "aborted", "aborted")

    class _Journal:
        def read(self, **_kwargs):
            return receipt

        def operation_receipt(self, selected_id):
            assert selected_id == operation_id
            return receipt

        def operation_request(self, selected_id):
            assert selected_id == operation_id
            return ({"operation_id": selected_id, "bootstrap": False}, historical)

        def bind_request(self, *_args, **_kwargs):
            raise AssertionError("historical readback must not rebind the request")

    config = SimpleNamespace(channel=channel, root=tmp_path, journal=_Journal())
    supervisor = linux.DeploymentSupervisor(config)
    monkeypatch.setattr(supervisor, "_require_current_config", lambda: None)
    response = supervisor._reconcile_failed(operation_id, current, False)

    assert response["receipt"] == receipt.payload()
    assert response["historical_plan"] == historical.payload()

    from dataclasses import replace
    import json

    remote = linux.SshDeployRemote("ygg-" + channel)
    wire_response = json.loads(json.dumps(response))
    monkeypatch.setattr(remote, "_request", lambda *_args: wire_response)
    assert remote.reconcile_failed(operation_id, current) == receipt
    for changed in (
        replace(historical, revision="c" * 40),
        replace(historical, image_digest="sha256:" + "d" * 64),
        replace(historical, ack_forward_only=True),
        replace(historical, consumers=historical.consumers[:-1]),
    ):
        wire_response["historical_plan"] = json.loads(json.dumps(changed.payload()))
        with pytest.raises(PostgresDeployError):
            remote.reconcile_failed(operation_id, current)


def test_host_reconciliation_accepts_consumer_only_plan_upgrade(tmp_path) -> None:
    """Host admission keeps the old image binding while native readback owns history."""
    from uuid import uuid4

    controller = HostSecretController(tmp_path / "host")
    operation_id = str(uuid4())
    old = DeployPlan(
        "dev", "a" * 40, tuple(DATABASE_CONSUMERS.values()),
        (*DATABASE_CONSUMERS, "heimdal-api-ingress"), False,
        image_digest="sha256:" + "b" * 64, automatic=True,
    )
    current = DeployPlan(
        "dev", old.revision, old.services,
        (*old.consumers, *youtube_runtime_consumers("dev")), False,
        image_digest=old.image_digest, automatic=True,
    )
    old_binding = host_deploy_image_binding(old)
    current_binding = host_deploy_image_binding(current)
    assert old_binding != current_binding
    with controller.deploy_operation(
        "dev", allow_bootstrap=False, operation_id=operation_id,
        deploy_image_binding=old_binding,
    ) as (operation, _):
        operation.prepare_mutation()

    seen: list[str] = []

    def readback(selected_id: str, kind: str, target: str) -> TerminalEvidence:
        assert kind == "deploy" and target == "dev"
        seen.append(selected_id)
        return TerminalEvidence(selected_id, "deploy", "dev", "committed", "remote-terminal")

    controller.reconcile(
        readback,
        expected=("deploy", "dev", False),
        expected_deploy_image_binding=current_binding,
    )
    assert seen == [operation_id]


def test_historical_terminal_reconciliation_rejects_revision_change(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from uuid import uuid4
    from app.ops import postgres_deploy_linux as linux

    operation_id = str(uuid4())
    historical = DeployPlan(
        "dev", "a" * 40, tuple(DATABASE_CONSUMERS.values()),
        (*DATABASE_CONSUMERS, "heimdal-api-ingress"),
        image_digest="sha256:" + "b" * 64, automatic=True,
    )
    changed = DeployPlan(
        "dev", "c" * 40, historical.services,
        (*historical.consumers, *youtube_runtime_consumers("dev")),
        image_digest=historical.image_digest, automatic=True,
    )
    receipt = DeployReceipt(operation_id, "dev", "deploy", "committed", "committed")

    class _Journal:
        def read(self, **_kwargs):
            return receipt

        def operation_receipt(self, selected_id):
            return receipt

        def operation_request(self, selected_id):
            return ({"operation_id": selected_id, "bootstrap": False}, historical)

        def bind_request(self, *_args, **_kwargs):
            raise linux.PostgresDeployError()

    config = SimpleNamespace(channel="dev", root=tmp_path, journal=_Journal())
    supervisor = linux.DeploymentSupervisor(config)
    monkeypatch.setattr(supervisor, "_require_current_config", lambda: None)
    with pytest.raises(linux.PostgresDeployError):
        supervisor._reconcile_failed(operation_id, changed, False)


_LEGACY_PIN_REVISION = "a" * 40
_CANDIDATE_REVISION = "b" * 40


def _write_pin(path, *tags: str):
    path.write_text("".join(f"APP_IMAGE_TAG={tag}\n" for tag in tags) + "APP_IMAGE_DIGEST_SUFFIX=\n")
    return path


def test_compose_selected_revision_prefers_caller_image_override(tmp_path) -> None:
    from app.ops.postgres_deploy_linux import compose_selected_revision

    # The PROD migration token probe runs `APP_IMAGE_TAG=<target> compose run migrate`
    # while the pin still names the legacy image: Compose runs the override (#6959).
    pin = _write_pin(tmp_path / "prod.env", _LEGACY_PIN_REVISION)
    assert compose_selected_revision(pin, {"APP_IMAGE_TAG": _CANDIDATE_REVISION}) == _CANDIDATE_REVISION


def test_compose_selected_revision_falls_back_to_pin_and_fails_closed(tmp_path) -> None:
    from app.ops.postgres_deploy_linux import compose_selected_revision

    pin = _write_pin(tmp_path / "prod.env", _LEGACY_PIN_REVISION)
    assert compose_selected_revision(pin, {}) == _LEGACY_PIN_REVISION
    for malformed in ("", "dev-local", "--unsafe", _CANDIDATE_REVISION + "\n"):
        with pytest.raises(PostgresDeployError):
            compose_selected_revision(pin, {"APP_IMAGE_TAG": malformed})
    ambiguous = _write_pin(tmp_path / "ambiguous.env", _LEGACY_PIN_REVISION, _CANDIDATE_REVISION)
    with pytest.raises(PostgresDeployError):
        compose_selected_revision(ambiguous, {})


def test_native_deploy_uses_logical_channel_records(tmp_path) -> None:
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import (
        _migration_baseline, compose_selected_revision, database_input_files, effective_database_fields,
    )

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    pin = deploy / "dev.env"
    pin.write_text(
        "other-key: 'unused\n"
        f"APP_IMAGE_TAG={_CANDIDATE_REVISION}\n"
        "DATABASE_URL=postgresql://app@wrong:5432/app_dev\n"
        "WATCHER_RUNTIME_ENV_FILE=./missing.env\n"
        "end'\n"
        f"APP_IMAGE_TAG={_LEGACY_PIN_REVISION}\n"
        "DATABASE_URL=postgresql://app@db:5432/app_dev\n",
        encoding="utf-8",
    )
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp/runtime.env").write_text("", encoding="utf-8")
    config = SimpleNamespace(root=tmp_path, channel="dev")
    assert compose_selected_revision(pin, {}) == _LEGACY_PIN_REVISION
    assert _migration_baseline(config, _CANDIDATE_REVISION) == _LEGACY_PIN_REVISION
    assert database_input_files(config)[1] == tmp_path / "tmp/runtime.env"
    assert effective_database_fields(config, {})["host"] == "db"


@pytest.mark.parametrize(('slot', 'invalid'), [
    ('dev.env', 'MVR03_PRINCIPAL_LOOPBACK_LISTENER=0\nMVR03_PRINCIPAL_LOOPBACK_LISTENER=1\n'),
    ('dev.env', 'VAULT_ROOT=first\nVAULT_ROOT=second\n'),
    ('dev.previous.env', 'APP_IMAGE_DIGEST_SUFFIX=@\n'),
    ('dev.previous.env', "APP_IMAGE_TAG='HEAD'\n"),
])
def test_native_plan_refuses_invalid_channel_pins_before_effects(tmp_path, monkeypatch, slot, invalid):
    from types import SimpleNamespace
    from app.ops import postgres_deploy_linux as linux

    deploy = tmp_path / 'config/deploy'
    deploy.mkdir(parents=True)
    (deploy / 'dev.env').write_text('APP_IMAGE_TAG=' + 'a' * 40 + '\n')
    (deploy / slot).write_text(invalid)
    config = SimpleNamespace(root=tmp_path, channel='dev')
    effects = linux.LinuxEffects(config)
    monkeypatch.setattr(linux, 'require_file_protocol', lambda *_: pytest.fail('passed pin preflight'))
    monkeypatch.setattr(effects, 'compose', lambda *_a, **_kw: pytest.fail('compose effect'))
    plan = DeployPlan('dev', 'b' * 40, tuple(DATABASE_CONSUMERS.values()),
                      (*DATABASE_CONSUMERS, 'heimdal-api-ingress'), False)
    with pytest.raises(PostgresDeployError):
        effects.validate_plan(plan)


@pytest.mark.parametrize(('pin_settings', 'cutover'), [
    ('MVR03_PRINCIPAL_LOOPBACK_LISTENER=2\n', True),
    ('', True),
    ('DESIGN_HANDOFF_APP_LOCAL_SETTINGS=/app/alternate.md\n', False),
    ('DEPLOY_ACTIVATION_SCOPE=unknown\n', False),
])
def test_native_plan_refuses_invalid_deploy_selections_before_effects(tmp_path, monkeypatch, pin_settings, cutover):
    from types import SimpleNamespace
    from app.ops import postgres_deploy_linux as linux

    deploy = tmp_path / 'config/deploy'
    deploy.mkdir(parents=True)
    (deploy / 'dev.env').write_text('APP_IMAGE_TAG=' + 'a' * 40 + '\n' + pin_settings)
    monkeypatch.delenv('DESIGN_HANDOFF_APP_LOCAL_SETTINGS', raising=False)
    config = SimpleNamespace(root=tmp_path, channel='dev')
    effects = linux.LinuxEffects(config)
    monkeypatch.setattr(linux, 'require_file_protocol', lambda *_: pytest.fail('passed pin preflight'))
    monkeypatch.setattr(effects, 'compose', lambda *_a, **_kw: pytest.fail('compose effect'))
    plan = DeployPlan('dev', 'b' * 40, tuple(DATABASE_CONSUMERS.values()),
                      (*DATABASE_CONSUMERS, 'heimdal-api-ingress'), False,
                      image_digest='sha256:' + 'c' * 64, principal_cutover=cutover)
    plan.validate()
    check = linux._validate_deploy_channel_settings
    observed = []

    def observe(*args, **kwargs):
        observed.append(True)
        return check(*args, **kwargs)

    monkeypatch.setattr(linux, '_validate_deploy_channel_settings', observe)
    with pytest.raises(PostgresDeployError):
        effects.validate_plan(plan)
    assert observed == [True]


def test_native_plan_keeps_explicit_legacy_override_and_valid_cutover(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from app.ops import postgres_deploy_linux as linux

    (tmp_path / 'scripts').symlink_to(Path(__file__).resolve().parents[2] / 'scripts', target_is_directory=True)
    deploy = tmp_path / 'config/deploy'
    deploy.mkdir(parents=True)
    (deploy / 'dev.env').write_text(
        'APP_IMAGE_TAG=' + 'a' * 40 + '\nMVR03_PRINCIPAL_LOOPBACK_LISTENER=0\n'
        'DESIGN_HANDOFF_APP_LOCAL_SETTINGS=/app/alternate.md\n'
    )
    monkeypatch.setenv('DESIGN_HANDOFF_APP_LOCAL_SETTINGS', '/app/tmp/agentic-pkm/app-local.md')
    monkeypatch.setattr(linux, 'require_file_protocol', lambda *_: None)
    effects = linux.LinuxEffects(SimpleNamespace(root=tmp_path, channel='dev'))
    plan = DeployPlan('dev', 'b' * 40, tuple(DATABASE_CONSUMERS.values()),
                      (*DATABASE_CONSUMERS, 'heimdal-api-ingress'), False,
                      image_digest='sha256:' + 'c' * 64, principal_cutover=True)
    effects.validate_plan(plan)


def test_guard_checks_file_protocol_of_the_image_compose_selects() -> None:
    from pathlib import Path

    from app.ops import postgres_deploy_linux as linux

    source = Path(linux.__file__).read_text()
    checkpoint = source.split("checkpoint['name'] = 'selected_image_file_protocol'", 1)[1]
    checkpoint = checkpoint.split("checkpoint['name'] = 'database_target_binding'", 1)[0]
    assert "require_file_protocol(cfg.root, compose_selected_revision(pin, os.environ))" in checkpoint


@pytest.mark.parametrize("key", ["YOUTUBE_RUNTIME_ENV_FILE_API", "YOUTUBE_RUNTIME_ENV_FILE_WATCHER"])
def test_native_prod_refuses_channel_alias_before_effects(tmp_path, key):
    from types import SimpleNamespace
    from app.ops import postgres_deploy_linux as linux

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / "prod.env").write_text(
        "OTHER='unused\n" + key + "=/forged\nend'\n"
        + f"export {key} = /fixture/wrong.env\n"
    )
    config = SimpleNamespace(root=tmp_path, channel="prod")
    with pytest.raises(PostgresDeployError):
        linux._validate_deploy_channel_settings(config, principal_cutover=False)
    (deploy / "prod.env").write_text(f"{key}=/dev/null\n")
    linux._validate_deploy_channel_settings(config, principal_cutover=False)


def test_ordinary_runtime_database_validation_keeps_existing_input_rules(tmp_path):
    from app.config.database import DatabaseCredentialError
    from app.ops.postgres_deploy_linux import validate_database_inputs

    defaults = tmp_path / ".env"
    defaults.write_text("other.setting: 'unused\nDATABASE_URL=postgresql://app:synthetic@db/app\nend'\n")
    with pytest.raises(DatabaseCredentialError):
        validate_database_inputs({}, [defaults])
    defaults.write_text("OTHER='literal leading quote\n")
    validate_database_inputs({}, [defaults])


@pytest.mark.parametrize("key", ["DATABASE_URL", "DB_DSN"])
def test_native_channel_colon_database_selector_does_not_change_target(tmp_path, key):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import effective_database_fields

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / "dev.env").write_text(f"{key}: postgresql://app@other.invalid:5432/app_dev\n")
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp/runtime.env").write_text("DATABASE_URL=postgresql://app@db:5432/app_dev\n")
    assert effective_database_fields(SimpleNamespace(root=tmp_path, channel="dev"), {})["host"] == "db"


@pytest.mark.parametrize("declaration", [
    "export VAULT_HOST_ROOT=/fixture/A", "VAULT_HOST_ROOT: /fixture/A",
])
def test_native_cutover_does_not_promote_new_pin_root_syntax(tmp_path, declaration):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import require_cutover_target_config

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / "dev.env").write_text(declaration + "\n")
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp/runtime.env").write_text("VAULT_HOST_ROOT=/fixture/B\n")
    config = SimpleNamespace(root=tmp_path, channel="dev")
    selected = SimpleNamespace(root="/fixture/A", ownership_root="/fixture/owner")
    with pytest.raises(PostgresDeployError):
        require_cutover_target_config(config, selected)


@pytest.mark.parametrize("declaration", [
    "export MVR03_PRINCIPAL_LOOPBACK_LISTENER=1",
    "MVR03_PRINCIPAL_LOOPBACK_LISTENER: 1",
    "MVR03_PRINCIPAL_LOOPBACK_LISTENER=1 # public",
    "MVR03_PRINCIPAL_LOOPBACK_LISTENER=1\r",
])
def test_native_cutover_requires_original_literal_listener(tmp_path, declaration):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import _validate_deploy_channel_settings

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / "dev.env").write_bytes((declaration + "\n").encode())
    config = SimpleNamespace(root=tmp_path, channel="dev")
    _validate_deploy_channel_settings(config, principal_cutover=False)
    with pytest.raises(PostgresDeployError):
        _validate_deploy_channel_settings(config, principal_cutover=True)


@pytest.mark.parametrize("channel", ["dev", "test"])
@pytest.mark.parametrize("key", ["DATABASE_URL", "DB_DSN"])
@pytest.mark.parametrize("separator", ["\u00a0", "\u2003"])
def test_native_compose_keeps_unicode_separated_database_target(tmp_path, monkeypatch, channel, key, separator):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import LinuxEffects

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / f"{channel}.env").write_text(
        f"OTHER='unused\n{key}=postgresql://app@forged.invalid:5432/app\nend'\n"
        f"{key}{separator}=postgresql://app@other.invalid:5432/app\n"
    )
    runtime = tmp_path / ("tmp-test" if channel == "test" else "tmp")
    runtime.mkdir()
    (runtime / "runtime.env").write_text("DATABASE_URL=postgresql://app@db:5432/app\n")
    for name in ("DATABASE_URL", "DB_DSN", "POSTGRES_PASSWORD", "PGPASSWORD", "PGPASSFILE",
                 "PGSERVICE", "PGSERVICEFILE", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    cfg = SimpleNamespace(root=tmp_path, channel=channel, uid=1000, gid=1000,
                          password_file=tmp_path / "synthetic-password")
    argv, env = LinuxEffects(cfg).source_compose_invocation()
    assert env["BWS_DATABASE_TARGET"] == "external"
    assert "docker-compose.bws-external.yml" in " ".join(argv)


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_native_pin_baseline_removes_only_line_terminator(tmp_path, ending):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import _migration_baseline

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / "dev.env").write_bytes(
        b"OTHER='unused\nAPP_IMAGE_TAG=" + b"b" * 40 + b"\nend'\nAPP_IMAGE_TAG=" + b"a" * 40 + ending
    )
    cfg = SimpleNamespace(root=tmp_path, channel="dev")
    assert _migration_baseline(cfg, "b" * 40) == "a" * 40


def test_native_channel_database_keeps_existing_value_decoding(tmp_path):
    from app.ops.postgres_deploy_linux import _channel_values

    pin = tmp_path / "dev.env"
    pin.write_text("DATABASE_URL=\u2003postgresql://app@db:5432/app\n", encoding="utf-8")
    assert _channel_values(pin, {"DATABASE_URL"})["DATABASE_URL"] == "postgresql://app@db:5432/app"


@pytest.mark.parametrize("value", [
    "\u2003/app/tmp/agentic-pkm/app-local.md",
    "/app/tmp/agentic-pkm/app-local.md\u2003 # comment",
])
def test_native_legacy_path_does_not_trim_non_posix_whitespace(tmp_path, value):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import _validate_deploy_channel_settings

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / "dev.env").write_text(f"DESIGN_HANDOFF_APP_LOCAL_SETTINGS={value}\n", encoding="utf-8")
    with pytest.raises(PostgresDeployError):
        _validate_deploy_channel_settings(SimpleNamespace(root=tmp_path, channel="dev"), principal_cutover=False)


def test_native_accepts_existing_quoted_comment_and_bom_in_previous_pin(tmp_path):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import database_input_files

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / "dev.env").write_text("APP_IMAGE_TAG=" + "a" * 40 + "\n")
    (deploy / "dev.previous.env").write_text(
        '\ufeff# metadata\nOTHER="note"\u00a0 # comment\nAPP_IMAGE_TAG=' + "b" * 40 + "\n", encoding="utf-8",
    )
    assert database_input_files(SimpleNamespace(root=tmp_path, channel="dev"))[0] == deploy / "dev.env"


@pytest.mark.parametrize("channel", ["dev", "test"])
@pytest.mark.parametrize("key", ["DATABASE_URL", "DB_DSN", "VAULT_HOST_ROOT"])
def test_native_rejects_carriage_return_in_protected_header(tmp_path, channel, key):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import database_input_files

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / f"{channel}.env").write_bytes(f"{key}\r=/fixture/alternate\n".encode())
    with pytest.raises(PostgresDeployError):
        database_input_files(SimpleNamespace(root=tmp_path, channel=channel))


@pytest.mark.parametrize("suffix", ["  ", ' # label="synthetic-detail"'])
@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_native_migration_baseline_uses_validated_image_identity(tmp_path, monkeypatch, suffix, ending):
    import subprocess
    from types import SimpleNamespace
    from app.ops import postgres_deploy_linux as linux

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid",
             "-c", "commit.gpgsign=false", *args], cwd=tmp_path, text=True,
        ).strip()

    git("init", "-q")
    (tmp_path / "source").write_text("baseline")
    git("add", "source")
    git("commit", "-qm", "baseline")
    baseline = git("rev-parse", "HEAD")
    (tmp_path / "source").write_text("target")
    git("add", "source")
    git("commit", "-qm", "target")
    target = git("rev-parse", "HEAD")
    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / "dev.env").write_bytes(f"APP_IMAGE_TAG={baseline}{suffix}".encode() + ending)
    config = SimpleNamespace(root=tmp_path, channel="dev")
    calls = []
    original = linux._git_bytes

    def observe(root, *args):
        calls.append(args[0])
        return original(root, *args)

    monkeypatch.setattr(linux, "_git_bytes", observe)
    assert linux._migration_baseline(config, target) == baseline
    assert not linux._raw_representation_migration_pending(config, target)
    assert "diff" in calls and "ls-tree" not in calls


@pytest.mark.parametrize("channel", ["dev", "test"])
@pytest.mark.parametrize("key", ["DATABASE_URL", "DB_DSN", "VAULT_HOST_ROOT"])
def test_native_rejects_protected_declaration_after_bare_cr(tmp_path, channel, key):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import database_input_files

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / f"{channel}.env").write_bytes(f"# note\r{key}=/fixture/alternate\n".encode())
    with pytest.raises(PostgresDeployError):
        database_input_files(SimpleNamespace(root=tmp_path, channel=channel))


@pytest.mark.parametrize("key", ["APP_IMAGE_TAG", "APP_IMAGE_DIGEST_SUFFIX"])
def test_native_rejects_tab_before_image_comment(tmp_path, key):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import database_input_files

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    identity = "a" * 40 if key == "APP_IMAGE_TAG" else "@sha256:" + "a" * 64
    (deploy / "dev.env").write_text(f"{key}={identity}\t# label\n")
    with pytest.raises(PostgresDeployError):
        database_input_files(SimpleNamespace(root=tmp_path, channel="dev"))


@pytest.mark.parametrize("quote", ["'", '"'])
def test_native_ignores_protected_looking_cr_inside_quoted_record(tmp_path, quote):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import database_input_files

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / "dev.env").write_bytes((
        f"OTHER={quote}copied\rMVR03_PRINCIPAL_LOOPBACK_LISTENER=1\nend{quote}\n"
        "MVR03_PRINCIPAL_LOOPBACK_LISTENER=0\n"
    ).encode())
    assert database_input_files(SimpleNamespace(root=tmp_path, channel="dev"))[0] == deploy / "dev.env"


@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("separator", ["\v", "\f", "\x1c", "\x1d", "\x1e", "\x1b", "\x85", "\u2028", "\u2029"])
def test_native_ignores_control_data_inside_quoted_record(tmp_path, quote, separator):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import database_input_files

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / "dev.env").write_bytes((
        f"OTHER={quote}copied{separator}DATABASE_URL=postgresql://app@other.invalid:5432/app\nend{quote}\n"
        "DATABASE_URL=postgresql://app@db:5432/app\n"
    ).encode())
    assert database_input_files(SimpleNamespace(root=tmp_path, channel="dev"))[0] == deploy / "dev.env"


@pytest.mark.parametrize("leading", ["\v", "\f", "\x85"])
@pytest.mark.parametrize("quote", ["'", '"'])
def test_native_keeps_compose_quoted_selectors_opaque(tmp_path, leading, quote):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import compose_selected_revision, database_input_files, effective_database_fields
    from scripts.compose_env import channel_selected_values

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp/runtime.env").write_text("")
    text = (
        f"OTHER={leading}{quote}note\nAPP_IMAGE_TAG={_CANDIDATE_REVISION}\n"
        "DATABASE_URL=postgresql://app@wrong:5432/app_dev\nWATCHER_RUNTIME_ENV_FILE=./missing.env\n"
        f"VAULT_HOST_ROOT=/fixture/decoy\n# end{quote}\n"
        f"APP_IMAGE_TAG={_LEGACY_PIN_REVISION}\nDATABASE_URL=postgresql://app@db:5432/app_dev\n"
        "WATCHER_RUNTIME_ENV_FILE=./tmp/runtime.env\nVAULT_HOST_ROOT=/fixture/real\n"
    )
    pin = deploy / "dev.env"
    pin.write_bytes(text.encode())
    config = SimpleNamespace(root=tmp_path, channel="dev")
    assert compose_selected_revision(pin, {}) == _LEGACY_PIN_REVISION
    assert database_input_files(config)[1] == tmp_path / "tmp/runtime.env"
    assert effective_database_fields(config, {})["host"] == "db"
    assert channel_selected_values(text, {"VAULT_HOST_ROOT"})["VAULT_HOST_ROOT"] == "/fixture/real"


@pytest.mark.parametrize("channel", ["dev", "test"])
@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_native_listener_comment_only_requires_literal_for_cutover(tmp_path, channel, quote):
    from types import SimpleNamespace
    from app.ops.postgres_deploy_linux import _validate_deploy_channel_settings

    deploy = tmp_path / "config/deploy"
    deploy.mkdir(parents=True)
    (deploy / f"{channel}.env").write_text(
        f"MVR03_PRINCIPAL_LOOPBACK_LISTENER={quote}0{quote} # synthetic \x1b[0m\n"
    )
    config = SimpleNamespace(root=tmp_path, channel=channel)
    _validate_deploy_channel_settings(config, principal_cutover=False)
    with pytest.raises(PostgresDeployError):
        _validate_deploy_channel_settings(config, principal_cutover=True)


def _image_cleanup_harness(tmp_path, monkeypatch, *, channel="dev", automatic=True):
    """Drive the real activation with a fake Docker that holds images 1-4.

    1 runs the new version, 2 belongs to a stopped container, 3 is unused and
    4 is unused but Docker refuses to delete it.
    """
    from types import SimpleNamespace
    from uuid import uuid4

    from app.ops import postgres_deploy_linux as linux
    from app.ops.postgres_deploy import DeployJournal

    (tmp_path / "config/deploy").mkdir(parents=True)
    journal = DeployJournal(tmp_path / "journal", channel)
    operation_id = str(uuid4())
    for stage in ("prepared", "preflighted", "materialized", "activating"):
        journal.write(operation_id, stage)
    source = tmp_path / "secret-handles"
    source.mkdir()
    effects = LinuxEffects(SimpleNamespace(channel=channel, root=tmp_path, journal=journal, source_directory=source))
    effects.source = SimpleNamespace(verify=lambda: None)
    effects.environment = lambda: {"HOST_SECRET_PROVIDER": "bws"}
    effects.active_consumers = tuple(DATABASE_CONSUMERS)
    effects.consumer_values = {
        name: {} for name in ("heimdal-api-ingress", "heimdal-capture-watch", "heimdal-raw-migrate")
    }
    plan = DeployPlan(channel, "a" * 40, tuple(DATABASE_CONSUMERS.values()), tuple(DATABASE_CONSUMERS),
                      image_digest="sha256:" + "9" * 64, automatic=automatic)
    images = {number: f"sha256:{number:064x}" for number in (1, 2, 3, 4)}
    state = {"images": set(images.values()), "used": [images[1], images[1], images[2]], "fails": ""}
    calls: list[list[str]] = []
    messages: list[bytes] = []

    def command(argv, **_options):
        calls.append(argv)
        step = argv[0] if argv[0] == "bash" else " ".join(argv[1:3])
        if step == state["fails"]:
            raise PostgresDeployError()
        if step == "image ls":
            assert "reference=ghcr.io/rasmustho/pkm-app" in argv
            return "\n".join(state["images"])
        if step == "ps --all":
            return "\n".join(f"container-{number}" for number in range(len(state["used"])))
        if step == "container inspect":
            return "\n".join(state["used"])
        if step == "image rm":
            assert "--force" not in argv and "-f" not in argv
            if argv[-1] == images[4]:
                raise PostgresDeployError()
            state["images"].remove(argv[-1])
        return ""

    monkeypatch.setattr(linux, "_command", command)
    monkeypatch.setattr(linux, "_emit_native_diagnostic", messages.append)

    def deploy():
        with effects.channel_lock():
            effects.activate(plan)

    return deploy, images, state, calls, messages


@pytest.mark.parametrize("channel", ["dev", "test"])
def test_successful_deploy_removes_only_unused_images(tmp_path, monkeypatch, channel):
    deploy, images, state, calls, messages = _image_cleanup_harness(tmp_path, monkeypatch, channel=channel)
    deploy()
    assert state["images"] == {images[1], images[2], images[4]}
    assert calls[0][0] == "bash", "cleanup must come after the deploy"
    assert len(messages) == 1 and b"unused app images removed: removed=1 refused=1" in messages[0]


def test_failed_deploy_removes_no_image(tmp_path, monkeypatch):
    deploy, images, state, calls, _messages = _image_cleanup_harness(tmp_path, monkeypatch)
    state["fails"] = "bash"
    with pytest.raises(PostgresDeployError):
        deploy()
    assert state["images"] == set(images.values()) and len(calls) == 1


@pytest.mark.parametrize("fails", ["image ls", "ps --all", "container inspect"])
def test_image_cleanup_failure_never_fails_the_deploy(tmp_path, monkeypatch, fails):
    deploy, images, state, _calls, messages = _image_cleanup_harness(tmp_path, monkeypatch)
    state["fails"] = fails
    deploy()
    assert state["images"] == set(images.values())
    assert b"cleanup skipped: reason=image_inventory_unavailable" in messages[0]


def test_image_cleanup_needs_proof_of_the_running_image(tmp_path, monkeypatch):
    deploy, images, state, _calls, messages = _image_cleanup_harness(tmp_path, monkeypatch)
    state["used"] = ["sha256:" + "f" * 64]
    deploy()
    assert state["images"] == set(images.values())
    assert b"reason=running_image_unproven" in messages[0]


@pytest.mark.parametrize("channel,automatic", [("dev", False), ("test", False), ("prod", False)])
def test_manual_and_prod_deploys_keep_their_images(tmp_path, monkeypatch, channel, automatic):
    deploy, images, state, calls, messages = _image_cleanup_harness(
        tmp_path, monkeypatch, channel=channel, automatic=automatic)
    deploy()
    assert state["images"] == set(images.values()) and len(calls) == 1 and messages == []
