import ast
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.compose_env import compose_env_value


def _runtime_env_base(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    repo_root = Path(__file__).resolve().parents[2]
    vault_root = tmp_path / "vault"
    vault_root.mkdir(parents=True, exist_ok=True)

    out_path = tmp_path / "runtime.env"
    env = os.environ.copy()
    env["VAULT_ROOT"] = str(vault_root)
    env["RUNTIME_ENV_PATH"] = str(out_path)
    return repo_root, out_path, env


def _write_default_provider_settings(vault_root: Path) -> None:
    settings_dir = vault_root / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "providers.md").write_text(
        """---
uuid: 00000000-0000-0000-0000-000000000002
title: Providers
origin: user
review_state: evergreen
trust: internal
---
## Provider defaults
```yaml settings
llm:
  default_chat:
    kind: openai_compat
    base_url: "http://127.0.0.1:11434/v1"
    model: "llama3.1:8b"
```
""",
        encoding="utf-8",
    )


def test_export_runtime_env_emits_uid_gid(tmp_path: Path) -> None:
    repo_root, out_path, env = _runtime_env_base(tmp_path)
    env.pop("LOCAL_UID", None)
    env.pop("LOCAL_GID", None)

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert re.search(r"^VAULT_ROOT=.+$", text, re.M)
    assert re.search(r"^LOCAL_UID=\d+$", text, re.M)
    assert re.search(r"^LOCAL_GID=\d+$", text, re.M)


def test_export_runtime_env_writes_container_vault_root(tmp_path: Path) -> None:
    """The container-facing ``VAULT_ROOT`` must be the in-container mount path.

    Compose loads this file via service ``env_file:`` so its values become the
    *container* environment read by ``resolve_vault_root()``. Writing the host
    path here makes in-container resolution raise ``VaultRootMisconfiguredError``
    and the API 503s (issue #2141).
    """
    repo_root, out_path, env = _runtime_env_base(tmp_path)
    host_vault = env["VAULT_ROOT"]

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert re.search(r"^VAULT_ROOT=/app/vault$", text, re.M)
    # The host path must not be the container's VAULT_ROOT.
    assert f"VAULT_ROOT={host_vault}" not in text


def test_export_runtime_env_writes_host_root_for_mount_interpolation(tmp_path: Path) -> None:
    """The host path is preserved under ``VAULT_HOST_ROOT`` for compose to
    interpolate the bind-mount source ``${VAULT_HOST_ROOT:-...}:/app/vault``.

    Wrappers (cold_boot.sh, verify_runtime_stack.sh) pass this file as
    ``docker compose --env-file`` without exporting a shell ``VAULT_ROOT``, so
    the host path must live in the file under a distinct name (issue #2141).
    """
    repo_root, out_path, env = _runtime_env_base(tmp_path)
    host_vault = env["VAULT_ROOT"]

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert re.search(rf"^VAULT_HOST_ROOT={re.escape(host_vault)}$", text, re.M)


def test_export_runtime_env_container_vault_root_matches_compose_mount(tmp_path: Path) -> None:
    """The container VAULT_ROOT must equal the legacy compatibility bind-mount target.

    Guards against re-introducing a container VAULT_ROOT that diverges from the
    fixed `/app/vault` mount target (which would regress to the #2141 503). After
    #2386 the `/app/vault` mount lives in the explicit ``docker-compose.legacy-vault.yml``
    overlay, not the base compose, but the container-facing VAULT_ROOT it carries
    is still `/app/vault`.
    """
    repo_root, out_path, env = _runtime_env_base(tmp_path)
    legacy_compose = (repo_root / "docker-compose.legacy-vault.yml").read_text(encoding="utf-8")
    assert ":/app/vault\"" in legacy_compose  # the fixed mount target (explicit overlay)

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert re.search(r"^VAULT_ROOT=/app/vault$", text, re.M)


