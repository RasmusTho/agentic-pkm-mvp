from __future__ import annotations

import ast
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app.instance import context_settings
from app.instance.context_bound_read import ContextBoundReadRoot
from app.retrieval import hybrid
from app.retrieval.hybrid import get_store, hybrid_search
from app.retrieval.tuning import (
    RetrievalTuningError,
    get_retrieval_tuning,
    reset_retrieval_tuning_cache,
)
from app.settings import runtime
from app.settings.models import RetrievalTuning, SettingsBundle
from app.vault.settings_service import RUNTIME_GATING_SETTINGS

_ROOT = Path(__file__).resolve().parents[2]
_TUNING_ENV = (
    "RERANK_ENABLE",
    "RERANK_TOP_K",
    "RETRIEVAL_FUSION",
    "RETRIEVAL_LINEAR_WEIGHTS",
    "RETRIEVAL_RRF_K",
    "RETRIEVAL_RRF_SIGNAL_WEIGHTS",
    "RETRIEVAL_RETRIEVE_DEPTH",
    "RETRIEVAL_RERANK",
    "RETRIEVAL_RERANK_TOP_K",
    "RETRIEVAL_RERANK_SCORE_MARGIN",
)


@pytest.fixture(autouse=True)
def _isolate_tuning(monkeypatch: pytest.MonkeyPatch):
    for key in _TUNING_ENV:
        monkeypatch.delenv(key, raising=False)
    # The seeded two-dimensional documents must not stay in the process-wide store.
    monkeypatch.setattr(hybrid, "_STORE", hybrid.MemoryHybridStore())
    reset_retrieval_tuning_cache()
    yield
    reset_retrieval_tuning_cache()


def _install_context_bindings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    bundle_by_root: dict[str, SettingsBundle],
) -> tuple[ContextBoundReadRoot, ...]:
    roots = tuple(
        ContextBoundReadRoot(f"binding-{index}", tmp_path / root_name, 7)
        for index, root_name in enumerate(bundle_by_root, start=1)
    )
    for root in roots:
        root.root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        context_settings,
        "resolve_context_read_roots",
        lambda *_args, **_kwargs: roots,
    )
    monkeypatch.setattr(context_settings, "is_vault_root", lambda _root: True)
    monkeypatch.setattr(
        context_settings.VaultManager,
        "validate_vault",
        lambda _self, root: root,
    )

    class SettingsServiceStub:
        def resolve(self, _root: Path):
            effective = {key: SimpleNamespace(value=True) for key in RUNTIME_GATING_SETTINGS}
            return SimpleNamespace(settings=effective)

    monkeypatch.setattr(context_settings, "SettingsService", SettingsServiceStub)
    by_path = {
        str(tmp_path / root_name): bundle
        for root_name, bundle in bundle_by_root.items()
    }
    monkeypatch.setattr(
        context_settings,
        "compile_all",
        lambda *, vault_root, **_kwargs: by_path[str(Path(vault_root))],
    )
    return roots


def _resolve_context() -> context_settings.ContextSettingsResolution:
    return context_settings.resolve_context_settings(object(), registry_store=object())  # type: ignore[arg-type]


def _seed_controlled_retrieval_store() -> None:
    store = get_store()
    store.set_documents(
        [
            {"doc_id": "doc-lexical", "text": "trust trust trust shared filler", "payload": {}},
            {"doc_id": "doc-semantic", "text": "shared unrelated words only", "payload": {}},
        ]
    )
    store._embeddings = np.asarray([[0.2, 0.98], [1.0, 0.0]], dtype=np.float32)  # noqa: SLF001
    store._emb_norms = np.linalg.norm(store._embeddings, axis=1)  # noqa: SLF001


