"""Process-local readback of the last resolved store backend, without probing."""

from app.db.dsn import resolve_dsn
import os

_last_resolved_backend: tuple[str, str, str] | None = None


def record_store_backend_resolution(override: str, dsn: str, backend: str) -> None:
    global _last_resolved_backend
    _last_resolved_backend = (override, dsn, backend)


def clear_store_backend_hint() -> None:
    global _last_resolved_backend
    _last_resolved_backend = None


def resolved_store_backend_hint() -> str | None:
    """Return the current store backend only if it is already known without probing."""
    override = (os.getenv("STORE_BACKEND") or "").strip().lower()
    dsn = resolve_dsn()
    if _last_resolved_backend is None:
        return None
    cached_override, cached_dsn, backend = _last_resolved_backend
    if (cached_override, cached_dsn) != (override, dsn):
        return None
    return backend
