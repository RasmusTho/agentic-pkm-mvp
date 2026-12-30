"""Product loads without the Builder packages and cannot start importing them again (#7097)."""

from __future__ import annotations

import configparser
import os
import subprocess
import sys
from pathlib import Path

from scripts import product_image_probe as probe

ROOT = Path(__file__).resolve().parents[2]
BUILDER_PACKAGES = ("app.builderops", "app.dispatcher")

# Same view of the source tree as the Product image: Builder modules cannot be found.
_HIDE_BUILDER = """
import sys
from scripts import product_image_probe as probe


class HideBuilder:
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == name or fullname.startswith(name + ".") for name in probe.BUILDER_MODULES):
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None


sys.meta_path.insert(0, HideBuilder())
"""


def _run_without_builder(code: str) -> None:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    result = subprocess.run(
        [sys.executable, "-c", _HIDE_BUILDER + code],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=180, check=False,
    )
    assert result.returncode == 0, result.stderr


def _protected_contract() -> configparser.SectionProxy:
    config = configparser.ConfigParser()
    config.read(ROOT / "importlinter.ini", encoding="utf-8")
    return config["importlinter:contract:builder-packages-protected"]


def test_api_registers_all_product_routers_without_builder() -> None:
    _run_without_builder(
        """
import app.api.app as api

routers = {name: value for name, value in vars(api).items() if name.endswith("_router")}
assert routers
assert [name for name, value in routers.items() if value is None] == []
"""
    )


def test_worker_watcher_and_cli_load_without_builder() -> None:
    _run_without_builder("probe.check_runtime_loads()\n")


def test_import_rule_covers_every_product_package() -> None:
    """``protected`` denies every importer that is not listed, so new Product packages are covered."""
    contract = _protected_contract()
    assert contract["type"] == "protected"
    assert tuple(contract["protected_modules"].split()) == BUILDER_PACKAGES
    assert "ignore_imports" not in contract
    # The exceptions are exactly the modules withheld from the Product image.
    assert set(contract["allowed_importers"].split()) == set(probe.BUILDER_MODULES)
    ignored = {
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("app/")
    }
    assert {path.removesuffix(".py").replace("/", ".") for path in ignored} == set(probe.BUILDER_MODULES)
    for module in probe.BUILDER_MODULES:
        path = ROOT / module.replace(".", "/")
        assert path.is_dir() or path.with_suffix(".py").is_file(), module