def test_tuning_owner_contract(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    tuning_file = runtime_dir / "retrieval_tuning.yaml"
    monkeypatch.setattr(runtime, "RUNTIME", runtime_dir)
    monkeypatch.setattr(runtime, "_reload_after_external_signal", lambda: None)
    monkeypatch.setattr(runtime, "_CURRENT", None)

    default_bundle = runtime.reload_settings_bundle(notify=False)
    default_effective = get_retrieval_tuning()
    assert default_effective == default_bundle.retrieval_tuning
    assert default_effective.fusion == "linear"
    assert default_effective.rerank == "off"
    assert default_effective.retrieve_depth == 500
    assert (
        default_effective.linear_weights.bm25,
        default_effective.linear_weights.embedding,
        default_effective.linear_weights.overlap,
    ) == (0.5, 0.4, 0.1)

    tuning_file.write_text(
        "fusion: linear\n"
        "linear_weights:\n"
        "  bm25: 0.1\n"
        "  embedding: 0.8\n"
        "  overlap: 0.1\n",
        encoding="utf-8",
    )
    first_bundle = runtime.reload_settings_bundle(notify=False)
    roots = _install_context_bindings(
        monkeypatch, tmp_path, {"vault-a": first_bundle}
    )
    assert len(roots) == 1
    first_effective = get_retrieval_tuning()
    assert first_effective.fusion == "linear"
    assert get_retrieval_tuning() is first_effective
    first_context = _resolve_context()
    assert first_context.retrieval_tuning == first_effective
    assert set(first_context.binding_bundle_digests) == {"binding-1"}
    assert len(first_context.cache_bundle_digest) == 64

    _seed_controlled_retrieval_store()
    first_results = hybrid_search("trust shared", k=2, query_vector=[1.0, 0.0])
    assert [item["doc_id"] for item in first_results] == ["doc-semantic", "doc-lexical"]

    # Reload the same source values: content stays equivalent while the new bundle generation
    # gets its own effective-value cache identity.
    equivalent_bundle = runtime.reload_settings_bundle(notify=False)
    equivalent_effective = get_retrieval_tuning()
    assert equivalent_effective == first_effective
    assert equivalent_effective is not first_effective
    monkeypatch.setattr(
        context_settings,
        "compile_all",
        lambda *, vault_root, **_kwargs: equivalent_bundle,
    )
    assert _resolve_context().retrieval_tuning == equivalent_effective
    assert _resolve_context().cache_bundle_digest == first_context.cache_bundle_digest

    tuning_file.write_text("fusion: rrf\n", encoding="utf-8")
    replacement_bundle = runtime.reload_settings_bundle(notify=False)
    replacement_effective = get_retrieval_tuning()
    assert replacement_effective.fusion == "rrf"
    assert replacement_effective is not equivalent_effective
    monkeypatch.setattr(
        context_settings,
        "compile_all",
        lambda *, vault_root, **_kwargs: replacement_bundle,
    )
    replacement_context = _resolve_context()
    assert replacement_context.retrieval_tuning == replacement_effective
    assert replacement_context.cache_bundle_digest != first_context.cache_bundle_digest

    # This is the same unchanged production consumer call with a different settings provider.
    replacement_results = hybrid_search("trust shared", k=2, query_vector=[1.0, 0.0])
    assert [item["doc_id"] for item in replacement_results] == [
        "doc-lexical",
        "doc-semantic",
    ]

    monkeypatch.setenv("RETRIEVAL_FUSION", "unknown-strategy")
    reset_retrieval_tuning_cache()
    with pytest.raises(RetrievalTuningError):
        get_retrieval_tuning()
    # A corrected value is resolved from the same live settings bundle; the failed attempt did not
    # cache either an old setting or a fallback.
    monkeypatch.setenv("RETRIEVAL_FUSION", "linear")
    assert get_retrieval_tuning().fusion == "linear"

    monkeypatch.setenv("RETRIEVAL_RERANK_SCORE_MARGIN", "1.5")
    reset_retrieval_tuning_cache()
    with pytest.raises(RetrievalTuningError):
        get_retrieval_tuning()
    monkeypatch.setenv("RETRIEVAL_RERANK_SCORE_MARGIN", "0.5")
    assert get_retrieval_tuning().rerank_score_margin == 0.5


def test_tuning_owner_failure_boundary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source_paths = (
        _ROOT / "app/settings/runtime.py",
        _ROOT / "app/settings/retrieval_tuning.py",
        _ROOT / "app/instance/context_settings.py",
    )
    for path in source_paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != "app.retrieval.tuning" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "app.retrieval.tuning"
            elif isinstance(node, ast.Call):
                function = node.func
                name = function.id if isinstance(function, ast.Name) else function.attr if isinstance(function, ast.Attribute) else ""
                if name in {"__import__", "import_module", "getattr"}:
                    assert not any(
                        isinstance(argument, ast.Constant)
                        and argument.value == "app.retrieval.tuning"
                        for argument in node.args
                    )

    injected_import_guard = textwrap.dedent(
        """
        import builtins
        original_import = builtins.__import__
        def reject_retrieval_tuning(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "app.retrieval.tuning":
                raise ImportError("injected reverse retrieval dependency")
            return original_import(name, globals, locals, fromlist, level)
        builtins.__import__ = reject_retrieval_tuning
        from app.settings import runtime
        from app.settings.models import SettingsBundle
        runtime._build_bundle = lambda: SettingsBundle()
        runtime.reload_settings_bundle(notify=False)
        from app.instance import context_settings
        assert callable(context_settings.resolve_context_settings)
        """
    )
    injected_result = subprocess.run(
        [sys.executable, "-c", injected_import_guard],
        cwd=_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert injected_result.returncode == 0, injected_result.stderr

    bundle_a = SettingsBundle(retrieval_tuning=RetrievalTuning(retrieve_depth=1))
    bundle_b = SettingsBundle(retrieval_tuning=RetrievalTuning(retrieve_depth=2))
    _install_context_bindings(
        monkeypatch,
        tmp_path,
        {"vault-a": bundle_a, "vault-b": bundle_b},
    )
    monkeypatch.setenv("RETRIEVAL_RETRIEVE_DEPTH", "41")
    with pytest.raises(context_settings.IncompatibleBindingSettingsError):
        _resolve_context()

    # The common process override cannot mask the disagreement between source bindings.
    _install_context_bindings(monkeypatch, tmp_path, {"vault-b": bundle_b})
    assert _resolve_context().retrieval_tuning.retrieve_depth == 41

    monkeypatch.delenv("RETRIEVAL_RETRIEVE_DEPTH")
    assert _resolve_context().retrieval_tuning.retrieve_depth == 2
    monkeypatch.setattr(runtime, "get_settings_bundle", lambda: bundle_b)
    reset_retrieval_tuning_cache()
    assert get_retrieval_tuning().retrieve_depth == 2

    monkeypatch.setenv("RETRIEVAL_FUSION", "unknown-strategy")
    reset_retrieval_tuning_cache()
    with pytest.raises(RetrievalTuningError):
        get_retrieval_tuning()
    monkeypatch.setenv("RETRIEVAL_FUSION", "rrf")
    assert get_retrieval_tuning().fusion == "rrf"

    monkeypatch.setenv("RETRIEVAL_RRF_K", "not-an-integer")
    reset_retrieval_tuning_cache()
    with pytest.raises(RetrievalTuningError):
        get_retrieval_tuning()
