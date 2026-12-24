"""The provider census is re-read on every use, so its parser must be fast and safe."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.components.settings import providers_loader


def test_provider_census_uses_the_fast_safe_yaml_parser(tmp_path: Path) -> None:
    assert providers_loader._SAFE_LOADER is getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    source = Path(__file__).resolve().parents[2] / providers_loader.DEFAULT_PROVIDER_CENSUS_PATH
    assert providers_loader._read_yaml(source) == yaml.safe_load(source.read_text(encoding="utf-8"))
    unsafe = tmp_path / "unsafe.yaml"
    unsafe.write_text("value: !!python/object/apply:os.getcwd []\n", encoding="utf-8")
    with pytest.raises(yaml.constructor.ConstructorError):
        providers_loader._read_yaml(unsafe)