def test_legacy_app_vault_mount_requires_explicit_vault(tmp_path: Path) -> None:
    """Any retained ``/app/vault`` compatibility mount requires an explicit vault.

    The base compose must carry no ``/app/vault`` fallback, and the legacy
    overlay's mount source must use the required-variable form
    (``${VAULT_HOST_ROOT:?...}``) so an unset ``VAULT_ROOT`` / ``VAULT_HOST_ROOT``
    cannot select it via a ``./vault`` fallback.
    """
    repo_root = Path(__file__).resolve().parents[2]
    import yaml

    base_data = yaml.safe_load((repo_root / "docker-compose.yaml").read_text(encoding="utf-8"))
    base_sources: list[str] = []
    base_mounts: list[str] = []
    for service in base_data.get("services", {}).values():
        for vol in service.get("volumes", []) or []:
            base_mounts.append(str(vol))
            base_sources.append(str(vol).split(":", 1)[0])
    assert not any(v.endswith(":/app/vault") for v in base_mounts), (
        "base compose must not carry a /app/vault fallback mount"
    )
    assert not any("./vault" in s for s in base_sources), (
        "base compose must not carry a ./vault fallback source"
    )

    legacy = (repo_root / "docker-compose.legacy-vault.yml").read_text(encoding="utf-8")
    legacy_lines = [
        line.strip()
        for line in legacy.splitlines()
        if line.strip().endswith(':/app/vault"')
    ]
    assert legacy_lines, "expected the /app/vault mount in the legacy overlay"
    for line in legacy_lines:
        # Required-variable form: an unset VAULT_HOST_ROOT errors out rather than
        # synthesizing ./vault — the mount cannot be selected by a no-vault startup.
        assert "${VAULT_HOST_ROOT:?" in line, line
        assert "./vault" not in line, line


def test_export_runtime_env_no_vault_omits_both_vault_vars(tmp_path: Path) -> None:
    """No-vault idle posture (#2005) writes neither VAULT_ROOT nor VAULT_HOST_ROOT."""
    repo_root, out_path, env = _runtime_env_base(tmp_path)
    env["NO_VAULT_MODE"] = "1"
    env.pop("LLM_PROVIDER", None)

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert not re.search(r"^VAULT_ROOT=", text, re.M)
    assert not re.search(r"^VAULT_HOST_ROOT=", text, re.M)
    assert re.search(r"^LLM_PROVIDER=mock$", text, re.M)


def test_export_runtime_env_no_vault_preserves_llm_provider(tmp_path: Path) -> None:
    """The idle runtime env keeps the preflight-validated provider selector."""
    repo_root, out_path, env = _runtime_env_base(tmp_path)
    env["NO_VAULT_MODE"] = "1"
    env["LLM_PROVIDER"] = "synthetic-no-vault-provider"

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if line.startswith("LLM_PROVIDER=")] == [
        "LLM_PROVIDER=synthetic-no-vault-provider"
    ]


def test_compose_volume_source_uses_host_root_var() -> None:
    """Every legacy vault bind mount must source from VAULT_HOST_ROOT.

    Guards the issue #2141 contract: the mount source is the host path
    (VAULT_HOST_ROOT), independent of the container-facing VAULT_ROOT=/app/vault
    that the same runtime env file carries. After #2386 the mount lives in the
    explicit ``docker-compose.legacy-vault.yml`` overlay and uses the
    required-variable form so it cannot fall back to ``./vault``.
    """
    repo_root = Path(__file__).resolve().parents[2]
    compose = (repo_root / "docker-compose.legacy-vault.yml").read_text(encoding="utf-8")
    mount_lines = [
        line.strip()
        for line in compose.splitlines()
        if line.strip().endswith(':/app/vault"')
    ]
    assert mount_lines, "expected at least one /app/vault bind mount in the legacy overlay"
    for line in mount_lines:
        assert "${VAULT_HOST_ROOT:?" in line
        assert "./vault" not in line


def test_export_runtime_env_emits_watcher_runtime_env_file(tmp_path: Path) -> None:
    repo_root, out_path, env = _runtime_env_base(tmp_path)

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert f"WATCHER_RUNTIME_ENV_FILE={out_path}\n" in text


def test_export_runtime_env_derives_ollama_host_from_ollama_url(tmp_path: Path) -> None:
    repo_root, out_path, env = _runtime_env_base(tmp_path)
    env["LLM_PROVIDER"] = "ollama"
    env["OLLAMA_URL"] = "http://ollama:11434"
    env.pop("OLLAMA_BASE_URL", None)
    env.pop("OLLAMA_HOST", None)
    env.pop("OPENAI_BASE_URL", None)

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert re.search(r"^OLLAMA_HOST=http://ollama:11434$", text, re.M)
    assert re.search(r"^OLLAMA_URL=http://ollama:11434$", text, re.M)


