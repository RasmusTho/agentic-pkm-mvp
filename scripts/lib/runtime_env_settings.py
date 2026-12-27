"""Read the legacy provider fallback when PyYAML is unavailable."""

from __future__ import annotations

import re
from pathlib import Path


UNSUPPORTED_SCALAR = object()


def read_simple_provider_chat(body: str) -> dict[str, object]:
    """Read plain chat scalars, deferring unsupported values until used."""
    values: dict[str, object] = {}
    chat_indent: int | None = None
    continuation_indent: int | None = None
    previous_key: str | None = None
    for raw in body.split("\n"):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if continuation_indent is not None:
            if indent > continuation_indent:
                if previous_key is not None:
                    values[previous_key] = UNSUPPORTED_SCALAR
                continue
            continuation_indent = None
        key, separator, value = raw.strip(" ").partition(":")
        if key.strip() == "default_chat" and separator:
            chat_indent = indent
            continue
        if chat_indent is not None and indent <= chat_indent:
            chat_indent = None
        key = key.strip()
        if chat_indent is None or not separator or key not in {"kind", "model", "base_url"}:
            continue
        value = value.strip(" \t")
        unsupported = value.startswith(("|", ">", "&", "!", "*")) or (value.startswith('"') and "\\" in value)
        if value[:1] in {"'", '"'}:
            end = value.find(value[0], 1)
            if end < 0 or (value[end + 1:].strip() and not value[end + 1:].lstrip().startswith("#")):
                unsupported = True
            elif not unsupported:
                value = value[1:end]
        else:
            value = value.split(" #", 1)[0].rstrip(" \t")
        values[key] = UNSUPPORTED_SCALAR if unsupported else value
        continuation_indent = indent
        previous_key = key
    return values


def read_provider_chat(path: Path) -> dict[str, object]:
    """Read the selected chat fallback using the same scalar rules for both outputs."""
    try:
        text = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeError):
        return {}
    match = re.search(r"```yaml settings\s*(.*?)```", text, re.S)
    if not match:
        return {}
    try:
        import yaml
    except ModuleNotFoundError:
        return read_simple_provider_chat(match.group(1))
    # Preserve scalar spelling while retaining YAML's merge keys.
    class TextLoader(yaml.SafeLoader):
        yaml_implicit_resolvers = {
            key: [(tag, pattern) for tag, pattern in resolvers
                  if tag == "tag:yaml.org,2002:merge"]
            for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
        }

    try:
        payload = yaml.load(match.group(1), Loader=TextLoader)
    except Exception:
        # Explicit YAML tags can also raise ordinary constructor errors.
        return read_simple_provider_chat(match.group(1))
    llm = payload.get("llm") if isinstance(payload, dict) else None
    chat = llm.get("default_chat") if isinstance(llm, dict) else None
    return chat if isinstance(chat, dict) else {}
