#!/usr/bin/env python3
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Dict

import yaml

from app.config.paths import resolve_optional_vault_root
from app.settings.locations import read_settings_mapping
from app.config.locations import LEGACY_COMPILED_DIR, LEGACY_SYSTEM_SETTINGS, resolve_settings_file
from app.vault.layout import load_layout
from app.vault.manager import VaultContext
from app.path_utils import normalize_note_path
from app.vault.settings_service import SettingsService


@dataclass(frozen=True)
class VaultPathValue:
    value: str
    provenance: str


@dataclass(frozen=True)
class ResolvedVaultPaths:
    vault_root: Path
    settings_dir: Path
    handoff_dir: Path
    assets_dir: Path
    templates_dir: Path
    archive_dir: Path
    local_export_path: Path | None


class VaultPathResolutionError(RuntimeError):
    """Raised when vault-scoped paths cannot be resolved from the active context."""


class NoVaultSelectedError(RuntimeError):
    """Raised when a vault path helper is called without a selected vault.

    Runtime callers that previously relied on the silent ``Path("vault")``
    CWD fallback must now branch on this explicit no-vault signal instead of
    reading or writing under the current working directory (#2384).
    """


DEFAULT_SOURCES_DIR_REL = "Sources"
DEFAULT_CAPTURE_NOTE_NAME = "inbox.md"


class VaultPathResolver:
    def __init__(self, settings_service: SettingsService | None = None) -> None:
        self.settings_service = settings_service or SettingsService()

    def resolve(self, context: VaultContext) -> ResolvedVaultPaths:
        if context.status != "selected" or not context.active_vault_path or not context.settings_path:
            raise VaultPathResolutionError(
                f"vault path resolution requires a selected initialized vault; current status is {context.status}"
            )

        vault_root = Path(context.active_vault_path).expanduser()
        settings_dir = Path(context.settings_path).expanduser()
        effective = self.settings_service.effective_settings(context)

        return ResolvedVaultPaths(
            vault_root=vault_root,
            settings_dir=settings_dir,
            handoff_dir=_vault_relative_path(vault_root, effective["handoffFolder"]),
            assets_dir=_vault_relative_path(vault_root, effective["assetsFolder"]),
            templates_dir=_vault_relative_path(vault_root, effective["templatesFolder"]),
            archive_dir=_vault_relative_path(vault_root, effective["archiveFolder"]),
            local_export_path=_optional_local_path(vault_root, effective["localExportPath"].value),
        )


def _vault_relative_path(vault_root: Path, setting: Any) -> Path:
    raw = str(setting.value).strip()
    if not raw:
        raise VaultPathResolutionError(f"{setting.key} must not be empty")
    path = Path(raw).expanduser()
    if path.is_absolute():
        raise VaultPathResolutionError(f"{setting.key} must be vault-relative; absolute paths are local-only")
    resolved = (vault_root / path).resolve()
    if not _is_within(resolved, vault_root.resolve()):
        raise VaultPathResolutionError(
            f"{setting.key} resolves outside the selected vault; parent traversal is not allowed"
        )
    return vault_root / path


def _is_within(candidate: Path, root: Path) -> bool:
    """True if ``candidate`` is ``root`` itself or contained within it."""
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def _optional_local_path(vault_root: Path, value: object) -> Path | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path
    return vault_root / path


def _resolve_vault_root(vault_root: Path | None = None) -> Path:
    """Resolve the vault root for path helpers.

    An explicit ``vault_root`` always wins. Otherwise resolution defers to
    :func:`app.config.paths.resolve_optional_vault_root`, which returns ``None``
    when ``VAULT_ROOT`` is unset (no selected vault) and still raises
    :class:`VaultRootMisconfiguredError` for a set-but-missing root. The legacy
    silent ``Path("vault")`` CWD fallback is gone (#2384): a no-vault state now
    raises :class:`NoVaultSelectedError` so runtime callers skip rather than
    synthesize a CWD-relative vault.
    """
    if vault_root is not None:
        return vault_root.expanduser()
    resolved = resolve_optional_vault_root()
    if resolved is None:
        raise NoVaultSelectedError(
            "vault path resolution requires a selected vault; VAULT_ROOT is unset"
        )
    return resolved.expanduser()