def _runtime_env_with_db(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    repo_root, out_path, env = _runtime_env_base(tmp_path)
    env.setdefault("DATABASE_URL", "postgresql+psycopg://app:app@db:5432/app")
    return repo_root, out_path, env


def _install_settings_location_import_failure(
    tmp_path: Path, env: dict[str, str], *, fail_on_import: int
) -> None:
    """Inject a deterministic failure into a child Python process only.

    ``export_runtime_env.sh`` runs Python from the repository root, so shadowing
    the checked-out ``app`` package is not reliable. ``sitecustomize`` instead
    adds a narrow import hook for the exact required module while leaving every
    installed package and the successful path untouched.

    This injection hook's own directory is placed first on the child's
    ``PYTHONPATH``, which means Python's site machinery finds THIS
    ``sitecustomize.py`` before any other -- including whichever real one the
    interpreter would otherwise load (e.g. Homebrew's, whose only
    load-bearing line wires up the actual third-party site-packages
    directory via ``site.addsitedir(...)``). Left unhandled, that would
    shadow the real hook and break every third-party import (e.g.
    ``pydantic_settings``) in the child process -- the same class of defect
    as putting ``REPO_ROOT`` on ``PYTHONPATH`` (issue #4186), just
    self-inflicted by this test's own fixture instead. Since this hook is a
    deliberate, necessary replacement of ``sitecustomize`` (there is no
    private-directory-symlink alternative here), it must instead
    RE-DELEGATE: locate and execute whatever real ``sitecustomize`` module
    this interpreter would have loaded absent the injected hook directory,
    before installing the controlled ``app.settings.locations`` import
    failure below.
    """
    hook_dir = tmp_path / "python-hook"
    hook_dir.mkdir()
    counter_path = tmp_path / "settings-location-import-count"
    (hook_dir / "sitecustomize.py").write_text(
        """\
import importlib.abc
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys

# Re-delegate to the real sitecustomize this interpreter would otherwise
# load (issue #4186): search sys.path with this hook's own directory
# excluded, and if a real `sitecustomize` module is found elsewhere, execute
# it through its own spec/loader in a temporary module. The temporary module
# keeps the real hook's __spec__, __loader__, and __file__ metadata intact;
# source-reading into this replacement module's globals does not. A venv
# interpreter that ships no sitecustomize.py of its own leaves this as a no-op.
_this_dir = os.path.dirname(os.path.abspath(__file__))
_search_path = [p for p in sys.path if os.path.abspath(p) != _this_dir]
_real_spec = importlib.machinery.PathFinder().find_spec(
    "sitecustomize", path=_search_path
)
if (
    _real_spec is not None
    and _real_spec.loader is not None
    and hasattr(_real_spec.loader, "exec_module")
    and (_real_spec.origin is None or os.path.abspath(_real_spec.origin) != os.path.abspath(__file__))
):
    _real_module = importlib.util.module_from_spec(_real_spec)
    _injected_module = sys.modules[__name__]
    sys.modules[_real_spec.name] = _real_module
    try:
        _real_spec.loader.exec_module(_real_module)
    finally:
        sys.modules[_real_spec.name] = _injected_module

_counter = Path(os.environ["PKM_SETTINGS_LOCATION_IMPORT_COUNTER"])
_fail_on = int(os.environ["PKM_SETTINGS_LOCATION_IMPORT_FAIL_ON"])


class _FailSettingsLocations(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname, path=None, target=None):
        if fullname != "app.settings.locations":
            return None
        count = int(_counter.read_text() if _counter.exists() else "0") + 1
        _counter.write_text(str(count))
        if count == _fail_on:
            return importlib.util.spec_from_loader(fullname, self)
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        raise ImportError("injected settings-location import failure")


sys.meta_path.insert(0, _FailSettingsLocations())
""",
        encoding="utf-8",
    )
    inherited_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(hook_dir), inherited_pythonpath) if part
    )
    env["PKM_SETTINGS_LOCATION_IMPORT_COUNTER"] = str(counter_path)
    env["PKM_SETTINGS_LOCATION_IMPORT_FAIL_ON"] = str(fail_on_import)


