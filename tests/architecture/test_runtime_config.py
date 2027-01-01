from __future__ import annotations

from pathlib import Path


def test_canvas_enabled_default_explicit() -> None:
    config_path = Path(__file__).resolve().parents[2] / "config" / "runtime.defaults.env"
    content = config_path.read_text(encoding="utf-8")
    assert "CANVAS_ENABLED=0" in content


def test_leave_point_store_survives_a_new_container() -> None:
    """The last opened note must outlive an installation, so it lives on a volume (#7206)."""
    import yaml

    root = Path(__file__).resolve().parents[2]
    defaults = dict(
        line.split("=", 1)
        for line in (root / "config" / "runtime.defaults.env").read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    )
    store = Path(defaults["LEAVE_POINT_TRACE_DB"])
    api = yaml.safe_load((root / "docker-compose.yaml").read_text(encoding="utf-8"))["services"]["api"]
    assert f"runtime-tmp:{store.parent}" in api["volumes"]
    assert "LEAVE_POINT_TRACE_DB" not in api["environment"]
