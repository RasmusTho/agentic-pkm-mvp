"""Package registry and layer ratchet (ADR-0071, issue #6846).

`docs/architecture/package_registry.json` assigns every ``app.*`` package one layer, status and
owning boundary. The layer contracts in ``importlinter.ini`` are generated from it, and its baseline
lists today's known layer violations so the blocking gate only rejects new ones.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import package_registry as pr

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def registry() -> pr.Registry:
    return pr.load_registry()


def test_every_app_package_has_one_registry_entry(registry: pr.Registry) -> None:
    on_disk = pr.app_packages()
    assert set(registry.packages) == on_disk, (
        "every app/* package needs exactly one entry in docs/architecture/package_registry.json; "
        f"missing: {sorted(on_disk - set(registry.packages))}, "
        f"stale: {sorted(set(registry.packages) - on_disk)}"
    )
    for package in registry.packages.values():
        assert package.layer in pr.LAYERS
        assert package.status in pr.STATUSES
        assert package.owner in pr.OWNERS


def test_registry_rejects_duplicate_package_entries(tmp_path: Path) -> None:
    duplicate = tmp_path / "registry.json"
    duplicate.write_text(
        '{"contract": "package_registry.v1", "packages": {'
        '"api": {"layer": "interaction", "status": "canonical", "owner": "HIX"},'
        '"api": {"layer": "memory", "status": "canonical", "owner": "HIX"}'
        '}, "baseline": []}',
        encoding="utf-8",
    )
    with pytest.raises(pr.RegistryError, match="duplicate key"):
        pr.load_registry(duplicate)


def test_import_contracts_match_registry_layers(registry: pr.Registry) -> None:
    ini = (REPO_ROOT / "importlinter.ini").read_text(encoding="utf-8")
    assert pr.expected_importlinter(registry, ini) == ini, (
        "importlinter.ini is out of sync with docs/architecture/package_registry.json; "
        "run `python3 scripts/package_registry.py write`"
    )
    import configparser

    parser = configparser.ConfigParser()
    parser.read_string(ini)

    def members(section: str, key: str) -> set[str]:
        return {
            line.strip().removeprefix("app.")
            for line in parser[section][key].splitlines()
            if line.strip()
        }

    interaction = set(registry.layer_members("interaction"))
    protected = "importlinter:contract:interaction-protected"
    assert members(protected, "forbidden_modules") == interaction
    assert members(protected, "source_modules") == set(registry.packages) - interaction
    for rule, (from_layers, to_layers) in pr.LAYER_RULES.items():
        section = f"importlinter:contract:layer-{rule}"
        assert members(section, "source_modules") == {
            n for layer in from_layers for n in registry.layer_members(layer)
        }
        assert members(section, "forbidden_modules") == {
            n for layer in to_layers for n in registry.layer_members(layer)
        }
        assert parser[section]["allow_indirect_imports"] == "True"


def _copy_python_tree(source: Path, target: Path) -> None:
    def ignore(directory: str, names: list[str]) -> set[str]:
        return {
            name
            for name in names
            if name == "__pycache__"
            or (not (Path(directory) / name).is_dir() and not name.endswith(".py"))
        }

    shutil.copytree(source, target, ignore=ignore)


def _run_lint_imports(root: Path) -> subprocess.CompletedProcess[str]:
    # The same entrypoint the `lint-imports` console script calls in
    # .github/workflows/import-linter.yaml.
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from importlinter.cli import lint_imports_command; sys.exit(lint_imports_command())",
            "--config",
            "importlinter.ini",
            "--no-cache",
        ],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
        check=False,
    )


def test_lint_imports_rejects_unbaselined_layer_violation(tmp_path: Path) -> None:
    pytest.importorskip("importlinter")
    for name in ("app", "llm_contract"):
        _copy_python_tree(REPO_ROOT / name, tmp_path / name)
    shutil.copy2(REPO_ROOT / "importlinter.ini", tmp_path / "importlinter.ini")

    clean = _run_lint_imports(tmp_path)
    assert clean.returncode == 0, clean.stdout + clean.stderr

    # Foundation -> cognition and memory -> cognition, neither in the baseline.
    (tmp_path / "app" / "settings" / "_layer_probe.py").write_text(
        "import app.agents\n", encoding="utf-8"
    )
    (tmp_path / "app" / "stores" / "_layer_probe.py").write_text(
        "import app.agents\n", encoding="utf-8"
    )
    broken = _run_lint_imports(tmp_path)
    output = broken.stdout + broken.stderr
    assert broken.returncode != 0, output
    assert f"{pr.RULE_NAMES['foundation-leaf']} BROKEN" in output
    assert f"{pr.RULE_NAMES['memory-forward-only']} BROKEN" in output
    assert "app.settings._layer_probe -> app.agents" in output
    assert "app.stores._layer_probe -> app.agents" in output


def test_lint_imports_rejects_stale_baseline_entry(tmp_path: Path) -> None:
    pytest.importorskip("importlinter")
    for name in ("app", "llm_contract"):
        _copy_python_tree(REPO_ROOT / name, tmp_path / name)
    ini = (REPO_ROOT / "importlinter.ini").read_text(encoding="utf-8")
    stale = ini.replace(
        "ignore_imports =\n", "ignore_imports =\n    app.events.no_such_module -> app.outbox\n", 1
    )
    assert stale != ini, "expected at least one generated ignore_imports list"
    (tmp_path / "importlinter.ini").write_text(stale, encoding="utf-8")

    result = _run_lint_imports(tmp_path)
    assert result.returncode != 0
    assert (
        "No matches for ignored import app.events.no_such_module -> app.outbox"
        in result.stdout + result.stderr
    )


def test_baseline_entries_are_live_and_annotated(registry: pr.Registry) -> None:
    pytest.importorskip("grimp")
    edges = [(e.rule, e.importer, e.imported) for e in registry.baseline]
    assert len(edges) == len(set(edges)), "duplicate baseline entries"
    for entry in registry.baseline:
        assert pr.TRACKING_RE.match(entry.tracking), f"{entry.edge} needs a tracking issue (#N)"
        assert (
            pr.violated_rule(registry, entry.importer, entry.imported) == entry.rule
        ), f"{entry.edge} is not a {entry.rule} violation under the registry's layers"
    live = pr.current_violations(registry)
    stale = sorted(set(edges) - live)
    assert not stale, f"baseline entries that no longer occur (run prune-baseline): {stale}"
    unrecorded = sorted(live - set(edges))
    assert not unrecorded, f"layer violations missing from the baseline: {unrecorded}"


def test_registry_file_is_canonically_formatted() -> None:
    raw = pr.REGISTRY_PATH.read_text(encoding="utf-8")
    assert raw == json.dumps(json.loads(raw), indent=2, ensure_ascii=False) + "\n"
