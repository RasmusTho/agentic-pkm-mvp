"""Bounded Compose dotenv value parsing shared by runtime and inventory paths."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path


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
    # Preserve the existing bounded decoding used outside channel pins.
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


_CHANNEL_ASSIGNMENT = re.compile(
    r"^[^\S\n]*(?:export[^\S\n]+)?([\w.\[\]-]+)[^\S\n]*[=:](.*)", re.S
)
_CHANNEL_BARE_KEY = re.compile(r"^[^\S\n]*(?:export[^\S\n]+)?([\w.\[\]-]+)[^\S\n]*$")
_PIN_IMAGE_KEYS = frozenset({
    "APP_IMAGE_REPOSITORY", "APP_IMAGE_TAG", "APP_IMAGE_DIGEST_SUFFIX", "DEPLOY_ACTIVATION_SCOPE",
})
_PIN_CONTROL_KEYS = _PIN_IMAGE_KEYS | {
    "MVR03_PRINCIPAL_LOOPBACK_LISTENER", "MVR03_PRINCIPAL_CUTOVER", "MVR06_BACKGROUND_CUTOVER",
    "DESIGN_HANDOFF_APP_LOCAL_SETTINGS",
    "WATCHER_RUNTIME_ENV_FILE", "LLM_PROVIDER", "VAULT_HOST_ROOT", "DATABASE_URL", "DB_DSN",
    "DEVUI_VM102_RECEIPT_HOST_DIR", "YOUTUBE_RUNTIME_ENV_FILE_API", "YOUTUBE_RUNTIME_ENV_FILE_WATCHER",
}
_PIN_INVENTORY_KEYS = frozenset({
    "VAULT_HOST_ROOT", "VAULT_ROOT", "VAULT_ROOT_DEV", "VAULT_ROOT_TEST", "VAULT_ROOT_PROD",
    "WATCHER_VAULT_PATH", "WATCHER_RUNTIME_ENV_FILE", "DESIGN_HANDOFF_APP_LOCAL_SETTINGS",
})
_PIN_PROTECTED_KEYS = _PIN_CONTROL_KEYS | _PIN_INVENTORY_KEYS | {
    "POSTGRES_PASSWORD", "PGPASSWORD", "PGPASSFILE", "PGSERVICE", "PGSERVICEFILE",
    "INSTANCE_OWNERSHIP_HOST_STATE_DIR",
}


_COMPOSE_QUOTE_PREFIX = " \t\r\v\f\x85\u00a0"
_COMPOSE_QUOTE_SUFFIX = _COMPOSE_QUOTE_PREFIX + "\n\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"


def _channel_value_boundary(value: str) -> tuple[bool, str]:
    # Compose recognizes a narrower set of whitespace before an opening quote
    # than before a comment following a closing quote.
    unprefixed = value.lstrip(_COMPOSE_QUOTE_PREFIX)
    if unprefixed[:1] not in {"'", '"'}:
        comment = re.search(r"[ \t]+#", value)
        return True, value[:comment.start()] if comment else value
    start = len(value) - len(unprefixed)
    quote, escaped = value[start], False
    for index in range(start + 1, len(value)):
        char = value[index]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == quote:
            suffix = value[index + 1:].lstrip(_COMPOSE_QUOTE_SUFFIX)
            if suffix and not suffix.startswith("#"):
                raise ValueError("invalid channel record")
            return True, value[:index + 1] if suffix.startswith("#") else value
    return False, value


def _channel_quote_closed(value: str) -> bool:
    return _channel_value_boundary(value)[0]


def _invalid_channel_control(value: str) -> bool:
    return any(
        (ord(char) < 32 and char != "\t") or ord(char) == 127 or char in "\x85\u2028\u2029"
        for char in value
    )


def channel_records(text: str) -> list[tuple[str | None, str | None, str]]:
    """Keep quoted channel records intact, including their original bytes after decoding."""
    # NUL cannot be carried into a process environment. Other control bytes
    # may be literal data in unrelated records or comments.
    if "\0" in text:
        raise ValueError("invalid channel record")
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])
    records: list[tuple[str | None, str | None, str]] = []
    index = 0
    while index < len(lines):
        raw = lines[index]
        line = raw[:-1] if raw.endswith("\n") else raw
        if raw.endswith("\r\n"):
            line = line[:-1]
        # A BOM can prefix the first record without becoming part of its key.
        # Keep the original bytes so rewrites preserve it.
        if index == 0:
            line = line.removeprefix("\ufeff")
        match = _CHANNEL_ASSIGNMENT.match(line)
        if match:
            key, value = match.groups()
            if key in _PIN_PROTECTED_KEYS and (
                _invalid_channel_control(line[:match.start(2)]) or raw.startswith("\ufeff")
            ):
                raise ValueError("invalid channel setting header")
            while not _channel_quote_closed(value):
                index += 1
                if index == len(lines):
                    raise ValueError("unterminated channel record")
                raw += lines[index]
                continuation = lines[index]
                continuation = continuation[:-1] if continuation.endswith("\n") else continuation
                if lines[index].endswith("\r\n"):
                    continuation = continuation[:-1]
                value += "\n" + continuation
            if key in _PIN_PROTECTED_KEYS and _invalid_channel_control(_channel_value_boundary(value)[1]):
                raise ValueError("invalid channel setting")
            records.append((key, value, raw))
        else:
            bare = _CHANNEL_BARE_KEY.fullmatch(line)
            comment = line.lstrip().startswith("#") or (
                index == 0 and line.startswith("\ufeff") and line[1:].lstrip().startswith("#")
            )
            if not bare and line.strip() and not comment:
                raise ValueError("invalid channel record")
            records.append((bare.group(1) if bare else None, None, raw))
        index += 1
    # Some consumers treat these characters as line boundaries. Quoted
    # contents remain opaque to channel selection, including across LF.
    for _, _, raw in records:
        for separator in re.finditer(r"\r(?!\n)|[\v\f\x1c-\x1e\x85\u2028\u2029]", raw):
            prefix = raw[:separator.start()].removeprefix("\ufeff")
            assignment = _CHANNEL_ASSIGNMENT.match(prefix)
            if assignment and not _channel_quote_closed(assignment.group(2)):
                continue
            following = _CHANNEL_ASSIGNMENT.match(raw[separator.end():])
            if following and following.group(1) in _PIN_PROTECTED_KEYS:
                raise ValueError("invalid channel setting header")
    return records


def channel_value(
    records: list[tuple[str | None, str | None, str]], key: str, *, syntax: str = "assignment",
) -> str | None:
    """Resolve a protected setting using the selected consumer's original syntax."""
    matches = [(value, raw) for name, value, raw in records if name == key]
    if len(matches) > 1:
        raise LookupError("duplicate channel setting")
    if not matches:
        return None
    value, raw = matches[0]
    if value is None or _invalid_channel_control(_channel_value_boundary(value)[1]):
        raise ValueError("invalid channel setting")
    first_line = raw.split("\n", 1)[0]
    header = _CHANNEL_ASSIGNMENT.match(first_line.removeprefix("\ufeff"))
    if first_line.startswith("\ufeff") or (header and "\r" in header.string[:header.start(2)]):
        raise ValueError("invalid channel setting header")
    if syntax in {"plain", "plain-raw", "plain-line", "image-tag", "image-digest"}:
        if not first_line.startswith(key + "="):
            return None
    elif syntax in {"assignment", "assignment-raw"}:
        if not re.match(r"^\s*(?:export\s+)?" + re.escape(key) + r"\s*=", first_line):
            return None
    else:
        raise ValueError("invalid channel setting syntax")
    if syntax in {"plain-raw", "plain-line", "image-tag", "image-digest"}:
        value = first_line.split("=", 1)[1]
        if syntax in {"plain-line", "image-tag", "image-digest"} and raw.endswith("\r\n"):
            value = value.removesuffix("\r")
        if syntax in {"image-tag", "image-digest"} and value:
            identity = r"[0-9a-f]{40}" if syntax == "image-tag" else r"@sha256:[0-9a-f]{64}"
            # Compose treats a tab before # as value data, not a comment.
            match = re.fullmatch(r"(" + identity + r")(?: +#.*)? *", value)
            if not match:
                raise ValueError("invalid channel image identity")
            return match.group(1)
        # The literal reader retains a CRLF terminator as a trailing CR.
        # It must remain literal so it cannot become a cutover opt-in.
        checked = value.removesuffix("\r") if syntax == "plain-raw" and raw.endswith("\r\n") else value
        if _invalid_channel_control(checked):
            raise ValueError("invalid channel setting")
        return value
    if syntax == "assignment-raw":
        value = value.strip(" \t\r")
        if _invalid_channel_control(value):
            raise ValueError("invalid channel setting")
        return value
    # The legacy shell reader preserves non-POSIX whitespace in paths.
    # Other decoded selectors use the existing compose_env_value semantics.
    if key == "DESIGN_HANDOFF_APP_LOCAL_SETTINGS":
        uncommented = re.split(r"[ \t]+#", value, maxsplit=1)[0]
        if uncommented.strip() != uncommented.strip(" \t\r\u00a0"):
            raise ValueError("invalid channel setting")
    decoded = compose_env_value(value)
    if any((ord(char) < 32 and char != "\t") or ord(char) == 127 for char in decoded):
        raise ValueError("invalid channel setting")
    return require_single_line(decoded)


