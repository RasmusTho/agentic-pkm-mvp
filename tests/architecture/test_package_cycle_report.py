"""Package and module cycle reporting, including paths the package projection hides."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import package_registry as pr

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _registry(*packages: tuple[str, str]) -> pr.Registry:
    return pr.Registry(
        packages={
            name: pr.Package(
                name=name,
                layer=layer,
                status="canonical",
                owner="builder-system",
                note="",
            )
            for name, layer in packages
        },
        baseline=(),
    )


def _make_split_file_fixture(root: Path) -> pr.Registry:
    for package in ("alpha", "beta"):
        _write(root, f"app/{package}/__init__.py", "")
    _write(root, "app/alpha/first.py", "import app.beta.first\n")
    _write(root, "app/alpha/second.py", "import app.alpha.first\n")
    _write(root, "app/beta/first.py", "")
    _write(root, "app/beta/second.py", "import app.alpha.second\n")
    return _registry(("alpha", "foundation"), ("beta", "foundation"))


def _make_all_app_fixture(root: Path) -> pr.Registry:
    for package in ("alpha", "beta"):
        _write(root, f"app/{package}/__init__.py", "")
    _write(root, "app/alpha/first.py", "def load():\n    import app.beta.first\n")
    _write(root, "app/beta/first.py", "import app.alpha.first\nimport app.bridge\n")
    _write(root, "app/bridge.py", "import app.alpha.second\n")
    _write(root, "app/alpha/second.py", "import app.beta.second\n")
    _write(root, "app/beta/second.py", "import app.alpha.second\nimport app.alpha.first\n")
    return _registry(("alpha", "foundation"), ("beta", "foundation"))


def test_all_app_projection_contract(tmp_path: Path) -> None:
    registry = _make_all_app_fixture(tmp_path)
    report = pr.cycle_report(registry, tmp_path)
    graph = report["all_app_module_graph"]
    members = [
        "app.alpha.first",
        "app.alpha.second",
        "app.beta.first",
        "app.beta.second",
        "app.bridge",
    ]
    assert graph["largest_component_size"] == 5
    assert graph["components"][0]["members"] == members
    assert graph["node_count"] == report["module_graph"]["node_count"] + 2  # app and bridge
    assert graph["edge_count"] == report["all_app_module_edge_count"] == 7
    assert report["module_graph"]["edge_count"] == 5
    assert report["module_graph"]["largest_component_size"] == 2
    assert report["package_graph"]["edge_count"] == 2
    assert graph["edges"] == report["all_app_module_edges"]
    path_edges = [
        edge
        for path in graph["components"][0]["shortest_return_paths"]
        for edge in path["path_edges"]
    ]
    assert any(
        edge["from"] == "app.alpha.first"
        and edge["to"] == "app.beta.first"
        and edge["source_locations"]
        == [{"importer": "app.alpha.first", "imported": "app.beta.first", "line": 2}]
        for edge in path_edges
    )
    split = _make_split_file_fixture(tmp_path / "split")
    split_report = pr.cycle_report(split, tmp_path / "split")
    assert split_report["package_graph"]["largest_component_size"] == 2
    assert split_report["all_app_module_graph"]["largest_component_size"] == 0


def test_ambient_pythonpath_does_not_replace_requested_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT))
    report = pr.cycle_report(_make_all_app_fixture(tmp_path), tmp_path)
    assert report["all_app_module_graph"]["node_count"] == 8


def test_all_app_projection_comparison_and_compatibility(tmp_path: Path) -> None:
    registry = _make_all_app_fixture(tmp_path)
    _write(
        tmp_path,
        "docs/architecture/package_registry.json",
        json.dumps(
            {
                "contract": "package_registry.v1",
                "packages": {
                    name: {"layer": "foundation", "status": "canonical", "owner": "builder-system"}
                    for name in ("alpha", "beta")
                },
            }
        ),
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "app", "docs"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=tmp_path,
        check=True,
    )
    before = pr.cycle_report(registry, tmp_path)
    _write(tmp_path, "app/bridge.py", "")
    after = pr.cycle_report(registry, tmp_path)
    graph = after["all_app_module_graph"]
    assert graph["largest_component_size"] == 2
    assert [component["members"] for component in graph["components"]] == [
        ["app.alpha.first", "app.beta.first"],
        ["app.alpha.second", "app.beta.second"],
    ]
    assert after["unregistered_module_cycles"] == []
    revision = pr.cycle_report_at_revision("HEAD", tmp_path)
    old_v1 = json.loads(json.dumps(before))
    del old_v1["all_app_module_graph"]
    changes = pr.compare_cycle_reports(old_v1, after)
    assert changes == pr.compare_cycle_reports(revision, after)
    delta = changes["all_app_module_graph"]
    assert delta["removed"] == [["app.bridge", "app.alpha.second"]]
    assert delta["added_count"] == 0
    assert delta["component_changes"]["removed"] == [
        ["app.alpha.first", "app.alpha.second", "app.beta.first", "app.beta.second", "app.bridge"]
    ]
    assert delta["component_changes"]["added_count"] == 2
    del old_v1["all_app_module_edges"]
    assert pr.compare_cycle_reports(old_v1, after)["all_app_module_graph"]["available"] is False
    _write(tmp_path, "app/beta/first.py", "import app.bridge\n")
    _write(tmp_path, "app/beta/second.py", "import app.alpha.first\n")
    empty = pr.cycle_report(registry, tmp_path)["all_app_module_graph"]
    assert empty["largest_component_size"] == 0
    assert empty["components"] == []


def test_package_cycle_report_contract(tmp_path: Path) -> None:
    """Package aggregation reports a cycle even when module files stay acyclic."""
    pytest_report = pr.cycle_report(pr.load_registry(), REPO_ROOT)
    assert pytest_report["contract"] == "package_cycle_report.v1"
    assert pytest_report["registered_package_count"] == len(pr.load_registry().packages)
    assert pytest_report["package_graph"]["node_count"] == len(pr.load_registry().packages)
    assert pytest_report["package_graph"]["edge_count"] > 0
    assert pytest_report["module_graph"]["node_count"] > len(pr.load_registry().packages)
    assert pytest_report["module_graph"]["edge_count"] > pytest_report["package_graph"]["edge_count"]
    assert pytest_report["cross_package_module_edge_count"] > 0

    for graph_name in ("package_graph", "module_graph"):
        graph = pytest_report[graph_name]
        assert graph["largest_component_size"] == max(
            (len(component["members"]) for component in graph["components"]), default=0
        )
        for component in graph["components"]:
            assert component["shortest_return_paths"]
            for return_path in component["shortest_return_paths"]:
                assert return_path["cycle_path"][0] == return_path["cycle_path"][-1]
                assert return_path["path_edges"]
                assert all(
                    location["line"] > 0
                    for edge in return_path["path_edges"]
                    for location in edge["source_locations"]
                )

    assert isinstance(pytest_report["unregistered_module_cycles"], list)
    report = _make_split_file_fixture(tmp_path)
    before = pr.cycle_report(report, tmp_path)
    assert before["package_graph"]["largest_component_size"] == 2
    assert before["module_graph"]["largest_component_size"] == 0
    assert ["app.alpha.second", "app.alpha.first"] in before["module_graph"]["edges"]

    _write(tmp_path, "app/beta/first.py", "import app.alpha.first\n")
    _write(tmp_path, "app/beta/second.py", "")
    after = pr.cycle_report(report, tmp_path)
    assert after["package_graph"]["edge_count"] == before["package_graph"]["edge_count"]
    assert after["module_graph"]["largest_component_size"] == 2
    changes = pr.compare_cycle_reports(before, after)
    assert changes["package_graph"]["added_count"] == 0
    assert changes["package_graph"]["removed_count"] == 0
    assert changes["module_graph"]["added"] == [["app.beta.first", "app.alpha.first"]]
    assert changes["module_graph"]["removed"] == [["app.beta.second", "app.alpha.second"]]


def test_package_cycle_report_failure_boundary(tmp_path: Path) -> None:
    """New protected edges fail, while injected implementations keep one consumer."""
    protected_root = tmp_path / "protected"
    protected_registry = _registry(("foundation", "foundation"), ("memory_kv", "memory"))
    for package in ("foundation", "memory_kv"):
        _write(protected_root, f"app/{package}/__init__.py", "")
    _write(protected_root, "app/foundation/alpha.py", "import app.memory_kv.beta\n")
    _write(protected_root, "app/memory_kv/beta.py", "import app.foundation.gamma\n")
    _write(protected_root, "app/foundation/gamma.py", "import app.memory_kv.delta\n")
    _write(protected_root, "app/memory_kv/delta.py", "import app.foundation.alpha\n")

    before = pr.cycle_report(protected_registry, protected_root)
    before_violations = {
        (rule, source, target)
        for source, target in before["module_graph"]["edges"]
        if (rule := pr.violated_rule(protected_registry, source, target)) is not None
    }
    _write(
        protected_root,
        "app/foundation/alpha.py",
        "import app.memory_kv.beta\nimport app.memory_kv.delta\n",
    )
    after = pr.cycle_report(protected_registry, protected_root)
    after_violations = {
        (rule, source, target)
        for source, target in after["module_graph"]["edges"]
        if (rule := pr.violated_rule(protected_registry, source, target)) is not None
    }
    assert before["package_graph"]["largest_component_size"] == 2
    assert after["package_graph"]["largest_component_size"] == 2
    assert before["module_graph"]["largest_component_size"] == 4
    assert after["module_graph"]["largest_component_size"] == 4
    assert after_violations - before_violations == {
        ("foundation-leaf", "app.foundation.alpha", "app.memory_kv.delta")
    }

    shim_root = tmp_path / "shim"
    shim_registry = _registry(("alpha", "foundation"), ("beta", "foundation"))
    _write(shim_root, "app/alpha/__init__.py", "")
    _write(shim_root, "app/beta/__init__.py", "")
    _write(shim_root, "app/alpha/consumer.py", "import app.legacy_bridge\n")
    _write(shim_root, "app/beta/provider.py", "import app.alpha.consumer\n")
    _write(shim_root, "app/legacy_bridge.py", "import app.beta.provider\n")
    shim_report = pr.cycle_report(shim_registry, shim_root)
    shim_cycle = next(
        component
        for component in shim_report["unregistered_module_cycles"]
        if "app.legacy_bridge" in component["members"]
    )
    assert any(
        "app.legacy_bridge" in return_path["cycle_path"]
        for return_path in shim_cycle["shortest_return_paths"]
    )

    swap_root = tmp_path / "swap"
    for package in ("consumer", "contracts", "providers"):
        _write(swap_root, f"app/{package}/__init__.py", "")
    consumer_path = _write(
        swap_root,
        "app/consumer/service.py",
        "from app.contracts.port import evaluate\n\ndef answer(provider):\n    return evaluate(provider)\n",
    )
    _write(
        swap_root,
        "app/contracts/port.py",
        "def evaluate(provider):\n    return provider.answer()\n",
    )
    _write(
        swap_root,
        "app/providers/first.py",
        "class Provider:\n    def answer(self):\n        return 'stable result'\n",
    )
    _write(
        swap_root,
        "app/providers/second.py",
        "class Provider:\n    def answer(self):\n        return 'stable result'\n",
    )
    consumer_before = consumer_path.read_bytes()
    swap_registry = _registry(
        ("consumer", "foundation"),
        ("contracts", "foundation"),
        ("providers", "foundation"),
    )
    swap_report = pr.cycle_report(swap_registry, swap_root)
    assert swap_report["package_graph"]["largest_component_size"] == 0
    assert swap_report["module_graph"]["largest_component_size"] == 0

    script = (
        "from app.consumer.service import answer\n"
        "from app.providers.first import Provider as First\n"
        "from app.providers.second import Provider as Second\n"
        "assert answer(First()) == 'stable result'\n"
        "assert answer(Second()) == 'stable result'\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=swap_root,
        env={**os.environ, "PYTHONPATH": str(swap_root)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert consumer_path.read_bytes() == consumer_before
