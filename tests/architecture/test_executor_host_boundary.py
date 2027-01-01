"""The model-access consumer depends on host operations through one replaceable seam."""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
import threading

import httpx2
import pytest

from app.model_access.ckm_judgment_contract import ckm_judgment_request
from app.model_access.ckm_judgment_executor import BuilderTypeSafeExecutor
from app.model_access.product_judgment_contract import product_intent_request
from app.model_access.typesafe_adapter import TypeSafeAdapter
from app.model_access.typesafe_judgment_executor import ProductTypeSafeExecutor
from app.ops.host_secret_bootstrap import HostSecretBootstrapError
from app.ops.model_access_executor import ModelAccessHostSecretOperations


_SYNTHETIC_KEY = "synthetic-boundary-fixture-key"
_MARR_BWS_IDENTITY = ("non-prod", "shared/typesafe.api-key")


class _CheckOperation:
    operation_id = "synthetic-model-access-check"

    def finish(self, _evidence: object) -> None:
        pass


class _FixtureController:
    @contextmanager
    def admit(self, _operation: str, _channel: str):
        yield _CheckOperation()


class _FixtureReader:
    def __init__(self) -> None:
        self.lookups: list[tuple[str, str]] = []

    def lookup(self, project: str, identity: str) -> str:
        self.lookups.append((project, identity))
        if (project, identity) != _MARR_BWS_IDENTITY:
            raise AssertionError("unexpected synthetic BWS identity")
        return _SYNTHETIC_KEY


class _SubstituteHostOperations:
    def __init__(self) -> None:
        self.resolutions = 0
        self.marker_consumptions: list[tuple[str, Path | None]] = []

    def resolve_typesafe_provider_key(self) -> str:
        self.resolutions += 1
        return _SYNTHETIC_KEY

    def consume_acceptance_once(self, consumer: str, directory: Path | None) -> bool:
        self.marker_consumptions.append((consumer, directory))
        return True


def _provider_response(request: httpx2.Request) -> httpx2.Response:
    payload = json.loads(request.content)
    answers = {}
    for question_id, question in payload["questions"].items():
        choices = list(question["criteria"])
        selected = choices[0]
        answers[question_id] = {
            "type": "choice",
            "choice": selected,
            "confidence": 0.9,
            "probabilities": {
                option: float(option == selected) for option in choices
            },
        }
    return httpx2.Response(
        200,
        json={"model": payload["model"], "usage": {}, "answers": answers},
    )


def _exercise_both_callers(host_operations) -> tuple[str, str]:
    product = ProductTypeSafeExecutor(
        mode="accepted_dev",
        host_secret_operations=host_operations,
        adapter=TypeSafeAdapter(
            transport_factory=lambda: httpx2.MockTransport(_provider_response)
        ),
    )
    builder = BuilderTypeSafeExecutor(
        mode="accepted_dev",
        host_secret_operations=host_operations,
        adapter=TypeSafeAdapter(
            transport_factory=lambda: httpx2.MockTransport(_provider_response)
        ),
    )
    product_result = product.execute(product_intent_request("Synthetic input"))
    builder_result = builder.execute(
        ckm_judgment_request(
            {
                "candidates": [
                    {"id": "candidate_1", "kind": "document", "excerpt": "Synthetic"}
                ],
                "capabilities": [
                    {"id": "capability_1", "kind": "capability", "excerpt": "Synthetic"}
                ],
            }
        )
    )
    return product_result.outcome, builder_result.outcome


