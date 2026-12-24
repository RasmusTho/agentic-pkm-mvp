"""Lossless body edits for human-authored Markdown notes."""

from __future__ import annotations

import re


class UnsafeBodyEdit(ValueError):
    """The edit could introduce or discard note metadata."""


# Use physical lines only. A Unicode separator inside a YAML value must not
# turn the following text into a closing delimiter.
_LINE = re.compile(r"([^\r\n]*)(\r\n|\r|\n|\Z)")


def _looks_like_header(text: str) -> bool:
    start = text.lstrip().lstrip("\ufeff").lstrip()
    if not start.startswith("---"):
        return False
    # Some identity readers split on the token even without a line break.
    return start[3:4].isspace() or len(start) == 3 or "---" in start[3:]


def replace_note_body(original: str, replacement: str) -> str:
    """Replace only the body, without parsing or re-serializing YAML."""
    if _looks_like_header(replacement):
        raise UnsafeBodyEdit("Body edits cannot introduce frontmatter.")
    if not _looks_like_header(original):
        return replacement if replacement.endswith("\n") else replacement + "\n"

    lines = _LINE.finditer(original)
    opening = next(lines)
    if opening[1].removeprefix("\ufeff").rstrip(" \t") != "---":
        raise UnsafeBodyEdit("Ambiguous opening frontmatter delimiter.")

    for line in lines:
        if line[1].strip() != "---":
            continue
        if line[1].rstrip(" \t") != "---":
            # An indented marker could belong to a multiline YAML scalar.
            raise UnsafeBodyEdit("Ambiguous closing frontmatter delimiter.")
        prefix = original[: line.end()]
        if not line[2] and replacement:
            # At EOF keep the delimiter on its own line.
            prefix += opening[2]
        return prefix + replacement

    raise UnsafeBodyEdit("Missing closing frontmatter delimiter.")