def channel_interpolation_values(text: str) -> dict[str, str]:
    """Keep the preflight's existing key/value interpretation on logical records."""
    records = channel_records(text)
    for protected_key in _PIN_CONTROL_KEYS | _PIN_INVENTORY_KEYS:
        channel_value(records, protected_key)
    result: dict[str, str] = {}
    for key, value, raw in records:
        if key is None or value is None:
            continue
        original_key, separator, _ = raw.partition("=")
        if separator and original_key.strip() == key:
            result[key] = value.strip()
    return result


def channel_selected_values(
    text: str, keys: set[str] | frozenset[str], *, syntax: str = "assignment",
) -> dict[str, str]:
    records = channel_records(text)
    return {key: value for key in keys if (value := channel_value(records, key, syntax=syntax)) is not None}


def validate_channel_pin(text: str, *, validate_revision: bool = True) -> None:
    """Validate protected declarations before any deployment or recovery effects."""
    records = channel_records(text)
    seen: set[str] = set()
    for key, _, _ in records:
        if key is not None and key in _PIN_PROTECTED_KEYS:
            if key in seen:
                raise LookupError("duplicate channel setting")
            seen.add(key)
    # Cutover opt-ins must retain their literal authorization semantics. New
    # dotenv escape decoding must never turn an old non-boolean into 1.
    for key, raw_value, raw in records:
        if key in {"MVR03_PRINCIPAL_CUTOVER", "MVR06_BACKGROUND_CUTOVER", "MVR03_PRINCIPAL_LOOPBACK_LISTENER"} and raw_value:
            value = raw_value.lstrip(" \t\r\u00a0")
            if value[:1] in {"'", '"'}:
                value = value[1:].split(value[0], 1)[0]
            else:
                value = re.split(r"[ \t]+#", value, maxsplit=1)[0]
            if "\\" in value:
                raise ValueError("invalid channel cutover setting")
    values = {key: channel_value(records, key) for key in _PIN_CONTROL_KEYS | _PIN_INVENTORY_KEYS}
    if validate_revision:
        channel_value(records, "APP_IMAGE_TAG", syntax="image-tag")
    channel_value(records, "APP_IMAGE_DIGEST_SUFFIX", syntax="image-digest")
    digest = values["APP_IMAGE_DIGEST_SUFFIX"]
    if digest and not re.fullmatch(r"@sha256:[0-9a-f]{64}", digest):
        raise ValueError("invalid channel image digest")
    revision = values["APP_IMAGE_TAG"]
    if validate_revision and revision is not None and not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("invalid channel image revision")