def _read_system_settings(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = read_settings_mapping(path)
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _extract_paths(settings: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    raw = settings.get("paths")
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key == "sources_dir_rel" and isinstance(value, str):
                out[key] = value.strip()
            elif isinstance(value, str) and value.strip():
                out[key] = value.strip()
    for key in ("inbox_dir_rel", "runtime_dir_rel", "system_dir_rel", "sources_dir_rel"):
        if key in out:
            continue
        value = settings.get(key)
        if key == "sources_dir_rel" and isinstance(value, str):
            out[key] = value.strip()
        elif isinstance(value, str) and value.strip():
            out[key] = value.strip()
    return out


def _paths_data(vault_root: Path) -> Dict[str, str]:
    settings_path = resolve_settings_file(
        vault_root,
        "system-settings.md",
        legacy_paths=(LEGACY_SYSTEM_SETTINGS, LEGACY_COMPILED_DIR / "system-settings.yaml"),
    )
    return _extract_paths(_read_system_settings(settings_path))


def _read_sources_settings_mapping(settings_path: Path) -> Dict[str, Any]:
    """Read the Sources authority document without masking falsey YAML roots."""
    raw = settings_path.read_text(encoding="utf-8")
    if settings_path.suffix.lower() == ".md":
        if not raw.startswith("---"):
            raise ValueError(f"settings Markdown must start with YAML frontmatter: {settings_path}")
        parts = raw.split("---", 2)
        if len(parts) < 3:
            raise ValueError(f"settings Markdown frontmatter is not closed: {settings_path}")
        raw = parts[1]
    payload = yaml.safe_load(raw)
    if payload is None and not raw.strip():
        return {}
    if not isinstance(payload, dict):
        raise ValueError(f"settings document must decode into a mapping: {settings_path}")
    return payload


def _configured_sources_dir_rel(vault_root: Path) -> str | None:
    """Read the Sources setting strictly so malformed authority cannot fall back."""
    settings_path = resolve_settings_file(
        vault_root,
        "system-settings.md",
        legacy_paths=(LEGACY_SYSTEM_SETTINGS, LEGACY_COMPILED_DIR / "system-settings.yaml"),
    )
    if not settings_path.exists():
        return None
    try:
        settings = _read_sources_settings_mapping(settings_path)
    except Exception as exc:  # noqa: BLE001 - malformed authority must fail loud
        raise ValueError(f"unable to read Sources path setting from {settings_path}") from exc

    raw_paths = settings.get("paths")
    if "paths" in settings and not isinstance(raw_paths, dict):
        raise ValueError("paths must be a mapping to resolve paths.sources_dir_rel")
    if isinstance(raw_paths, dict) and "sources_dir_rel" in raw_paths:
        value = raw_paths["sources_dir_rel"]
        if not isinstance(value, str):
            raise ValueError("paths.sources_dir_rel must be a string")
        return value
    if "sources_dir_rel" in settings:
        value = settings["sources_dir_rel"]
        if not isinstance(value, str):
            raise ValueError("sources_dir_rel must be a string")
        return value
    return None


def resolve_vault_inbox_dir_rel(vault_root: Path) -> VaultPathValue:
    env_value = (os.getenv("VAULT_INBOX_DIR_REL") or "").strip()
    if env_value:
        return VaultPathValue(env_value, "env:VAULT_INBOX_DIR_REL")

    paths = _paths_data(vault_root)
    value = paths.get("inbox_dir_rel", "").strip()
    if value:
        return VaultPathValue(value, "system-settings.yaml:paths.inbox_dir_rel")

    layout = load_layout(vault_root)
    if layout.inbox_folder:
        return VaultPathValue(layout.inbox_folder, f"vault.layout.md:{layout.note_path}")

    raise ValueError(
        "inbox folder could not be resolved. Set VAULT_INBOX_DIR_REL, or ensure vault.layout.md has inbox_folder."
    )


def _validate_sources_dir_rel(value: str, *, provenance: str) -> VaultPathValue:
    raw = value.strip()
    path = PurePosixPath(raw)
    if (
        not raw
        or "\\" in raw
        or "\x00" in raw
        or path.is_absolute()
        or path.as_posix() != raw
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise ValueError("sources_dir_rel must be a normalized vault-relative path")
    return VaultPathValue(raw, provenance)


def resolve_vault_sources_dir_rel(vault_root: Path) -> VaultPathValue:
    """Resolve the selected vault's sensor/acquisition Sources root.

    Explicit environment configuration wins, followed by the selected vault's
    ``system-settings`` paths block, then the packaged default. Unlike the
    legacy inbox resolver, the Sources root has a safe packaged default so
    newly initialized vaults can use the acquisition writers immediately.
    """
    if "VAULT_SOURCES_DIR_REL" in os.environ:
        return _validate_sources_dir_rel(
            os.environ["VAULT_SOURCES_DIR_REL"],
            provenance="env:VAULT_SOURCES_DIR_REL",
        )

    configured = _configured_sources_dir_rel(vault_root)
    if configured is not None:
        return _validate_sources_dir_rel(
            configured,
            provenance="system-settings.yaml:paths.sources_dir_rel",
        )

    try:
        from app.settings.default_vault_layout import load_default_vault_layout

        payload = load_default_vault_layout()
        default_paths = payload.get("paths")
        if isinstance(default_paths, dict):
            packaged = default_paths.get("sources_dir_rel")
            if isinstance(packaged, str) and packaged.strip():
                return _validate_sources_dir_rel(
                    packaged,
                    provenance="default-vault-layout.yaml:paths.sources_dir_rel",
                )
    except Exception:
        pass

    return VaultPathValue(DEFAULT_SOURCES_DIR_REL, "packaged-default:Sources")


def resolve_vault_system_dir_rel(vault_root: Path) -> VaultPathValue:
    env_value = (os.getenv("VAULT_SYSTEM_DIR_REL") or "").strip()
    if env_value:
        return VaultPathValue(env_value, "env:VAULT_SYSTEM_DIR_REL")

    paths = _paths_data(vault_root)
    value = paths.get("system_dir_rel", "").strip()
    if value:
        return VaultPathValue(value, "system-settings.yaml:paths.system_dir_rel")

    layout = load_layout(vault_root)
    if layout.system_folder:
        return VaultPathValue(layout.system_folder, f"vault.layout.md:{layout.note_path}")

    raise ValueError(
        "System folder could not be resolved. Set VAULT_SYSTEM_DIR_REL, or ensure vault.layout.md has system_folder."
    )


def resolve_vault_runtime_dir_rel(vault_root: Path) -> VaultPathValue:
    env_value = (os.getenv("VAULT_RUNTIME_DIR_REL") or "").strip()
    if env_value:
        return VaultPathValue(env_value, "env:VAULT_RUNTIME_DIR_REL")

    paths = _paths_data(vault_root)
    value = paths.get("runtime_dir_rel", "").strip()
    if value:
        return VaultPathValue(value, "system-settings.yaml:paths.runtime_dir_rel")

    layout = load_layout(vault_root)
    fm: dict[str, Any]
    try:
        raw = layout.note_path.read_text(encoding="utf-8")
    except Exception:
        raw = ""
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) >= 3:
            try:
                fm = yaml.safe_load(parts[1]) or {}
            except Exception:
                fm = {}
            if isinstance(fm, dict):
                value2 = fm.get("runtime_dir_rel")
                if isinstance(value2, str) and value2.strip():
                    return VaultPathValue(value2.strip(), f"vault.layout.md:{layout.note_path}")

    raise ValueError(
        "Runtime folder could not be resolved. Set VAULT_RUNTIME_DIR_REL or configure paths.runtime_dir_rel in system-settings.yaml."
    )


def get_vault_inbox_dir_rel(vault_root: Path | None = None) -> str:
    root = _resolve_vault_root(vault_root)
    return resolve_vault_inbox_dir_rel(root).value


def get_vault_capture_note_rel(vault_root: Path | None = None) -> str:
    """Resolve the effective capture note using the capture endpoint's precedence."""
    override = (os.getenv("VAULT_CAPTURE_NOTE_REL") or "").strip()
    if override:
        return normalize_note_path(override)
    root = _resolve_vault_root(vault_root)
    inbox_rel = get_vault_inbox_dir_rel(root)
    return normalize_note_path((Path(inbox_rel) / DEFAULT_CAPTURE_NOTE_NAME).as_posix())


def get_vault_sources_dir_rel(vault_root: Path | None = None) -> str:
    root = _resolve_vault_root(vault_root)
    return resolve_vault_sources_dir_rel(root).value


def get_vault_system_dir_rel(vault_root: Path | None = None) -> str:
    root = _resolve_vault_root(vault_root)
    return resolve_vault_system_dir_rel(root).value


def _default_system_dir_rel() -> str:
    """The packaged default system folder name.

    Used as a graceful fallback for runtime paths that must keep working on a
    vault that was created by ``initialize_vault`` and carries only
    ``settings/*.md`` (no ``vault.layout.md`` / ``system-settings.yaml``).
    Importing lazily avoids a hard dependency on the layout/settings packages at
    module import time.
    """

    try:
        from app.settings.default_vault_layout import load_default_vault_layout

        payload = load_default_vault_layout()
        layout = payload.get("layout")
        if isinstance(layout, dict):
            value = layout.get("system_folder")
            if isinstance(value, str) and value.strip():
                return value.strip()
        paths = payload.get("paths")
        if isinstance(paths, dict):
            value = paths.get("system_dir_rel")
            if isinstance(value, str) and value.strip():
                return value.strip()
    except Exception:
        pass
    return "_system"


def resolve_vault_system_dir_rel_or_default(vault_root: Path | None = None) -> str:
    """Resolve the vault system dir, degrading to the packaged default.

    The deterministic resolver raises when a vault carries no layout note,
    ``system-settings.yaml``, or env override. The Contextual Relevance Engine
    runs on a default-on background tick that must not raise on a freshly
    ``initialize_vault``-created vault, so it resolves through this helper and
    falls back to the packaged default system folder instead of raising.
    """

    root = _resolve_vault_root(vault_root)
    try:
        return resolve_vault_system_dir_rel(root).value
    except FileNotFoundError:
        return _default_system_dir_rel()


def get_vault_runtime_dir_rel(vault_root: Path | None = None) -> str:
    root = _resolve_vault_root(vault_root)
    return resolve_vault_runtime_dir_rel(root).value


__all__ = [
    "NoVaultSelectedError",
    "ResolvedVaultPaths",
    "VaultPathResolutionError",
    "VaultPathResolver",
    "VaultPathValue",
    "get_vault_inbox_dir_rel",
    "get_vault_sources_dir_rel",
    "get_vault_runtime_dir_rel",
    "get_vault_system_dir_rel",
    "resolve_vault_inbox_dir_rel",
    "resolve_vault_sources_dir_rel",
    "get_vault_capture_note_rel",
    "resolve_vault_runtime_dir_rel",
    "resolve_vault_system_dir_rel",
    "resolve_vault_system_dir_rel_or_default",
]
