"""One-way migration evidence at the Settings Spine boundary."""

from __future__ import annotations

from pathlib import Path

import pytest

import app.vault.settings_service as settings_service
from app.auth import SUBJECT_TRUSTED_LOOPBACK
from app.heimdal import settings_notes
from app.heimdal.screen_control import legacy_screen_retention
from app.heimdal.settings_notes import (
    SETTINGS,
    SettingsNote,
    note_rel_path,
    read_settings_note,
    write_settings_note,
)
from app.settings.models import ScreenControlSettings
from app.vault.manager import VaultManager
from app.vault.settings_service import SettingsService, SettingsWriteError
from app.write_guard import DEFAULT_WRITE_GUARD
from tests.heimdal._screen_control_fixtures import screen_env as _screen_env_fixture
from scripts import package_registry


@pytest.fixture
def screen_env(tmp_path, monkeypatch):
    yield from _screen_env_fixture.__wrapped__(tmp_path, monkeypatch)


def test_screen_retention_contract(screen_env, tmp_path: Path) -> None:
    """The unchanged settings saver accepts interchangeable Heimdal readers."""
    from tests.heimdal._screen_control_fixtures import screen_rows, set_control

    settings_service_path = Path(settings_service.__file__)
    settings_service_source = settings_service_path.read_bytes()
    assert "app.heimdal.screen_control" not in settings_service_source.decode("utf-8")

    report = package_registry.cycle_report(package_registry.load_registry(), Path(__file__).resolve().parents[2])
    assert ["app.vault.settings_service", "app.heimdal.screen_control"] not in report["module_graph"]["edges"]

    write_settings_note(
        screen_env.root,
        SettingsNote(spec=SETTINGS, values={"screen_frame_retention_minutes": 45}),
    )
    legacy_path = screen_env.root / note_rel_path(SETTINGS)
    legacy_bytes = legacy_path.read_bytes()
    selected = ScreenControlSettings().screen_frame_retention_minutes

    first = set_control(screen_env, "screen_frame_retention_minutes", selected)

    assert first["receipt"]["old_value"] == 45
    assert first["receipt"]["new_value"] == selected
    assert first["receipt"]["surface"] == "api"
    assert first["receipt"]["actor"] == SUBJECT_TRUSTED_LOOPBACK
    assert first["receipt"]["vault_id"] == screen_env.context.active_vault_id
    assert first["receipt"]["local_instance_id"] == screen_env.context.local_instance_id
    assert first["receipt"]["file"] == "screen_control.md"
    assert screen_env.service.resolve_accepted_runtime_gating(screen_env.context)[
        "screen_frame_retention_minutes"
    ].value == selected
    assert screen_env.client.get("/api/heimdal/screen/control").json()["errors"] == []

    write_settings_note(
        screen_env.root,
        SettingsNote(spec=SETTINGS, values={"screen_frame_retention_minutes": 61}),
    )
    second_value = selected + 1
    second = set_control(screen_env, "screen_frame_retention_minutes", second_value)
    replay = set_control(screen_env, "screen_frame_retention_minutes", second_value)

    assert second["receipt"]["old_value"] == selected
    assert second["receipt"]["new_value"] == second_value
    assert replay["receipt"] is None
    assert screen_env.service.resolve_accepted_runtime_gating(screen_env.context)[
        "screen_frame_retention_minutes"
    ].value == second_value
    assert len(screen_rows(screen_env)) == 2
    assert read_settings_note(screen_env.root, SETTINGS).values[
        "screen_frame_retention_minutes"
    ] == 61
    assert legacy_path.read_bytes() != legacy_bytes

    service_source_before_swap = settings_service_path.read_bytes()
    service = SettingsService()
    for index, legacy_value in enumerate((23, 37)):
        context = VaultManager().initialize_vault(
            tmp_path / f"swap-{index}", machine_role="testNode", remember=False
        ).context
        reader = lambda _context, value=legacy_value: (True, value)
        _effective, receipt = service.update_setting(
            context,
            "screen_frame_retention_minutes",
            selected,
            surface="api",
            actor="synthetic-operator",
            legacy_screen_retention_reader=reader,
        )
        assert receipt is not None
        assert receipt.old_value == legacy_value
        assert receipt.new_value == selected
    assert settings_service_path.read_bytes() == service_source_before_swap


