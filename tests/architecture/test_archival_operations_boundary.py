"""Architecture checks for the archival operations/Heimdal boundary."""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_operations_use_archive_contract() -> None:
    source = (ROOT / "app/operations/archival_operations.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }

    assert "app.heimdal.local_archive" in imported_modules
    assert "app.ops.heimdal_cold_volume" not in imported_modules
    assert "ArchiveVolumeRefusedError" in source
    assert "ArchiveDegradedError" in source
