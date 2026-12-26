"""Shared failure classification for dispatch and embedding retries."""

from __future__ import annotations

import errno
from collections.abc import Iterator
from enum import Enum


class DispatchFailure(str, Enum):
    TRANSIENT = "transient"
    INDETERMINATE = "indeterminate"
    PERMANENT = "permanent"


_TRANSIENT_OS_ERRNOS = {
    errno.ECONNABORTED,
    errno.ECONNREFUSED,
    errno.ECONNRESET,
    errno.EHOSTDOWN,
    errno.EHOSTUNREACH,
    errno.ENETDOWN,
    errno.ENETRESET,
    errno.ENETUNREACH,
    errno.ETIMEDOUT,
}
_TRANSIENT_DB_ERROR_NAMES = {
    "AdminShutdown",
    "CannotConnectNow",
    "ConnectionDoesNotExist",
    "ConnectionException",
    "ConnectionFailure",
    "CrashShutdown",
    "DatabaseDropped",
    "InterfaceError",
    "OperationalError",
    "ProtocolViolation",
    "QueryCanceled",
    "SQLClientUnableToEstablishSQLConnection",
    "SQLServerRejectedEstablishmentOfSQLConnection",
    "TransactionResolutionUnknown",
}
_TRANSIENT_NETWORK_ERROR_NAMES = {
    "ConnectError",
    "ConnectTimeout",
    "ConnectionError",
    "MaxRetryError",
    "NetworkError",
    "NewConnectionError",
    "PoolTimeout",
    "ProxyError",
    "ReadError",
    "ReadTimeout",
    "Timeout",
    "TimeoutException",
    "TransportError",
    "WriteError",
}
_TRANSIENT_NETWORK_MODULE_PREFIXES = ("httpx", "requests", "urllib3")
_TRANSIENT_HTTP_STATUS_CODES = {408, 429}



def _iter_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    pending = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        for nested in (current.__cause__, current.__context__):
            if nested is not None:
                pending.append(nested)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)


def _matches_error_name(
    exc: BaseException,
    *,
    module_prefixes: tuple[str, ...],
    names: set[str],
) -> bool:
    for cls in type(exc).__mro__:
        module = getattr(cls, "__module__", "")
        name = getattr(cls, "__name__", "")
        if name in names and module.startswith(module_prefixes):
            return True
    return False


def _http_status_code(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    raw_status = getattr(response, "status_code", None)
    if raw_status is None:
        return None
    try:
        return int(raw_status)
    except (TypeError, ValueError):
        return None


def classify_dispatch_failure(exc: BaseException) -> DispatchFailure:
    """Classify a failure without allowing a sent request to be retried."""
    chain = tuple(_iter_exception_chain(exc))
    if any(getattr(current, "indeterminate", False) is True for current in chain):
        return DispatchFailure.INDETERMINATE
    for current in chain:
        # App-local transient errors mark themselves with `is_transient = True`:
        # provider adapters (e.g. GeminiTransientError for HTTP 429/5xx, re-raised
        # from the consumer path with dead_letter_on_exhaustion=False) and
        # app.db.errors.StoreSchemaMissingError (KERNEL-04 #2766: store migrations
        # not applied yet on a fresh stack — boot-ordering, crash-retry under
        # supervision, never dead-letter). These carry no httpx response/chain, so
        # without this the worker would poison-count and dead-letter a transient
        # outage instead of keeping the row pending for retry (at-least-once
        # durability). The marker protocol (not isinstance) keeps the worker free
        # of app.db/app.stores imports, which layering guards forbid
        # (tests/guard/test_no_direct_db_imports.py,
        # tests/architecture/test_deprecated_store_callers.py).
        if getattr(current, "is_transient", None) is True:
            return DispatchFailure.TRANSIENT
        if isinstance(current, (ConnectionError, TimeoutError)):
            return DispatchFailure.TRANSIENT
        if isinstance(current, OSError) and current.errno in _TRANSIENT_OS_ERRNOS:
            return DispatchFailure.TRANSIENT
        if _matches_error_name(
            current,
            module_prefixes=("psycopg",),
            names=_TRANSIENT_DB_ERROR_NAMES,
        ):
            return DispatchFailure.TRANSIENT
        if _matches_error_name(
            current,
            module_prefixes=_TRANSIENT_NETWORK_MODULE_PREFIXES,
            names=_TRANSIENT_NETWORK_ERROR_NAMES,
        ):
            return DispatchFailure.TRANSIENT
        status_code = _http_status_code(current)
        is_network_module = type(current).__module__.startswith(_TRANSIENT_NETWORK_MODULE_PREFIXES)
        if status_code is not None and is_network_module:
            if status_code >= 500 or status_code in _TRANSIENT_HTTP_STATUS_CODES:
                return DispatchFailure.TRANSIENT
    return DispatchFailure.PERMANENT