def test_screen_retention_failure_boundary(screen_env, tmp_path: Path, monkeypatch) -> None:
    """Absent, unreadable, stale, and guarded cases preserve the migration note."""
    from tests.heimdal._screen_control_fixtures import screen_rows, set_control

    source_registry = package_registry.load_registry()
    injected_registry = package_registry.Registry(
        packages={name: source_registry.packages[name] for name in ("vault", "heimdal")},
        baseline=(),
    )
    injected_root = tmp_path / "injected-reverse-import"
    for package in ("vault", "heimdal"):
        package_root = injected_root / "app" / package
        package_root.mkdir(parents=True, exist_ok=True)
        (package_root / "__init__.py").write_text("", encoding="utf-8")
    (injected_root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (injected_root / "app" / "vault" / "settings_service.py").write_text(
        "from app.heimdal.screen_control import legacy_screen_retention\n",
        encoding="utf-8",
    )
    (injected_root / "app" / "heimdal" / "screen_control.py").write_text(
        "def legacy_screen_retention():\n    return False, None\n",
        encoding="utf-8",
    )
    injected_report = package_registry.cycle_report(injected_registry, injected_root)
    injected_violations = {
        (rule, source, target)
        for source, target in injected_report["module_graph"]["edges"]
        if (
            rule := package_registry.violated_rule(injected_registry, source, target)
        ) is not None
    }
    assert (
        "memory-forward-only",
        "app.vault.settings_service",
        "app.heimdal.screen_control",
    ) in injected_violations

    assert legacy_screen_retention(screen_env.context) == (False, None)
    write_settings_note(
        screen_env.root,
        SettingsNote(spec=SETTINGS, values={"screen_frame_retention_minutes": 45}),
    )
    legacy_path = screen_env.root / note_rel_path(SETTINGS)
    legacy_bytes = legacy_path.read_bytes()
    assert legacy_screen_retention(screen_env.context) == (True, 45)

    with monkeypatch.context() as unreadable:
        unreadable.setattr(
            settings_notes,
            "read_settings_note",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("unavailable")),
        )
        assert legacy_screen_retention(screen_env.context) == (True, None)

    with monkeypatch.context() as blocked:
        blocked.setattr(DEFAULT_WRITE_GUARD, "snapshot_fn", lambda: {"state": "safe_mode", "reason": "test"})
        response = screen_env.client.put(
            "/api/heimdal/screen/control",
            json={
                "key": "screen_frame_retention_minutes",
                "value": ScreenControlSettings().screen_frame_retention_minutes,
            },
        )
    assert response.status_code == 409
    assert legacy_path.read_bytes() == legacy_bytes
    assert not screen_rows(screen_env)

    set_control(screen_env, "screen_paused", False)
    source_bytes = screen_env.path.read_bytes()
    receipts_before = screen_rows(screen_env)
    with pytest.raises(SettingsWriteError, match="revocation adapter is unavailable"):
        screen_env.service.update_setting(
            screen_env.context,
            "screen_paused",
            True,
            surface="service",
            actor="synthetic-operator",
        )
    assert screen_env.path.read_bytes() == source_bytes
    assert screen_rows(screen_env) == receipts_before
    status = screen_env.client.get("/api/heimdal/screen/control").json()
    assert status["controls"]["screen_paused"] is False

    from app.knowledge import write_ops

    original_write = write_ops.write_note_from_absolute

    def stale_write(path, text, **kwargs):
        path.write_text(path.read_text(encoding="utf-8") + "\nConcurrent synthetic edit\n", encoding="utf-8")
        return original_write(path, text, **kwargs)

    monkeypatch.setattr(write_ops, "write_note_from_absolute", stale_write)
    response = screen_env.client.put(
        "/api/heimdal/screen/control",
        json={
            "key": "screen_frame_retention_minutes",
            "value": ScreenControlSettings().screen_frame_retention_minutes + 1,
        },
    )
    assert response.status_code == 409
    assert legacy_path.read_bytes() == legacy_bytes
    assert screen_rows(screen_env) == receipts_before