def test_executor_host_boundary_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep Grimp local: smoke collection does not install import-linter dependencies.
    import grimp

    repo_graph = grimp.build_graph("app", include_external_packages=False, cache_dir=None)
    forbidden_edges = (
        ("app.model_access.ckm_judgment_executor", "app.ops.bws_secret_reader"),
        ("app.model_access.ckm_judgment_executor", "app.ops.host_secret_bootstrap"),
        ("app.model_access.ckm_judgment_executor", "app.ops.host_secret_controller"),
        ("app.model_access.codex_executor_service", "app.ops.host_secret_bootstrap"),
        ("app.model_access.typesafe_acceptance_marker", "app.ops.host_secret_controller"),
        ("app.model_access.typesafe_judgment_executor", "app.ops.bws_secret_reader"),
        ("app.model_access.typesafe_judgment_executor", "app.ops.host_secret_bootstrap"),
        ("app.model_access.typesafe_judgment_executor", "app.ops.host_secret_controller"),
    )
    assert all(
        not repo_graph.direct_import_exists(importer=source, imported=target)
        for source, target in forbidden_edges
    )
    assert repo_graph.direct_import_exists(
        importer="app.ops.model_access_executor",
        imported="app.model_access.codex_executor_service",
    )
    assert repo_graph.direct_import_exists(
        importer="app.ops.model_access_executor",
        imported="app.ops.host_secret_bootstrap",
    )
    repo_root = Path(__file__).resolve().parents[2]
    consumer_modules = (
        "app/model_access/ckm_judgment_executor.py",
        "app/model_access/codex_executor_service.py",
        "app/model_access/typesafe_acceptance_marker.py",
        "app/model_access/typesafe_judgment_executor.py",
    )
    for relative_path in consumer_modules:
        tree = ast.parse((repo_root / relative_path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called_name = node.func.id if isinstance(node.func, ast.Name) else None
            called_attribute = node.func.attr if isinstance(node.func, ast.Attribute) else None
            assert called_name not in {"__import__", "globals", "locals"}
            assert called_attribute != "import_module"

    # Exercise Grimp itself with qualified, from-list and relative return imports.
    probe_root = tmp_path / "executor_probe"
    for package in (
        probe_root,
        probe_root / "model_access",
        probe_root / "ops",
    ):
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
    (probe_root / "ops" / "host_secret_impl.py").write_text(
        "VALUE = 'metadata-only'\n", encoding="utf-8"
    )
    injected_sources = {
        "qualified": "import executor_probe.ops.host_secret_impl\n",
        "fromlist": "from executor_probe.ops.host_secret_impl import VALUE\n",
        "relative": "from ..ops.host_secret_impl import VALUE\n",
    }
    for module_name, source in injected_sources.items():
        (probe_root / "model_access" / f"{module_name}.py").write_text(
            source, encoding="utf-8"
        )
    monkeypatch.syspath_prepend(str(tmp_path))
    probe_graph = grimp.build_graph("executor_probe", cache_dir=None)
    assert all(
        probe_graph.direct_import_exists(
            importer=f"executor_probe.model_access.{module_name}",
            imported="executor_probe.ops.host_secret_impl",
        )
        for module_name in injected_sources
    )

    # The same executor consumers work with a substitute and the production host adapter.
    substitute = _SubstituteHostOperations()
    assert _exercise_both_callers(substitute) == ("success", "success")
    assert substitute.resolutions == 2

    monkeypatch.setattr("app.ops.host_secret_bootstrap.sys.platform", "darwin")
    reader = _FixtureReader()
    production_adapter = ModelAccessHostSecretOperations(
        bws_reader=reader,
        controller=_FixtureController(),
    )
    assert _exercise_both_callers(production_adapter) == ("success", "success")
    assert reader.lookups == [_MARR_BWS_IDENTITY, _MARR_BWS_IDENTITY]

    # The documented launcher still composes the service with host-owned runtime values.
    from app.model_access import codex_executor_service
    from app.model_access.adapter_factory import ModelAccessAdapterFactory
    from app.model_access.provider_api import ProductProviderApiAdapter
    from app.ops import model_access_executor
    from app.ops.host_secret_bootstrap import HOST_SECRET_RUNTIME_ENV_FILE

    runtime_directory = tmp_path / "runtime"
    runtime_directory.mkdir(mode=0o700)
    runtime_file = runtime_directory / "bindings"
    runtime_file.write_text(
        "OPENAI_API_KEY=synthetic-runtime-binding\n", encoding="utf-8"
    )
    runtime_file.chmod(0o600)
    monkeypatch.setenv(HOST_SECRET_RUNTIME_ENV_FILE, str(runtime_file))
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-ambient-binding")
    composed: dict[str, object] = {}
    factory = ModelAccessAdapterFactory.from_declared_sources(
        adapters_path=repo_root / "docs/settings/models/adapters.yaml",
        provider_census_path=repo_root / "docs/settings/models/providers.yaml",
    )
    monkeypatch.setattr(
        codex_executor_service.ModelAccessAdapterFactory,
        "from_declared_sources",
        lambda **_kwargs: factory,
    )
    monkeypatch.setattr(
        factory,
        "create_codex_cli_executor",
        lambda **_kwargs: object(),
    )
    real_create_app = codex_executor_service.create_codex_executor_app

    def capture_app(**kwargs):
        composed.update(kwargs)
        return real_create_app(**kwargs)

    monkeypatch.setattr(codex_executor_service, "create_codex_executor_app", capture_app)
    monkeypatch.setattr(
        codex_executor_service,
        "serve_executor",
        lambda app, **kwargs: composed.update(app=app, **kwargs),
    )
    monkeypatch.setenv("CODEX_CLI_SAFE_PROFILE_PATH", "/tmp/synthetic-codex-profile.json")
    monkeypatch.setenv("MODEL_ACCESS_OLLAMA_BASE_URL", "")
    monkeypatch.setenv("MODEL_ACCESS_EXECUTOR_PORT", "8787")
    model_access_executor.main()
    product_executor = composed["product_judgment_executor"]
    builder_executor = composed["builder_judgment_executor"]
    assert product_executor._host_secret_operations is not None
    assert isinstance(product_executor._host_secret_operations, ModelAccessHostSecretOperations)
    assert builder_executor._host_secret_operations is product_executor._host_secret_operations
    production_provider_adapter = composed["provider_api_adapter"]
    assert production_provider_adapter._api_key("openai") == "synthetic-runtime-binding"
    substitute_provider_adapter = ProductProviderApiAdapter(
        adapter_factory=factory,
        credential_resolver=codex_executor_service.ProviderCredentialResolver(
            {"OPENAI_API_KEY": "synthetic-substitute-binding"}
        ),
        timeout_seconds=1,
    )
    assert substitute_provider_adapter._api_key("openai") == "synthetic-substitute-binding"
    substitute_provider_adapter.close()
    production_provider_adapter.close()
    launcher = (Path(__file__).resolve().parents[2] / "scripts" / "start_model_access_executor.sh").read_text(
        encoding="utf-8"
    )
    assert '"$PYTHON" -m app.ops.model_access_executor' in launcher


def test_concurrent_marker_publication_is_single_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.model_access import typesafe_acceptance_marker as marker

    created = threading.Event()
    resume = threading.Event()
    second_observed = threading.Event()
    role = threading.local()
    write_all = marker._write_all
    flock = fcntl.flock

    def pause_before_write(fd: int, raw: bytes) -> None:
        created.set()
        if not resume.wait(10):
            raise AssertionError("publication was not resumed")
        write_all(fd, raw)

    def observe_lock(fd: int, operation: int) -> None:
        if getattr(role, "second", False):
            second_observed.set()
        flock(fd, operation)

    monkeypatch.setattr(marker, "_write_all", pause_before_write)
    monkeypatch.setattr(fcntl, "flock", observe_lock)
    operations = ModelAccessHostSecretOperations()
    state = tmp_path / "acceptance-state"

    def second_consumer() -> bool:
        role.second = True
        try:
            return operations.consume_acceptance_once("product", state)
        finally:
            second_observed.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(operations.consume_acceptance_once, "product", state)
        try:
            assert created.wait(10)
            second = pool.submit(second_consumer)
            assert second_observed.wait(10)
        finally:
            resume.set()
        assert first.result(timeout=10) is True
        assert second.result(timeout=10) is False
    assert not operations.consume_acceptance_once("product", state)
    assert operations.consume_acceptance_once("builder", state)


@pytest.mark.parametrize("damage", ["empty", "invalid", "permissions", "hardlink", "symlink", "directory"])
def test_unsafe_acceptance_evidence_remains_refused(tmp_path: Path, damage: str) -> None:
    from app.model_access.typesafe_acceptance_marker import AcceptanceMarkerError

    operations = ModelAccessHostSecretOperations()
    state = tmp_path / "acceptance-state"
    assert operations.consume_acceptance_once("product", state)
    path = state / "product.acceptance.json"
    if damage == "empty":
        path.write_bytes(b"")
    elif damage == "invalid":
        path.write_bytes(b'{"state":"consumed"}')
    elif damage == "permissions":
        path.chmod(0o644)
    elif damage == "hardlink":
        os.link(path, tmp_path / "other-link")
    elif damage == "symlink":
        target = tmp_path / "other-marker"
        path.rename(target)
        path.symlink_to(target)
    else:
        state.chmod(0o755)
    with pytest.raises(AcceptanceMarkerError):
        operations.consume_acceptance_once("product", state)


@pytest.mark.parametrize("failure", ["partial_write", "file_fsync", "directory_fsync"])
def test_uncertain_acceptance_publication_cannot_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from app.model_access import typesafe_acceptance_marker as marker

    operations = ModelAccessHostSecretOperations()
    state = tmp_path / "acceptance-state"
    write_all = marker._write_all
    fsync = os.fsync
    written = False
    failed = False

    def interrupted_write(fd: int, raw: bytes) -> None:
        nonlocal written
        if failure == "partial_write":
            os.write(fd, raw[:3])
            raise OSError("synthetic interrupted write")
        write_all(fd, raw)
        written = True

    def interrupted_fsync(fd: int) -> None:
        nonlocal failed
        is_directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if written and not failed and (
            (failure == "file_fsync" and not is_directory)
            or (failure == "directory_fsync" and is_directory)
        ):
            failed = True
            raise OSError("synthetic fsync failure")
        fsync(fd)

    monkeypatch.setattr(marker, "_write_all", interrupted_write)
    monkeypatch.setattr(os, "fsync", interrupted_fsync)
    with pytest.raises(marker.AcceptanceMarkerError):
        operations.consume_acceptance_once("product", state)
    if failure == "partial_write":
        with pytest.raises(marker.AcceptanceMarkerError):
            operations.consume_acceptance_once("product", state)
    else:
        assert failed
        assert not operations.consume_acceptance_once("product", state)


def test_executor_host_boundary_failure_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.model_access.typesafe_acceptance_marker import AcceptanceMarkerError

    monkeypatch.setattr("app.ops.host_secret_bootstrap.sys.platform", "darwin")
    operations = ModelAccessHostSecretOperations(
        bws_reader=_FixtureReader(),
        controller=_FixtureController(),
    )
    state_directory = tmp_path / "acceptance-state"
    with ThreadPoolExecutor(max_workers=2) as pool:
        consumed = list(
            pool.map(
                lambda _index: operations.consume_acceptance_once("product", state_directory),
                range(2),
            )
        )
    assert sorted(consumed) == [False, True]
    assert operations.consume_acceptance_once("builder", state_directory)
    assert not operations.consume_acceptance_once("product", state_directory)

    symlink_root = tmp_path / "symlinked-state"
    symlink_root.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(AcceptanceMarkerError):
        operations.consume_acceptance_once("product", symlink_root / "marker")

    class FailingReader:
        def lookup(self, _project: str, _identity: str) -> str:
            raise RuntimeError("synthetic credential resolution failure")

    failing_operations = ModelAccessHostSecretOperations(
        environment={"TYPESAFE_API_KEY": "ambient synthetic fixture"},
        bws_reader=FailingReader(),
        controller=_FixtureController(),
    )
    with pytest.raises(HostSecretBootstrapError):
        failing_operations.resolve_typesafe_provider_key()

    dispatches: list[bool] = []

    class NoDispatchAdapter:
        def judge(self, *_args, **_kwargs):
            dispatches.append(True)
            raise AssertionError("failed host resolution reached provider dispatch")

    executor = ProductTypeSafeExecutor(
        mode="accepted_dev",
        host_secret_operations=failing_operations,
        adapter=NoDispatchAdapter(),  # type: ignore[arg-type]
    )
    with caplog.at_level("DEBUG"):
        refused = executor.execute(product_intent_request("Synthetic input"))
    assert refused.outcome == "unavailable_before_send"
    assert not dispatches
    assert "synthetic credential resolution failure" not in (
        refused.model_dump_json() + caplog.text
    )
    assert "ambient synthetic fixture" not in refused.model_dump_json() + caplog.text
