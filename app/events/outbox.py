"""Lazy compatibility exports for the diagnostic outbox reader.

New callers use :mod:`app.outbox.diagnostics`; this module remains so older
health, CLI and receipt callers do not accidentally become a second source of
JSONL semantics during the migration. The lazy lookup preserves the foundation
package's import boundary while keeping the legacy names source-compatible.
"""

from importlib import import_module


_EXPORTS = (
    "INDEX_OUTBOX_PATH",
    "append_diagnostic_record",
    "default_outbox_path",
    "diagnostic_records",
    "event_name",
    "latest_trace_story",
    "normalize_timestamp",
    "read_jsonl",
    "read_outbox",
)


def __getattr__(name: str):
    if name not in _EXPORTS:
        raise AttributeError(name)
    return getattr(import_module("app.outbox.diagnostics"), name)

__all__ = [
    *_EXPORTS,
]
