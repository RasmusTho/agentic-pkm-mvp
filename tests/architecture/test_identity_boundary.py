from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_knowledge_owns_document_identity() -> None:
    knowledge_root = REPO_ROOT / "app" / "knowledge"
    forbidden = {"app.services.artifact_identity", "app.services.note_uuid"}
    offenders = [
        path.relative_to(REPO_ROOT).as_posix()
        for path in knowledge_root.rglob("*.py")
        if _imports(path) & forbidden
    ]
    assert offenders == [], f"Knowledge has reverse imports into generic identity services: {offenders}"

    artifact_compat = REPO_ROOT / "app" / "services" / "artifact_identity.py"
    uuid_compat = REPO_ROOT / "app" / "services" / "note_uuid.py"
    assert "app.knowledge.artifact_identity" in _imports(artifact_compat)
    assert "app.knowledge.note_uuid" in _imports(uuid_compat)
    assert "def resolve_note_artifact_identity" not in artifact_compat.read_text(encoding="utf-8")
    assert "def ensure_note_uuid" not in uuid_compat.read_text(encoding="utf-8")

    placement = (REPO_ROOT / "app" / "knowledge" / "placement.py").read_text(encoding="utf-8")
    semantic = (REPO_ROOT / "app" / "knowledge" / "semantic.py").read_text(encoding="utf-8")
    workspace = (REPO_ROOT / "app" / "api" / "routes" / "companion.py").read_text(encoding="utf-8")
    assert "inspect_note_artifact_identity" in placement
    assert "inspect_note_artifact_identity" in semantic
    assert "inspect_note_artifact_identity" in workspace
    assert "heal_missing_uuid" not in workspace
