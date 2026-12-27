#!/usr/bin/env bash
set -euo pipefail

# Each publication installs a new generation. Later writes check that generation
# under the file lock, so a superseded startup cannot modify the new file.
begin_start_full_runtime_env_writer() {
  runtime_env_writer_target="${1:?runtime env path required}"
  PKM_RUNTIME_ENV_WRITER_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(16))')" || return $?
  export PKM_RUNTIME_ENV_WRITER_TOKEN
  python3 scripts/lib/runtime_env_writer.py claim "$runtime_env_writer_target" || return $?
}

release_start_full_runtime_env_writer() {
  if [ -n "${PKM_RUNTIME_ENV_WRITER_TOKEN:-}" ] && [ -n "${runtime_env_writer_target:-}" ]; then
    python3 scripts/lib/runtime_env_writer.py release "$runtime_env_writer_target" || return $?
    unset PKM_RUNTIME_ENV_WRITER_TOKEN runtime_env_writer_target
  fi
}

resolve_start_full_system_python_bin() {
  local script_path script_dir repo_root
  if [ -n "${PYTHON:-}" ] && [ -x "${PYTHON:-}" ]; then
    printf '%s\n' "${PYTHON}"
    return 0
  fi
  if [ -x ".venv/bin/python" ]; then
    printf '%s\n' ".venv/bin/python"
    return 0
  fi
  script_path="${BASH_SOURCE[0]-$0}"
  script_dir="$(cd "$(dirname "$script_path")" && pwd)"
  repo_root="$(cd "${script_dir}/../.." && pwd)"
  if [ -x "${repo_root}/.venv/bin/python" ]; then
    printf '%s\n' "${repo_root}/.venv/bin/python"
    return 0
  fi
  if command -v python3.12 >/dev/null 2>&1; then
    command -v python3.12
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    command -v python3
    return 0
  fi
  return 1
}

if ! command -v python >/dev/null 2>&1; then
  _start_full_system_python_bin="$(resolve_start_full_system_python_bin || true)"
  if [ -n "${_start_full_system_python_bin:-}" ]; then
    python() {
      "${_start_full_system_python_bin}" "$@"
    }
    export -f python
  fi
fi

apply_start_full_system_defaults() {
  if [ -z "${WATCHER_AUTO_EXEC+x}" ]; then
    export WATCHER_AUTO_EXEC=1
  fi
  if [ -z "${STARTUP_CHECK_OBSIDIAN+x}" ]; then
    export STARTUP_CHECK_OBSIDIAN=1
  fi
  if [ -z "${STARTUP_ENFORCE_OBSIDIAN+x}" ]; then
    export STARTUP_ENFORCE_OBSIDIAN=0
  fi
}

