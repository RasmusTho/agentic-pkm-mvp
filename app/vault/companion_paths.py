"""Which vault paths belong to system-owned companion notes."""
from __future__ import annotations

from pathlib import Path

from app.vault.paths import resolve_vault_system_dir_rel_or_default

LEGACY_COMPANIONS_DIR = Path("_system/companions")


def is_companion_path(
    path: Path, vault_root: Path | None = None, *, configured_system_dir: Path | str | None = None
) -> bool:
    """Whether a locator belongs to the retained companion continuity set.

    Accept vault-relative paths and absolute paths inside the bound vault,
    including missing files during deletion/replay. Exclude only canonical and
    legacy companion subtrees, preserving ordinary system-folder sources.
    """
    directories = [LEGACY_COMPANIONS_DIR]
    if vault_root is not None:
        root = vault_root.expanduser().resolve()
        candidate = path if path.is_absolute() else root / path
        system_dir = (
            configured_system_dir
            if configured_system_dir is not None
            else resolve_vault_system_dir_rel_or_default(root)
        )
        directories.append(Path(system_dir) / "companions")
        # Preserve the lexical system-owned boundary even for a missing file
        # or a symlink. An ordinary symlink to a companion is excluded too.
        relative: Path | None
        try:
            relative = candidate.relative_to(root)
        except ValueError:
            relative = None
        if relative is not None and any(relative.is_relative_to(directory) for directory in directories):
            return True
        try:
            path = candidate.resolve().relative_to(root)
        except (OSError, ValueError):
            return False
    else:
        if path.is_absolute():
            return False
        if configured_system_dir is not None:
            directories.append(Path(configured_system_dir) / "companions")
    return any(path.is_relative_to(directory) for directory in directories)
