from app.knowledge.contracts import KnowledgePort, NoteLocator, SearchHit, WriteReceipt
from app.knowledge.errors import (
    KnowledgeCapabilityError,
    KnowledgeConfigError,
    KnowledgeDependencyError,
    KnowledgeError,
    KnowledgeWriteConflict,
)
from app.knowledge.health import ObsidianDependencyStatus, obsidian_dependency_status
from app.knowledge.obsidian_cli_scope import has_valid_vault_scope, scoped_cli_args
from app.knowledge.references import build_obsidian_advanced_uri
from app.knowledge.service import resolve_knowledge_port
from app.knowledge.settings import KnowledgeAdapter, KnowledgeSettings, load_knowledge_settings
from app.knowledge.adapters import FsVaultAdapter, ObsidianCliAdapter
from app.knowledge.locators import make_note_locator, make_note_locator_from_absolute, normalize_note_path
from app.knowledge.listing import KnowledgeNote, KnowledgeNotePage, iter_note_files, list_notes
from app.knowledge.multiwriter import NoteClass, WriteOperation, classify_note, conflict_artifact_path, is_conflict_artifact
from app.knowledge.vault_identity import resolve_obsidian_vault_name
from app.knowledge.write_ops import (
    advanced_uri_from_vault_path,
    append_note_relative,
    default_vault_root_for_path,
    read_note_text_with_version,
    write_note_from_absolute,
    write_note_relative,
)

__all__ = [
    "KnowledgeAdapter",
    "KnowledgeCapabilityError",
    "KnowledgeConfigError",
    "KnowledgeDependencyError",
    "KnowledgeError",
    "KnowledgePort",
    "KnowledgeNote",
    "KnowledgeNotePage",
    "KnowledgeSettings",
    "KnowledgeWriteConflict",
    "NoteClass",
    "NoteLocator",
    "FsVaultAdapter",
    "ObsidianCliAdapter",
    "ObsidianDependencyStatus",
    "SearchHit",
    "WriteReceipt",
    "WriteOperation",
    "build_obsidian_advanced_uri",
    "advanced_uri_from_vault_path",
    "has_valid_vault_scope",
    "load_knowledge_settings",
    "make_note_locator",
    "make_note_locator_from_absolute",
    "normalize_note_path",
    "obsidian_dependency_status",
    "append_note_relative",
    "default_vault_root_for_path",
    "read_note_text_with_version",
    "classify_note",
    "conflict_artifact_path",
    "is_conflict_artifact",
    "iter_note_files",
    "list_notes",
    "resolve_obsidian_vault_name",
    "resolve_knowledge_port",
    "scoped_cli_args",
    "write_note_from_absolute",
    "write_note_relative",
]
