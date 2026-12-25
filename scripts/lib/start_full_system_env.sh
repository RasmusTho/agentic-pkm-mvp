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
    from app.settings.locations import read_settings_mapping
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

    def read_settings_mapping(path: Path) -> dict[str, object]:
        raw = path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".md":
            if not raw.startswith("---"):
                return {}
            parts = raw.split("---", 2)
            if len(parts) < 3:
                return {}
            raw = parts[1]
        return _parse_yaml_subset(raw)
finally:
    if _operator_provider is None:
        os.environ.pop("LLM_PROVIDER", None)
    else:
        os.environ["LLM_PROVIDER"] = _operator_provider

vault_root = Path(sys.argv[1]).expanduser()

resolved: dict[str, str] = {}


def _join(*parts: str) -> str:
    return "".join(parts)


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def _parse_yaml_subset(text: str) -> dict[str, object]:
    root: dict[str, object] = {}
    stack: list[tuple[int, dict[str, object]]] = [(-1, root)]

    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        line = raw_line.strip()
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        current = stack[-1][1]

        if not value:
            nested: dict[str, object] = {}
            current[key] = nested
            stack.append((indent, nested))
            continue

        current[key] = _strip_quotes(value)
    return root


def _parse_frontmatter(path: Path) -> dict[str, object]:
    try:
        raw = path.read_text(encoding="utf-8")
    except Exception:
        return {}
    if not raw.startswith("---"):
        return {}
    parts = raw.split("---", 2)
    if len(parts) < 3:
        return {}
    data = _parse_yaml_subset(parts[1])
    return data if isinstance(data, dict) else {}


def _layout_candidates(root: Path) -> list[Path]:
    return sorted(p for p in root.glob("*/vault.layout.md") if p.is_file())


def _read_system_settings(root: Path) -> dict[str, object]:
    path = resolve_settings_file(
        root,
        "system-settings.md",
        legacy_paths=(LEGACY_SYSTEM_SETTINGS, LEGACY_COMPILED_DIR / "system-settings.yaml"),
    )
    try:
        data = read_settings_mapping(path)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _paths_data(root: Path) -> dict[str, str]:
    settings = _read_system_settings(root)
    out: dict[str, str] = {}
    raw_paths = settings.get("paths")
    if isinstance(raw_paths, dict):
        for key, value in raw_paths.items():
            if isinstance(value, str) and value.strip():
                out[key] = value.strip()
    for key in ("inbox_dir_rel", "system_dir_rel"):
        if key in out:
            continue
        value = settings.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()
    return out


def _pick_existing_dir(root: Path, names: list[str]) -> str:
    for name in names:
        if (root / name).is_dir():
            return name
    return ""

if env_value := os.getenv("VAULT_SYSTEM_DIR_REL", "").strip():
    resolved["VAULT_SYSTEM_DIR_REL"] = env_value
if env_value := os.getenv("VAULT_INBOX_DIR_REL", "").strip():
    resolved["VAULT_INBOX_DIR_REL"] = env_value
if env_value := os.getenv("VAULT_DESK_DIR_REL", "").strip():
    resolved["VAULT_DESK_DIR_REL"] = env_value

paths_data = _paths_data(vault_root)
resolved.setdefault("VAULT_SYSTEM_DIR_REL", paths_data.get("system_dir_rel", ""))
resolved.setdefault("VAULT_INBOX_DIR_REL", paths_data.get("inbox_dir_rel", ""))

if not resolved.get("VAULT_LAYOUT_NOTE_REL"):
    candidates = _layout_candidates(vault_root)
    if len(candidates) == 1:
        note_path = candidates[0]
        frontmatter = _parse_frontmatter(note_path)
        resolved["VAULT_LAYOUT_NOTE_REL"] = str(note_path.relative_to(vault_root))
        if not resolved.get("VAULT_SYSTEM_DIR_REL"):
            resolved["VAULT_SYSTEM_DIR_REL"] = str(frontmatter.get("system_folder") or "").strip()
        if not resolved.get("VAULT_INBOX_DIR_REL"):
            resolved["VAULT_INBOX_DIR_REL"] = str(frontmatter.get("inbox_folder") or "").strip()
        if not resolved.get("VAULT_DESK_DIR_REL"):
            resolved["VAULT_DESK_DIR_REL"] = str(frontmatter.get("desk_folder") or "").strip()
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
    value = resolved.get(key, "")
    if value:
        print(f"{key}={value}")
PY
}

apply_start_full_system_vault_defaults() {
  local vault_root="${1:-}"
  local line key value inferred_env_path
  inferred_env_path="$(mktemp)"
  trap 'rm -f "$inferred_env_path"' RETURN
  infer_start_full_system_vault_layout_env "$vault_root" >"$inferred_env_path"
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