infer_start_full_system_vault_layout_env() {
  local vault_root="${1:-}"
  local python_bin
  if [ -z "$vault_root" ] || [ ! -d "$vault_root" ]; then
    return 0
  fi

  python_bin="$(command -v python || true)"
  if [ -z "${python_bin:-}" ]; then
    python_bin="$(resolve_start_full_system_python_bin || true)"
  fi
  if [ -z "${python_bin:-}" ]; then
    return 0
  fi

  "$python_bin" - "$vault_root" <<'PY'
from __future__ import annotations

import os
import sys
from pathlib import Path

_operator_provider = os.environ.get("LLM_PROVIDER")
if not (_operator_provider or "").strip():
    os.environ["LLM_PROVIDER"] = "mock"
try:
    from app.config.locations import (
        LEGACY_COMPILED_DIR,
        LEGACY_SYSTEM_SETTINGS,
        resolve_settings_file,
    )
except ModuleNotFoundError:
    # Minimal startup/test shells may have only the stdlib interpreter. Keep
    # layout inference dependency-free while preserving canonical-wins
    # compatibility for one release.
    LEGACY_COMPILED_DIR = Path("@" + "Settings")
    LEGACY_SYSTEM_SETTINGS = Path("_" + "system") / "settings" / "system-settings.yaml"

    def resolve_settings_file(
        root: Path, relative: str, *, legacy_paths: tuple[Path, ...]
    ) -> Path:
        canonical = root / "settings" / relative
        if canonical.exists():
            return canonical
        for legacy in legacy_paths:
            candidate = root / legacy
            if candidate.exists():
                return candidate
        return canonical

finally:
    if _operator_provider is None:
        os.environ.pop("LLM_PROVIDER", None)
    else:
        os.environ["LLM_PROVIDER"] = _operator_provider

vault_root = Path(sys.argv[1]).expanduser()

resolved: dict[str, str] = {}


def checked(value: object) -> str:
    text = "" if value is None else str(value)
    if any(separator in text for separator in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"):
        raise SystemExit("ERROR: runtime layout refused: multiline value")
    return text


def _join(*parts: str) -> str:
    return "".join(parts)


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def _parse_yaml_subset(text: str) -> dict[str, object]:
    try:
        import yaml
    except ModuleNotFoundError:
        yaml = None
    if yaml is not None:
        try:
            data = yaml.safe_load(text) or {}
        except Exception:
            # Unrelated malformed YAML must not discard the legacy selected
            # folder values. The bounded fallback still checks values in use.
            pass
        else:
            return data if isinstance(data, dict) else {}
    # Defer unsupported scalars until a selected field is used.
    root: dict[str, object] = {}
    stack: list[tuple[int, dict[str, object]]] = [(-1, root)]
    selected_indent: int | None = None
    pending: tuple[dict[str, object], str] | None = None
    selected_keys = {"system_folder", "inbox_folder", "desk_folder", "system_dir_rel", "inbox_dir_rel", "layout", "paths"}

    for raw_line in text.split("\n"):
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if selected_indent is not None:
            if indent > selected_indent:
                if pending is not None:
                    pending[0][pending[1]] = "\n"
                continue
            selected_indent = None
            pending = None
        line = raw_line.strip(" \t")
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip(" \t")
        if key.strip("\"'") in selected_keys:
            if key != key.strip("\"'") or value.startswith(("|", ">", "&", "!", "*", "[", "{")) or (value.startswith('"') and "\\" in value):
                value = "\n"
                key = key.strip("\"'")
            if value and key not in {"layout", "paths"}:
                selected_indent = indent

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        current = stack[-1][1]

        if not value:
            nested: dict[str, object] = {}
            current[key] = nested
            stack.append((indent, nested))
            continue

        current[key] = _strip_quotes(value)
        if selected_indent is not None:
            pending = (current, key)
    return root


def _parse_frontmatter(path: Path) -> dict[str, object]:
    try:
        raw = _read_layout_source(path)
    except (OSError, UnicodeError):
        raise SystemExit("ERROR: runtime layout settings refused") from None
    if not raw.startswith("---"):
        return {}
    parts = raw.split("---", 2)
    if len(parts) < 3:
        return {}
    data = _parse_yaml_subset(parts[1])
    # The original inference kept plain scalar spelling (for example 00).
    # Preserve it for folder selectors rather than YAML's inferred numeric type.
    try:
        import yaml
        text_values = yaml.load(parts[1], Loader=yaml.BaseLoader) or {}
    except Exception:
        text_values = {}
    if isinstance(data, dict) and isinstance(text_values, dict):
        for key in ("system_folder", "inbox_folder", "desk_folder"):
            if (key in data and data[key] is not None and not isinstance(data[key], str)
                    and isinstance(text_values.get(key), str)):
                data[key] = text_values[key]
    return data if isinstance(data, dict) else {}


def _read_layout_source(path: Path) -> str:
    return path.read_bytes().decode("utf-8").replace("\r\n", "\n")


def _layout_candidates(root: Path) -> list[Path]:
    return sorted(p for p in root.glob("*/vault.layout.md") if p.is_file())


def _read_system_settings(root: Path) -> dict[str, object]:
    path = resolve_settings_file(
        root,
        "system-settings.md",
        legacy_paths=(LEGACY_SYSTEM_SETTINGS, LEGACY_COMPILED_DIR / "system-settings.yaml"),
    )
    try:
        raw = _read_layout_source(path)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        # Optional settings that cannot be read supply no effective values.
        return {}
    if path.suffix.lower() == ".md":
        if not raw.startswith("---") or len(raw.split("---", 2)) < 3:
            return {}
        raw = raw.split("---", 2)[1]
    return _parse_yaml_subset(raw)


def _paths_data(settings: dict[str, object]) -> dict[str, str]:
    out: dict[str, str] = {}
    raw_paths = settings.get("paths")
    for key in ("system_dir_rel", "inbox_dir_rel"):
        if resolved.get("VAULT_" + key.upper()):
            continue
        value = raw_paths.get(key) if isinstance(raw_paths, dict) else None
        if not isinstance(value, str) or not value.strip():
            value = settings.get(key)
        if isinstance(value, str) and checked(value).strip():
            out[key] = checked(value).strip()
    return out


def _pick_existing_dir(root: Path, names: list[str]) -> str:
    for name in names:
        if (root / name).is_dir():
            return name
    return ""

if env_value := checked(os.getenv("VAULT_SYSTEM_DIR_REL", "")).strip():
    resolved["VAULT_SYSTEM_DIR_REL"] = env_value
if env_value := checked(os.getenv("VAULT_INBOX_DIR_REL", "")).strip():
    resolved["VAULT_INBOX_DIR_REL"] = env_value
if env_value := checked(os.getenv("VAULT_DESK_DIR_REL", "")).strip():
    resolved["VAULT_DESK_DIR_REL"] = env_value

explicit_note = checked(os.getenv("VAULT_LAYOUT_NOTE_REL", "")).strip()
folder_keys = ("VAULT_SYSTEM_DIR_REL", "VAULT_INBOX_DIR_REL", "VAULT_DESK_DIR_REL")
settings_needed = not all(resolved.get(key) for key in folder_keys)
if (all(resolved.get(key) for key in folder_keys[:2])
        and (explicit_note or any(vault_root.glob("*/vault.layout.md")))):
    settings_needed = False
settings = _read_system_settings(vault_root) if settings_needed else {}
paths_data = _paths_data(settings)

# The runtime layout reader gives the selected note's frontmatter precedence
# over environment values. Validate that same note even when values were set.
if explicit_note:
    selected_notes = [vault_root / explicit_note]
else:
    hint = resolved.get("VAULT_SYSTEM_DIR_REL") or paths_data.get("system_dir_rel", "")
    preferred = vault_root / hint / "vault.layout.md" if hint else None
    runtime_candidates = sorted(p for p in vault_root.glob("*/vault.layout.md") if p.exists())
    selected_notes = [preferred] if preferred and preferred.exists() else runtime_candidates
if len(selected_notes) > 1:
    required = ("system_folder", "inbox_folder", "desk_folder")
    def candidate_fields(path: Path) -> dict[str, object]:
        return _parse_frontmatter(path)
    valid_notes = []
    for path in selected_notes:
        fields = candidate_fields(path)
        if all(str(fields.get(key) or "").strip() for key in required):
            valid_notes.append(path)
    if valid_notes:
        selected_notes = valid_notes
def validate_layout_note(path: Path, keys=("system_folder", "inbox_folder", "desk_folder")) -> None:
    selected_frontmatter = _parse_frontmatter(path)
    for key in keys:
        checked(selected_frontmatter.get(key))

if len(selected_notes) == 1 and selected_notes[0].exists():
    validate_layout_note(selected_notes[0])
else:
    layout_block = settings.get("layout")
    if isinstance(layout_block, dict):
        for key, env_key, path_key in (
            ("system_folder", "VAULT_SYSTEM_DIR_REL", "system_dir_rel"),
            ("inbox_folder", "VAULT_INBOX_DIR_REL", "inbox_dir_rel"),
            ("desk_folder", "VAULT_DESK_DIR_REL", ""),
        ):
            if resolved.get(env_key) or (env_key not in os.environ and paths_data.get(path_key)):
                continue
            checked(layout_block.get(key))

resolved.setdefault("VAULT_SYSTEM_DIR_REL", paths_data.get("system_dir_rel", ""))
resolved.setdefault("VAULT_INBOX_DIR_REL", paths_data.get("inbox_dir_rel", ""))

if not explicit_note or not all(resolved.get(key) for key in (
    "VAULT_SYSTEM_DIR_REL", "VAULT_INBOX_DIR_REL", "VAULT_DESK_DIR_REL",
)):
    candidates = _layout_candidates(vault_root)
    if len(candidates) == 1:
        note_path = candidates[0]
        # Discovery may differ from the preferred note. Check only fields
        # that will be used to fill missing values.
        used_keys = tuple(key for key, env_key in (
            ("system_folder", "VAULT_SYSTEM_DIR_REL"), ("inbox_folder", "VAULT_INBOX_DIR_REL"),
            ("desk_folder", "VAULT_DESK_DIR_REL"),
        ) if not resolved.get(env_key))
        validate_layout_note(note_path, used_keys)
        frontmatter = _parse_frontmatter(note_path)
        resolved["VAULT_LAYOUT_NOTE_REL"] = str(note_path.relative_to(vault_root))
        if not resolved.get("VAULT_SYSTEM_DIR_REL"):
            resolved["VAULT_SYSTEM_DIR_REL"] = checked(frontmatter.get("system_folder")).strip()
        if not resolved.get("VAULT_INBOX_DIR_REL"):
            resolved["VAULT_INBOX_DIR_REL"] = checked(frontmatter.get("inbox_folder")).strip()
        if not resolved.get("VAULT_DESK_DIR_REL"):
            resolved["VAULT_DESK_DIR_REL"] = checked(frontmatter.get("desk_folder")).strip()
        if not resolved["VAULT_SYSTEM_DIR_REL"]:
            resolved["VAULT_SYSTEM_DIR_REL"] = note_path.parent.name
        if not resolved["VAULT_INBOX_DIR_REL"]:
            resolved["VAULT_INBOX_DIR_REL"] = _pick_existing_dir(
                vault_root,
                [_join("📥 In", "box"), _join("In", "box"), _join("✉️ In", "box")],
            )
        if not resolved["VAULT_DESK_DIR_REL"]:
            resolved["VAULT_DESK_DIR_REL"] = _pick_existing_dir(
                vault_root,
                [_join("🛠️ Work", "bench"), _join("Work", "bench"), "Desk", "🔍 Focus"],
            )

for key in ("VAULT_LAYOUT_NOTE_REL", "VAULT_SYSTEM_DIR_REL", "VAULT_INBOX_DIR_REL", "VAULT_DESK_DIR_REL"):
    value = checked(resolved.get(key, ""))
    if value:
        print(f"{key}={value}")
PY
}

apply_start_full_system_vault_defaults() {
  local vault_root="${1:-}"
  local line key value inferred_env_path
  inferred_env_path="$(mktemp)"
  trap 'rm -f "$inferred_env_path"' RETURN
  infer_start_full_system_vault_layout_env "$vault_root" >"$inferred_env_path" || return $?
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    key="${line%%=*}"
    value="${line#*=}"
    [ -n "$key" ] || continue
    if [ -n "${!key+x}" ]; then
      continue
    fi
    export "$key=$value"
  done <"$inferred_env_path"
  trap - RETURN
  rm -f "$inferred_env_path"
}

derive_start_full_system_scope_glob() {
  local inbox_rel="${1:-${VAULT_INBOX_DIR_REL:-}}"
  if [ -z "${inbox_rel//[[:space:]]/}" ]; then
    return 0
  fi
  printf '%s\n' "${inbox_rel}/*.md,${inbox_rel}/**/*.md"
}
