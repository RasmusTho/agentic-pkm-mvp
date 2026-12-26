"""Bounded, redacted tail of a failed deploy's output (#6878).

The supervisor keeps the deploy script's raw streams private and journals only fixed codes. A
fixed code says where a deploy failed, not why. This module turns the end of the failing
command's stderr into a short list of lines that is safe to keep on the host for the
operation. It keeps the last lines, which hold the failing step's messages and the service log
tails the script prints before a rollback.

Redaction is deliberately broad, because the text can come from anything the script ran,
container logs included. It removes every ``NAME=value`` value, secret-like ``key: value``
pairs, URL user info, database DSNs, known token shapes and other long opaque strings. Git SHAs
and ``sha256:`` digests are kept because they identify what was deployed. The script never
cuts a line inside a word, so no partial secret reaches this module (#6878).
"""

from __future__ import annotations

import re

MAX_LINES = 200
MAX_LINE_CHARS = 240
MAX_TOTAL_CHARS = 24_000
REDACTED = "[redacted]"

_MARKER_PREFIX = "YGGDRASIL_DEPLOY_"
# The script's own diagnostics use these keys for fixed codes; a short code value is kept.
_CODE_KEYS = frozenset({
    "stage", "class", "status", "step", "reason", "channel", "service", "checkpoint",
    "command", "output", "request", "receipt", "enabled", "path_class",
})
_CODE_VALUE = re.compile(r"[a-z0-9_.:-]{1,64}")
# A value runs across adjacent quoted and unquoted parts, as a shell joins them
# (``'a'\\''b'``), and a double-quoted part ends only at an unescaped quote. Nothing of a
# value is left behind after its first quote.
_VALUE = r"((?:\"(?:[^\"\\]|\\.)*\"?|'[^']*'?|\\.|[^\s'\"\\])+)"
_ASSIGNMENT = re.compile(r"\b([A-Za-z_][A-Za-z0-9_.-]*)=" + _VALUE)
_SECRET_PAIR = re.compile(
    r"(?i)\b([\w.-]*(?:password|passwd|secret|token|api[_-]?key|authorization|bearer|dsn|"
    r"credential|private[_-]?key|key|cookie)[\w.-]*)([\"']?\s*(?:=>?|:)\s*)" + _VALUE
)
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")
_DSN = re.compile(r"(?i)\b(postgres(?:ql)?|mysql|redis|amqp|mongodb(?:\+srv)?)://\S+")
_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")
_TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}|"
    r"xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
    r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,})"
)
_OPAQUE = re.compile(r"(?<![A-Za-z0-9+/_:-])[A-Za-z0-9+/_-]{32,}={0,2}(?![A-Za-z0-9+/_-])")
# Git SHAs and container IDs. A 64-hex value is kept only as a ``sha256:`` digest: secret
# keys are often 64 hex characters too.
_HEX_IDENTITY = re.compile(r"[0-9a-f]{40}|[0-9a-f]{12}")


def _keep_opaque(match: re.Match[str]) -> str:
    text = match.group(0)
    if _HEX_IDENTITY.fullmatch(text) or match.string[max(0, match.start() - 7):match.start()] == "sha256:":
        return text
    return REDACTED


def _assignment(match: re.Match[str]) -> str:
    name = match.group(1)
    if name.startswith(_MARKER_PREFIX) or (
        name in _CODE_KEYS and _CODE_VALUE.fullmatch(match.group(2))
    ):
        return match.group(0)
    return f"{name}={REDACTED}"


def redact_line(line: str) -> str:
    """Return one printable, bounded line with every value that may be private removed."""
    text = "".join(ch if ch.isprintable() else "?" for ch in line)
    text = _DSN.sub(lambda m: f"{m.group(1)}://{REDACTED}", text)
    text = _USERINFO.sub(lambda m: f"{m.group(1)}{REDACTED}@", text)
    text = _BEARER.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    text = _SECRET_PAIR.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    text = _ASSIGNMENT.sub(_assignment, text)
    text = _TOKEN.sub(REDACTED, text)
    text = _OPAQUE.sub(_keep_opaque, text)
    if len(text) > MAX_LINE_CHARS:
        text = text[:MAX_LINE_CHARS] + "..."
    return text


def redacted_tail(stderr: str) -> list[str]:
    """The last lines of ``stderr``, redacted and bounded in count and total size."""
    if type(stderr) is not str:
        return []
    lines = [redact_line(line) for line in stderr.splitlines() if line.strip()][-MAX_LINES:]
    total = 0
    kept: list[str] = []
    for line in reversed(lines):
        total += len(line) + 1
        if total > MAX_TOTAL_CHARS:
            break
        kept.append(line)
    kept.reverse()
    return kept
