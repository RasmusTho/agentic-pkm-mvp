"""Legacy settings-location imports and settings document decoding.

Location rules are owned by app.config.locations. These exports preserve the
historical public import path for external callers.
"""

from pathlib import Path

import yaml

from app.config.locations import (
    CANONICAL_SETTINGS_DIR_NAME,
    LEGACY_COMPILED_DIR,
    LEGACY_HEALTH_SETTINGS,
    LEGACY_SYSTEM_SETTINGS,
    LEGACY_SYSTEM_SETTINGS_DIR,
    canonical_settings_root,
    contained_settings_path,
    resolve_compiled_sources,
    resolve_settings_file,
)

def read_settings_mapping(path: Path) -> dict[str, object]:
    """Read canonical Markdown frontmatter or a legacy YAML mapping."""

    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".md":
        if not raw.startswith("---"):
            raise ValueError(f"settings Markdown must start with YAML frontmatter: {path}")
        parts = raw.split("---", 2)
        if len(parts) < 3:
            raise ValueError(f"settings Markdown frontmatter is not closed: {path}")
        raw = parts[1]
    payload = yaml.safe_load(raw) or {}
    if not isinstance(payload, dict):
        raise ValueError(f"settings document must decode into a mapping: {path}")
    return payload


__all__ = [
    "CANONICAL_SETTINGS_DIR_NAME",
    "LEGACY_COMPILED_DIR",
    "LEGACY_HEALTH_SETTINGS",
    "LEGACY_SYSTEM_SETTINGS",
    "LEGACY_SYSTEM_SETTINGS_DIR",
    "canonical_settings_root",
    "contained_settings_path",
    "resolve_compiled_sources",
    "resolve_settings_file",
    "read_settings_mapping",
]
