"""Bounded Compose dotenv value parsing shared by runtime and inventory paths."""

from __future__ import annotations

import re
from collections.abc import Mapping


RUNTIME_ENV_INPUT_KEYS = (
    "RUNTIME_ENV_PATH", "NO_VAULT_MODE", "VAULT_ROOT", "DISPATCHER_HOST_STATE_DIR",
    "PKM_ENVIRONMENT", "ENVIRONMENT", "CHANNEL", "PKM_CHANNEL", "COMPOSE_PROJECT_NAME", "SIGNBOARD_ROOT",
    "LOCAL_UID", "LOCAL_GID", "DATABASE_URL", "DB_DSN", "API_KEY", "OPENAI_API_KEY",
    "LLM_PROVIDER", "OPENAI_BASE", "OPENAI_BASE_URL",
    "OLLAMA_MODEL",
    "OLLAMA_EMBED_MODEL", "EMBED_MODEL", "EMBED_MAX_INPUT_CHARS",
    "WATCHER_AUTO_EXEC", "WATCHER_STATE_DIR", "WATCHER_STOP_FILE", "WATCHER_SCOPE_GLOB",
    "VAULT_LAYOUT_NOTE_REL", "VAULT_SYSTEM_DIR_REL", "VAULT_INBOX_DIR_REL", "VAULT_DESK_DIR_REL",
    "TTS_ENABLED", "TTS_HOST_ROOT", "DEVUI_VM102_RECEIPT_HOST_DIR",
    "HEIMDAL_CAPTURE_WATCH_DIR", "HEIMDAL_RAW_READ_ALLOWLIST", "HEIMDAL_CAPTURE_INTERVAL_SECONDS",
)

VAULT_LAYOUT_INPUT_KEYS = frozenset({
    "VAULT_LAYOUT_NOTE_REL", "VAULT_SYSTEM_DIR_REL", "VAULT_INBOX_DIR_REL",
    "VAULT_DESK_DIR_REL", "WATCHER_SCOPE_GLOB",
})


def require_single_line(value: str) -> str:
    """Reject every separator recognized by str.splitlines before transformation."""
    if any(separator in value for separator in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"):
        raise ValueError("multiline runtime env value")
    return value


def validate_runtime_inputs(values: Mapping[str, str], *, defer_vault_layout: bool = False) -> None:
    """Validate original values before launchers normalize or render them."""
    for key in runtime_input_keys(values, defer_vault_layout=defer_vault_layout):
        if key in values:
            try:
                require_single_line(values[key])
            except ValueError:
                raise ValueError(f"multiline {key}") from None


def runtime_input_keys(values: Mapping[str, str], *, defer_vault_layout: bool = False) -> tuple[str, ...]:
    # The exporter validates the Ollama model when selected. Explicit operator
    # context is validated separately before defaults are loaded.
    unused = {"OLLAMA_MODEL"}
    # Idle exports never emit vault layout or watcher scope values.
    if defer_vault_layout or values.get("NO_VAULT_MODE") == "1":
        unused.update(VAULT_LAYOUT_INPUT_KEYS)
    return tuple(key for key in RUNTIME_ENV_INPUT_KEYS if key not in unused)


def _decode_double_quoted(value: str) -> str:
    decoded: list[str] = []
    escaped = False
    for character in value:
        if escaped:
            if character in {'"', "\\"}:
                decoded.append(character)
            else:
                decoded.extend(("\\", character))
            escaped = False
        elif character == "\\":
            escaped = True
        else:
            decoded.append(character)
    if escaped:
        decoded.append("\\")
    # Compose consumes $$ as one literal dollar in double-quoted env values.
    # This bounded reader does not expand caller-dependent variable references.
    return "".join(decoded).replace("$$", "$")


def compose_env_literal(value: str) -> str:
    """Encode literal caller data for ordinary Compose env-file consumers."""
    require_single_line(value)
    if (
        value != value.strip()
        or value[:1] in {"'", '"'}
        or "$" in value
        or re.search(r"\s+#", value)
    ):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
        return '"' + escaped + '"'
    return value


def compose_env_value(raw_value: str) -> str:
    """Parse the bounded dotenv value forms accepted by the Compose launcher."""

    value = raw_value.strip()
    if value[:1] in {"'", '"'}:
        quote = value[0]
        escaped = False
        for index in range(1, len(value)):
            character = value[index]
            if quote == '"' and escaped:
                escaped = False
                continue
            if quote == '"' and character == "\\":
                escaped = True
                continue
            if character != quote:
                continue
            suffix = value[index + 1 :].lstrip()
            if not suffix or suffix.startswith("#"):
                quoted = value[1:index]
                return _decode_double_quoted(quoted) if quote == '"' else quoted
            break
        return value
    comment = re.search(r"[ \t]+#", value)
    if comment:
        value = value[: comment.start()].rstrip()
    return value