def _channel_command(arguments: list[str]) -> int:
    try:
        operation, filename, *rest = arguments
        records = channel_records(Path(filename).read_bytes().decode("utf-8"))
        syntaxes = {
            "channel-value": "assignment", "channel-plain-value": "plain",
            "channel-raw-value": "plain-raw", "channel-assignment-raw": "assignment-raw",
            "channel-image-tag": "image-tag", "channel-image-digest": "image-digest",
        }
        if operation == "channel-record-lines" and len(rest) == 1:
            # The legacy path reader owns its value interpretation. Its
            # selected header is normalized so awk cannot hide a declaration.
            # Other selectors retain their original locale-sensitive headers.
            selected = channel_value(records, rest[0])
            import sys

            sys.stdout.buffer.write(b"1\n" if selected is not None else b"0\n")
            if rest[0] != "DESIGN_HANDOFF_APP_LOCAL_SETTINGS":
                for _, _, raw in records:
                    sys.stdout.buffer.write(raw.split("\n", 1)[0].encode("utf-8") + b"\n")
            elif selected is not None:
                for key, _, raw in records:
                    if key == rest[0]:
                        header = _CHANNEL_ASSIGNMENT.match(raw.split("\n", 1)[0])
                        if header is None:
                            raise ValueError("invalid channel setting header")
                        sys.stdout.buffer.write((key + "=" + header.group(2)).encode("utf-8") + b"\n")
        elif operation in syntaxes and len(rest) in {1, 2}:
            value = channel_value(records, rest[0], syntax=syntaxes[operation])
            if value is not None:
                print(value)
            elif len(rest) == 2:
                print(rest[1])
        elif operation in {"channel-strip-pin", "channel-validate-pin"} and not rest:
            validate_channel_pin("".join(raw for _, _, raw in records), validate_revision=operation == "channel-validate-pin")
            if operation == "channel-strip-pin":
                import sys

                preserved = "".join(raw for key, _, raw in records if key not in _PIN_IMAGE_KEYS)
                if preserved and not preserved.endswith("\n"):
                    preserved += "\n"
                sys.stdout.buffer.write(preserved.encode())
        else:
            return 3
    except LookupError:
        return 2
    except (OSError, UnicodeError, ValueError):
        return 3
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(_channel_command(sys.argv[1:]))
