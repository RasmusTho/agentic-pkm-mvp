#!/usr/bin/env bash
set -euo pipefail

load_env_defaults_file() {
  local env_file="${1:-}"
  local parser_path
  local assignments
  [ -n "$env_file" ] || return 0
  [ -f "$env_file" ] || return 0
  parser_path="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/compose_env.py"

  assignments="$(
    python3 - "$env_file" "$parser_path" "${2:-}" <<'PY'
from __future__ import annotations

import importlib.util
import os
import re
import shlex
from pathlib import Path
import sys

parser_path = Path(sys.argv[2])
channel_mode = sys.argv[3] == "channel-runtime-launcher"
runtime_mode = sys.argv[3] in {"runtime", "runtime-launcher"} or channel_mode
if parser_path.is_file():
    spec = importlib.util.spec_from_file_location("compose_env", parser_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Compose parser helper could not be loaded")
    parser = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(parser)
    compose_env_value = parser.compose_env_value
else:
    # Synthetic launcher fixtures may copy this standalone library without the
    # sibling helper; keep the bounded parser entrypoint-safe and equivalent.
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
        return "".join(decoded).replace("$$", "$")

    def compose_env_value(raw_value: str) -> str:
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

pattern = re.compile(r"^(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=(.*)$", re.S)

def quote_closed(value: str) -> bool:
    value = value.lstrip(" \t")
    if value[:1] not in {"'", '"'}:
        return True
    quote, escaped = value[0], False
    for index in range(1, len(value)):
        char = value[index]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == quote:
            suffix = value[index + 1:].lstrip(" \t")
            return not suffix or suffix.startswith("#")
    return False

try:
    text = Path(sys.argv[1]).read_bytes().decode("utf-8")
except (OSError, UnicodeError):
    raise SystemExit("ERROR: environment defaults could not be read") from None
if runtime_mode:
    if not parser_path.is_file():
        raise SystemExit("ERROR: runtime environment parser unavailable")
    runtime_keys = set(parser.runtime_input_keys(
        os.environ, defer_vault_layout=channel_mode or sys.argv[3] == "runtime-launcher",
    ))
if channel_mode:
    try:
        parser.validate_channel_pin(text, validate_revision=False)
        logical_records = parser.channel_records(text)
    except (ValueError, LookupError):
        raise SystemExit("ERROR: channel defaults contain an unterminated quoted value or invalid record") from None
    # Retain original headers and values. The existing launcher quote
    # grammar determines which declarations it may export.
    records = []
    for index, (key, value, raw) in enumerate(logical_records):
        normalized = raw.replace("\r\n", "\n").removesuffix("\n")
        match = pattern.match(normalized.lstrip(" \t"))
        if match and not quote_closed(match.group(2)):
            later_records = any(item[2].strip(" \t\r\n") for item in logical_records[index + 1:])
            if match.group(1) in {"MVR03_PRINCIPAL_CUTOVER", "MVR06_BACKGROUND_CUTOVER"} or later_records:
                raise SystemExit("ERROR: runtime environment defaults contain an unterminated quoted value")
        records.append(normalized)

elif runtime_mode:
    # Check values that can reach the runtime exporter before parsing or
    # trimming them. Unused defaults retain the ordinary loader behavior.
    normalized = text.replace("\r\n", "\n")
    physical = normalized.split("\n")
    records = []
    index = 0
    while index < len(physical):
        raw_line = physical[index]
        match = pattern.match(raw_line.lstrip(" \t"))
        # Even an unrelated quoted value can contain a line that looks like
        # a runtime directive. Keep every quoted record together in runtime mode.
        if match:
            value = match.group(2)
            if not quote_closed(value):
                for end in range(index + 1, len(physical)):
                    candidate = value + "\n" + "\n".join(physical[index + 1:end + 1])
                    if quote_closed(candidate):
                        raw_line += "\n" + "\n".join(physical[index + 1:end + 1])
                        index = end
                        break
                else:
                    # A final literal leading quote (for example a runtime
                    # path) remains supported. Full startup must never split
                    # an unterminated value into subsequent assignments.
                    if sys.argv[3] == "runtime-launcher" and any(
                        line.strip(" \t") for line in physical[index + 1:]
                    ):
                        raise SystemExit("ERROR: runtime environment defaults contain an unterminated quoted value")
        records.append(raw_line)
        index += 1
if runtime_mode:
    for raw_line in records:
        match = pattern.match(raw_line.lstrip(" \t"))
        if not match or match.group(1) not in runtime_keys or match.group(1) in os.environ:
            continue
        if any(char in match.group(2) for char in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"):
            raise SystemExit("ERROR: runtime environment defaults contain a line separator") from None

for raw_line in (records if runtime_mode else text.splitlines()):
    line = raw_line.strip(" \t") if runtime_mode else raw_line.strip()
    if not line or line.startswith("#"):
        continue
    match = pattern.match(line)
    if not match:
        continue
    key, value = match.groups()
    if key in os.environ:
        continue
    if runtime_mode and any(char in value for char in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"):
        # Keep the original value intact until its consumer decides whether
        # it is selected; never split it into additional assignments.
        pass
    else:
        value = compose_env_value(value)
    print(f"export {key}={shlex.quote(value)}")
PY
  )" || return $?
  eval "$assignments"
}