@pytest.mark.parametrize(
    ("fail_on_import", "provider"),
    [(1, "mock"), (2, "ollama")],
    ids=("primary-provider-resolution", "ollama-provider-resolution"),
)
def test_export_runtime_env_fails_loudly_when_settings_location_import_fails(
    tmp_path: Path, fail_on_import: int, provider: str
) -> None:
    """Each required settings-location import exposes its original failure."""
    repo_root, _, env = _runtime_env_with_db(tmp_path)
    env["LLM_PROVIDER"] = provider
    if provider == "ollama":
        env["OLLAMA_URL"] = "http://ollama:11434"
    _install_settings_location_import_failure(tmp_path, env, fail_on_import=fail_on_import)

    result = subprocess.run(
        ["bash", "scripts/export_runtime_env.sh"],
        cwd=repo_root,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "injected settings-location import failure" in result.stderr
    assert "NameError: name 'resolve_settings_file' is not defined" not in result.stderr
    assert "NameError: name 'LEGACY_COMPILED_DIR' is not defined" not in result.stderr


def test_export_runtime_env_delegated_sitecustomize_preserves_loader_metadata(
    tmp_path: Path,
) -> None:
    """A delegated hook executes with its own import-spec metadata.

    A source-file hook is enough to expose the original bug: executing its
    source in the injection module gives it the injection module's ``__file__``
    and ``__spec__``. Running the export path also proves the controlled import
    failure still fires after delegation.
    """
    repo_root, _, env = _runtime_env_with_db(tmp_path)
    real_hook_dir = tmp_path / "real-python-hook"
    real_hook_dir.mkdir()
    metadata_path = tmp_path / "delegated-sitecustomize-metadata"
    (real_hook_dir / "sitecustomize.py").write_text(
        """\
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys

if __spec__ is None or __spec__.name != "sitecustomize":
    raise RuntimeError("delegated sitecustomize lost its spec")
if __loader__ is not __spec__.loader:
    raise RuntimeError("delegated sitecustomize lost its loader")
if Path(__file__).resolve() != Path(__spec__.origin).resolve():
    raise RuntimeError("delegated sitecustomize lost its file metadata")
Path(os.environ["PKM_DELEGATED_SITECUSTOMIZE_METADATA"]).write_text(
    f"{__spec__.name}|{Path(__file__).resolve()}|{type(__loader__).__name__}",
    encoding="utf-8",
)

# This module stands in for "an interpreter that already ships its own
# sitecustomize.py". On a plain interpreter that is the end of the line.
# But on some real developer interpreters (e.g. Homebrew's macOS CPython)
# this stand-in is not actually the last word: the interpreter needs a
# *further* sitecustomize hop of its own -- e.g. Homebrew's ships one,
# further down sys.path, whose only load-bearing line wires up the
# interpreter's actual third-party site-packages directory via
# ``site.addsitedir(...)`` -- to make third-party imports (like
# ``pydantic_settings``) work at all. A fixture that stops delegating
# after this one hop silently breaks every such interpreter, which is
# the same class of defect this whole fixture chain exists to guard
# against (issue #4186), just one layer deeper. Re-run the identical
# re-delegation search used by the settings-location-failure hook, one
# level further down, so this stand-in stays host-agnostic instead of
# only working on interpreters that need exactly one sitecustomize hop.
#
# Excluding only this module's own directory is not enough here: the
# settings-location-failure hook's directory still precedes this one on
# sys.path (it put itself first specifically so it would be found before
# this stand-in), and searching that back into scope would re-find *it*
# and recurse forever. Search only what comes after this module's own
# sys.path entry, so both this stand-in and everything already visited
# ahead of it are excluded.
_this_dir = os.path.dirname(os.path.abspath(__file__))
_this_index = next(
    i for i, p in enumerate(sys.path) if os.path.abspath(p) == _this_dir
)
_search_path = sys.path[_this_index + 1 :]
_further_spec = importlib.machinery.PathFinder().find_spec(
    "sitecustomize", path=_search_path
)
if (
    _further_spec is not None
    and _further_spec.loader is not None
    and hasattr(_further_spec.loader, "exec_module")
    and (
        _further_spec.origin is None
        or os.path.abspath(_further_spec.origin) != os.path.abspath(__file__)
    )
):
    _further_module = importlib.util.module_from_spec(_further_spec)
    _this_module = sys.modules[__name__]
    sys.modules[_further_spec.name] = _further_module
    try:
        _further_spec.loader.exec_module(_further_module)
    finally:
        sys.modules[_further_spec.name] = _this_module
""",
        encoding="utf-8",
    )
    env["PYTHONPATH"] = str(real_hook_dir)
    env["PKM_DELEGATED_SITECUSTOMIZE_METADATA"] = str(metadata_path)
    _install_settings_location_import_failure(tmp_path, env, fail_on_import=1)

    result = subprocess.run(
        ["bash", "scripts/export_runtime_env.sh"],
        cwd=repo_root,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "injected settings-location import failure" in result.stderr
    name, origin, loader_name = metadata_path.read_text(encoding="utf-8").split("|")
    assert name == "sitecustomize"
    assert Path(origin) == (real_hook_dir / "sitecustomize.py").resolve()
    assert loader_name == "SourceFileLoader"


def test_export_runtime_env_import_failure_paths_do_not_leave_unbound_location_helpers() -> None:
    """The two embedded blocks import required location helpers outside fallbacks."""
    script = (Path(__file__).resolve().parents[2] / "scripts/export_runtime_env.sh").read_text(
        encoding="utf-8"
    )
    blocks = re.findall(
        r"python3 - <<'PY' >> \"\$runtime_env_output_path\"\n(.*?)\nPY", script, re.S
    )
    assert len(blocks) == 2

    for block in blocks:
        tree = ast.parse(block)
        location_imports = [
            statement
            for statement in tree.body
            if isinstance(statement, ast.ImportFrom)
            and statement.module == "app.settings.locations"
        ]
        assert len(location_imports) == 1
        assert {
            alias.name for alias in location_imports[0].names
        } == {"LEGACY_COMPILED_DIR", "resolve_settings_file"}
        assert all(
            "app.settings.locations" not in ast.unparse(node)
            for node in ast.walk(tree)
            if isinstance(node, ast.Try)
        )


def test_export_runtime_env_derives_openai_base_from_openai_base_url(tmp_path: Path) -> None:
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    env["OPENAI_BASE_URL"] = "http://host.docker.internal:11434/v1"
    env.pop("OPENAI_BASE", None)

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert re.search(r"^OPENAI_BASE=http://host\.docker\.internal:11434/v1/chat/completions$", text, re.M)


def test_export_runtime_env_propagates_explicit_openai_base(tmp_path: Path) -> None:
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    env["OPENAI_BASE"] = "https://api.example.invalid/v1/chat/completions"
    env.pop("OPENAI_BASE_URL", None)

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert re.search(r"^OPENAI_BASE=https://api\.example\.invalid/v1/chat/completions$", text, re.M)


def test_export_runtime_env_explicit_openai_base_wins_over_url(tmp_path: Path) -> None:
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    env["OPENAI_BASE_URL"] = "http://host.docker.internal:11434/v1"
    env["OPENAI_BASE"] = "https://api.example.invalid/v1/chat/completions"

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert re.search(r"^OPENAI_BASE=https://api\.example\.invalid/v1/chat/completions$", text, re.M)
    assert "OPENAI_BASE=http://host.docker.internal:11434/v1" not in text


def test_export_runtime_env_propagates_openai_api_key(tmp_path: Path) -> None:
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    env["OPENAI_API_KEY"] = "sk-local"

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert re.search(r"^OPENAI_API_KEY=sk-local$", text, re.M)


def test_export_runtime_env_resolves_llm_provider_from_settings_when_env_missing(tmp_path: Path) -> None:
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    _write_default_provider_settings(Path(env["VAULT_ROOT"]))
    env["LLM_PROVIDER"] = ""
    env["LLM_MODEL"] = ""
    env["OPENAI_BASE_URL"] = ""
    env["OPENAI_BASE"] = ""

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert re.search(r"^LLM_PROVIDER=openai$", text, re.M)
    assert re.search(r"^LLM_MODEL=llama3\.1:8b$", text, re.M)
    assert re.search(r"^OPENAI_BASE_URL=http://127\.0\.0\.1:11434/v1$", text, re.M)
    assert re.search(r"^OPENAI_BASE=http://127\.0\.0\.1:11434/v1/chat/completions$", text, re.M)


def test_export_runtime_env_operator_env_overrides_settings(tmp_path: Path) -> None:
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    _write_default_provider_settings(Path(env["VAULT_ROOT"]))
    env["LLM_PROVIDER"] = "mock"
    env["LLM_MODEL"] = "operator-model"
    env["OPENAI_BASE_URL"] = "https://operator.example/v1"

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    text = out_path.read_text(encoding="utf-8")
    assert re.search(r"^LLM_PROVIDER=mock$", text, re.M)
    assert re.search(r"^LLM_MODEL=operator-model$", text, re.M)
    assert re.search(r"^OPENAI_BASE_URL=https://operator\.example/v1$", text, re.M)
    assert re.search(r"^OPENAI_BASE=https://operator\.example/v1/chat/completions$", text, re.M)


@pytest.mark.parametrize(
    ("no_vault", "provider", "capture_dir"),
    [
        (False, "mock", "/app/retained # capture"),
        (False, "ollama", ""),
        (True, "mock", ""),
        (True, "ollama", "/app/retained-capture"),
    ],
)
def test_export_runtime_env_tts_change_preserves_explicit_operator_context(
    tmp_path: Path, no_vault: bool, provider: str, capture_dir: str
) -> None:
    """TTS regeneration keeps active and inactive operator bindings unchanged."""
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    env.update(
        HOST_SECRET_PROVIDER="bws",
        PKM_ENVIRONMENT="test",
        COMPOSE_PROJECT_NAME="pkm-test",
        DATABASE_URL="postgresql+psycopg://app@db:5432/app_test",
        DB_DSN="postgresql+psycopg://app@db:5432/app_test",
        API_KEY="synthetic-principal",
        LOCAL_UID="1000",
        LOCAL_GID="1000",
        LLM_PROVIDER=provider,
        NO_VAULT_MODE=str(int(no_vault)),
        TTS_ENABLED="false",
    )
    supplied = {
        "EMBED_MAX_INPUT_CHARS": "7311",
        "EMBED_MODEL": "retained-embedding",
        "HEIMDAL_CAPTURE_WATCH_DIR": capture_dir,
        "OLLAMA_EMBED_MODEL": "retained-embedding-alias",
        "OLLAMA_HOST": "http://retained-ollama:11434/v1",
        "OLLAMA_MODEL": "retained-chat",
        "OLLAMA_URL": "http://retained-ollama:11434/v1",
    }
    env.update(supplied)
    env.pop("POSTGRES_PASSWORD", None)
    env.pop("PGPASSWORD", None)

    def generate() -> dict[str, str]:
        result = subprocess.run(
            ["bash", "scripts/export_runtime_env.sh"],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        lines = out_path.read_text(encoding="utf-8").splitlines()
        for key in supplied:
            assert sum(line.startswith(f"{key}=") for line in lines) == 1, key
        return {
            key: compose_env_value(value)
            for key, value in (line.split("=", 1) for line in lines if "=" in line)
        }

    before = generate()
    assert {key: before[key] for key in supplied} == supplied
    env.update(TTS_ENABLED="true", TTS_HOST_ROOT=str(tmp_path / "external-tts"))
    after = generate()
    assert after["TTS_ENABLED"] == "true"
    assert after["TTS_HOST_ROOT"] == env["TTS_HOST_ROOT"]
    assert {k: v for k, v in after.items() if k not in {"TTS_ENABLED", "TTS_HOST_ROOT"}} == {
        k: v for k, v in before.items() if k not in {"TTS_ENABLED", "TTS_HOST_ROOT"}
    }
    assert after["DATABASE_URL"] == env["DATABASE_URL"]
    assert after["DB_DSN"] == env["DB_DSN"]
    assert after["API_KEY"] == env["API_KEY"]
    assert after["WATCHER_RUNTIME_ENV_FILE"] == str(out_path)
    assert after["LOCAL_UID"] == after["LOCAL_GID"] == "1000"
    assert out_path.stat().st_mode & 0o777 == 0o600
    if no_vault:
        assert "VAULT_ROOT" not in after and "VAULT_HOST_ROOT" not in after
        assert after["WATCHER_ENABLE"] == "0"
    else:
        assert after["VAULT_ROOT"] == "/app/vault"
        assert after["VAULT_HOST_ROOT"] == env["VAULT_ROOT"]


def test_export_runtime_env_context_preservation_keeps_unspecified_defaults(tmp_path: Path) -> None:
    """Absent overrides still use test isolation and normal Ollama derivation."""
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    for key in (
        "EMBED_MAX_INPUT_CHARS",
        "EMBED_MODEL",
        "HEIMDAL_CAPTURE_WATCH_DIR",
        "OLLAMA_EMBED_MODEL",
        "OLLAMA_HOST",
        "OLLAMA_MODEL",
        "OLLAMA_URL",
    ):
        env.pop(key, None)
    env.update(
        COMPOSE_PROJECT_NAME="pkm-test",
        LLM_PROVIDER="ollama",
        LLM_MODEL="derived-chat",
        OLLAMA_BASE_URL="http://derived-ollama:11434/v1",
    )
    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env)
    lines = out_path.read_text(encoding="utf-8").splitlines()
    values = dict(line.split("=", 1) for line in lines if "=" in line)
    assert values["HEIMDAL_CAPTURE_WATCH_DIR"] == "/app/tmp-test/heimdal-capture-inbox"
    assert values["OLLAMA_HOST"] == values["OLLAMA_URL"] == "http://derived-ollama:11434"
    assert values["EMBED_MODEL"] == values["OLLAMA_EMBED_MODEL"] == "nomic-embed-text:latest"
    for key in ("HEIMDAL_CAPTURE_WATCH_DIR", "OLLAMA_HOST", "OLLAMA_URL", "EMBED_MODEL"):
        assert sum(line.startswith(f"{key}=") for line in lines) == 1


@pytest.mark.parametrize("guard", ["bws", "settings-import", "multiline", "cr", "unicode-line"])
def test_export_runtime_env_context_guard_preserves_atomic_target(
    tmp_path: Path, guard: str
) -> None:
    """An invalid input or failed required import cannot replace the target."""
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    previous = b"TTS_ENABLED=false\nexisting=preserved\n"
    out_path.write_bytes(previous)
    out_path.chmod(0o600)
    env.update(LLM_PROVIDER="mock", TTS_ENABLED="true", HOST_SECRET_PROVIDER="")
    if guard == "bws":
        env.update(
            HOST_SECRET_PROVIDER="bws",
            PKM_ENVIRONMENT="test",
            DATABASE_URL="postgresql+psycopg://app:synthetic-password@db:5432/app_test",
            DB_DSN="postgresql+psycopg://app:synthetic-password@db:5432/app_test",
        )
    elif guard == "settings-import":
        _install_settings_location_import_failure(tmp_path, env, fail_on_import=1)
    else:
        separator = {"multiline": "\n", "cr": "\r", "unicode-line": "\u2028"}[guard]
        env["HEIMDAL_CAPTURE_WATCH_DIR"] = (
            f"/app/retained{separator}INJECTED_FIELD=private-synthetic-value"
        )
    result = subprocess.run(
        ["bash", "scripts/export_runtime_env.sh"],
        cwd=repo_root,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert out_path.read_bytes() == previous
    assert out_path.stat().st_mode & 0o777 == 0o600
    assert not list(out_path.parent.glob(".runtime.env.*"))
    assert "private-synthetic-value" not in result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker Compose executable required")
@pytest.mark.parametrize(
    ("provider", "no_vault", "standalone_loader"),
    [
        ("mock", False, False),
        ("ollama", False, False),
        ("mock", True, True),
        ("ollama", False, True),
    ],
)
def test_export_runtime_env_literal_values_reach_compose_and_defaults(
    tmp_path: Path, provider: str, no_vault: bool, standalone_loader: bool
) -> None:
    """Actual Compose and both loader paths consume the original literal data."""
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    supplied = {
        "EMBED_MAX_INPUT_CHARS": "7311",
        "EMBED_MODEL": "embed-${BOUNDARY_VALUE}\\t",
        "HEIMDAL_CAPTURE_WATCH_DIR": "/app/quote' # \\\"$BOUNDARY_VALUE\\",
        "OLLAMA_EMBED_MODEL": "embed-$$BOUNDARY_VALUE",
        "OLLAMA_HOST": "http://literal-$BOUNDARY_VALUE:11434/v1",
        "OLLAMA_MODEL": "cost-$BOUNDARY_VALUE",
        "OLLAMA_URL": "http://literal-${BOUNDARY_VALUE}:11434/v1",
    }
    env.update(supplied)
    env.update(
        LLM_PROVIDER=provider,
        NO_VAULT_MODE=str(int(no_vault)),
        BOUNDARY_VALUE="expanded",
        API_KEY="synthetic-principal",
        OPENAI_API_KEY="synthetic-model-key",
        HOST_SECRET_PROVIDER="bws",
        PKM_ENVIRONMENT="test",
        COMPOSE_PROJECT_NAME="pkm-test",
        DATABASE_URL="postgresql+psycopg://app@db:5432/app_test",
        DB_DSN="postgresql+psycopg://app@db:5432/app_test",
    )
    env.pop("POSTGRES_PASSWORD", None)
    env.pop("PGPASSWORD", None)
    subprocess.run(
        ["bash", "scripts/export_runtime_env.sh"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    compose = tmp_path / "compose.yml"
    compose.write_text(
        "services:\n  probe:\n    image: busybox:latest\n    env_file: runtime.env\n",
        encoding="utf-8",
    )
    rendered = subprocess.run(
        [
            "docker",
            "compose",
            "--project-directory",
            str(tmp_path),
            "-f",
            str(compose),
            "config",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    effective = json.loads(rendered.stdout)["services"]["probe"]["environment"]
    # Compose config escapes literal dollars once when serializing its resolved
    # model for reuse. An interpolated value instead contains "expanded".
    assert {key: effective[key] for key in supplied} == {
        key: value.replace("$", "$$") for key, value in supplied.items()
    }
    if provider == "ollama" and not no_vault:
        assert effective["LLM_MODEL"] == supplied["OLLAMA_MODEL"].replace("$", "$$")

    loader = repo_root / "scripts/lib/load_env_defaults.sh"
    if standalone_loader:
        loader = tmp_path / "standalone/lib/load_env_defaults.sh"
        loader.parent.mkdir(parents=True)
        shutil.copyfile(repo_root / "scripts/lib/load_env_defaults.sh", loader)
    child_env = dict(env)
    for key in supplied:
        child_env.pop(key)
    snippet = (
        'source "$1"; load_env_defaults_file "$2"; '
        'python3 -c "import json,os,sys; print(json.dumps({k:os.environ[k] for k in sys.argv[1:]}))" '
        '"${@:3}"'
    )
    loaded = subprocess.run(
        ["bash", "-c", snippet, "literal-loader", str(loader), str(out_path), *supplied],
        cwd=tmp_path,
        env=child_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(loaded.stdout) == supplied


@pytest.mark.parametrize(
    ("ollama_model", "expected"),
    [("general-chat", "general-chat"), ("ollama-$CHAT", "ollama-$CHAT"), ("", "general-chat")],
)
def test_ollama_export_defines_llm_model_once(
    tmp_path: Path, ollama_model: str, expected: str
) -> None:
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    env.update(
        LLM_PROVIDER="ollama",
        LLM_MODEL="general-chat",
        OLLAMA_MODEL=ollama_model,
        OLLAMA_URL="http://ollama:11434",
        COMPOSE_PROJECT_NAME="pkm-dev",
    )
    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env)

    lines = out_path.read_text(encoding="utf-8").splitlines()
    models = [
        compose_env_value(line.partition("=")[2]) for line in lines if line.startswith("LLM_MODEL=")
    ]
    assert models == [expected]


@pytest.mark.parametrize("extra_settings", ["", "embedding: invalid\n"], ids=["compiled", "fallback"])
def test_ollama_export_preserves_settings_model(tmp_path: Path, extra_settings: str) -> None:
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    (settings / "providers.md").write_text(
        "```yaml settings\nllm:\n  default_chat:\n    kind: ollama\n    model: settings-chat # selected\n"
        f"{extra_settings}```\n",
        encoding="utf-8",
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="", OLLAMA_MODEL="", OLLAMA_URL="http://ollama:11434")
    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env)

    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert "LLM_PROVIDER=ollama" in lines
    models = [
        compose_env_value(line.partition("=")[2]) for line in lines if line.startswith("LLM_MODEL=")
    ]
    assert models == ["settings-chat"]


def test_ollama_export_has_no_duplicate_keys(tmp_path: Path) -> None:
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    env.pop("OLLAMA_MODEL", None)
    env.pop("LLM_MODEL", None)
    env.update(
        LLM_PROVIDER="ollama",
        OLLAMA_URL="http://ollama:11434",
        COMPOSE_PROJECT_NAME="pkm-test",
    )
    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env)

    lines = out_path.read_text(encoding="utf-8").splitlines()
    keys = [line.partition("=")[0] for line in lines if "=" in line]
    assert "OLLAMA_MODEL" in keys
    assert len(keys) == len(set(keys))


def test_export_runtime_env_no_duplicate_provider_keys(tmp_path: Path) -> None:
    repo_root, out_path, env = _runtime_env_with_db(tmp_path)
    _write_default_provider_settings(Path(env["VAULT_ROOT"]))
    env["LLM_PROVIDER"] = ""
    env["LLM_MODEL"] = ""
    env["OPENAI_BASE_URL"] = ""
    env["OPENAI_BASE"] = ""

    subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)

    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert sum(1 for line in lines if line.startswith("LLM_PROVIDER=")) == 1
    assert sum(1 for line in lines if line.startswith("LLM_MODEL=")) == 1
    assert sum(1 for line in lines if line.startswith("OPENAI_BASE_URL=")) == 1
