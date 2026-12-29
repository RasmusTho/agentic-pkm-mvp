import ast
import json
import os
import re
import shutil
import subprocess
import sys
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


def _synthetic_runtime_env_with_db(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    source = Path(__file__).resolve().parents[2]
    root = tmp_path / "synthetic-repo"
    for relative in ("scripts/export_runtime_env.sh", "scripts/compose_env.py",
                     "scripts/lib/load_env_defaults.sh", "scripts/lib/runtime_env_writer.py",
                     "scripts/lib/runtime_env_settings.py"):
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, destination)
    vault = tmp_path / "vault"
    vault.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": str(source),
           "VAULT_ROOT": str(vault), "RUNTIME_ENV_PATH": str(tmp_path / "runtime.env"),
           "DATABASE_URL": "postgresql+psycopg://fixture:fixture@db/fixture",
           "PYTEST_CURRENT_TEST": "synthetic"}
    return root, tmp_path / "runtime.env", env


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
    before installing the controlled ``app.config.locations`` import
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
        if fullname != "app.config.locations":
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
            and statement.module == "app.config.locations"
        ]
        assert len(location_imports) == 1
        assert {
            alias.name for alias in location_imports[0].names
        } == {"LEGACY_COMPILED_DIR", "resolve_settings_file"}
        assert all(
            "app.config.locations" not in ast.unparse(node)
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


@pytest.mark.parametrize("kind", ["openai_compat", "ollama"])
@pytest.mark.parametrize("field", ["model", "base_url"])
@pytest.mark.parametrize("fallback", [False, True])
def test_export_refuses_multiline_resolved_settings(
    tmp_path: Path, kind: str, field: str, fallback: bool,
) -> None:
    repo_root, out_path, env = _synthetic_runtime_env_with_db(tmp_path)
    previous = b"previous=preserved\n"
    out_path.write_bytes(previous)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    values = {"model": "safe-model", "base_url": "http://synthetic.invalid/v1"}
    values[field] = "private-canary\nUNEXPECTED_FIELD=1"
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f"{fence}yaml settings\nllm:\n  default_chat:\n"
        f"    kind: {kind}\n    model: {json.dumps(values['model'])}\n"
        f"    base_url: {json.dumps(values['base_url'])}\n"
        f"{'embedding: invalid' if fallback else ''}\n{fence}\n",
        encoding="utf-8",
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="", OLLAMA_MODEL="", OPENAI_BASE_URL="",
               OLLAMA_BASE_URL="", OLLAMA_URL="http://synthetic.invalid", OLLAMA_HOST="",
               HOST_SECRET_PROVIDER="")
    result = subprocess.run(
        ["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env,
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0, "multiline setting was accepted"
    assert "runtime provider settings refused" in result.stderr, "expected settings refusal"
    assert out_path.read_bytes() == previous, "previous target changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


@pytest.mark.parametrize("kind", ["openai_compat", "ollama"])
def test_export_refuses_yaml_block_scalar_newline(tmp_path: Path, kind: str) -> None:
    repo_root, out_path, env = _synthetic_runtime_env_with_db(tmp_path)
    previous = b"previous=preserved\n"
    out_path.write_bytes(previous)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f"{fence}yaml settings\nllm:\n  default_chat:\n"
        f"    kind: {kind}\n    base_url: http://synthetic.invalid\n"
        f"    model: |\n      private-canary\n      UNEXPECTED_FIELD=1\n{fence}\n", encoding="utf-8",
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="", OLLAMA_MODEL="", OPENAI_BASE_URL="",
               OLLAMA_BASE_URL="", OLLAMA_URL="http://synthetic.invalid", HOST_SECRET_PROVIDER="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode != 0, "block scalar newline was accepted"
    assert "runtime provider settings refused" in result.stderr, "expected settings refusal"
    assert out_path.read_bytes() == previous, "previous target changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


@pytest.mark.parametrize("source", ["directory", "invalid-utf8"])
def test_export_preserves_operator_values_with_unreadable_optional_settings(tmp_path: Path, source: str) -> None:
    repo_root, out_path, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings" / "providers.md"
    settings.parent.mkdir()
    if source == "directory":
        settings.mkdir()
    else:
        settings.write_bytes(b"\xff")
    env.update(LLM_PROVIDER="mock", LLM_MODEL="safe", HOST_SECRET_PROVIDER="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "unused settings blocked export"
    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert "LLM_PROVIDER=mock" in lines and "LLM_MODEL=safe" in lines


@pytest.mark.parametrize("no_vault", [False, True])
def test_export_preserves_single_line_provider(tmp_path: Path, no_vault: bool) -> None:
    repo_root, out_path, env = _synthetic_runtime_env_with_db(tmp_path)
    value = "custom # synthetic"
    env.update(LLM_PROVIDER=value, NO_VAULT_MODE=str(int(no_vault)),
               HOST_SECRET_PROVIDER="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    raw = next(line.split("=", 1)[1] for line in out_path.read_text().splitlines()
               if line.startswith("LLM_PROVIDER="))
    assert raw == value


@pytest.mark.parametrize("quote", ["'", '"'])
def test_export_refuses_multiline_quoted_defaults(tmp_path: Path, quote: str) -> None:
    source = Path(__file__).resolve().parents[2]
    root = tmp_path / "synthetic-repo"
    for relative in ("scripts/export_runtime_env.sh", "scripts/compose_env.py",
                     "scripts/lib/load_env_defaults.sh", "scripts/lib/runtime_env_writer.py"):
        dest = root / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, dest)
    (root / ".env").write_text(f"TTS_HOST_ROOT={quote}private-canary\nTTS_ENABLED=true{quote}\n")
    target = tmp_path / "runtime.env"
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "RUNTIME_ENV_PATH": str(target),
           "NO_VAULT_MODE": "1", "LLM_PROVIDER": "mock"}
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode != 0, "multiline quoted default was accepted"
    assert "line separator" in result.stderr, "expected defaults refusal"
    assert target.read_bytes() == previous, "previous target changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


@pytest.mark.parametrize("key", ["llm.default_chat.model", "llm . default_chat . model"])
def test_export_refuses_multiline_table_cell(tmp_path: Path, key: str) -> None:
    repo_root, out_path, env = _synthetic_runtime_env_with_db(tmp_path)
    previous = b"previous=preserved\n"
    out_path.write_bytes(previous)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    (settings / "providers.md").write_text(
        f"| llm.default_chat.kind | openai_compat |\n"
        f"| {key} | private-canary\u2028UNEXPECTED_FIELD=1 |\n", encoding="utf-8",
    )
    env.update(LLM_PROVIDER="mock", LLM_MODEL="", HOST_SECRET_PROVIDER="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode != 0, "multiline table cell was accepted"
    assert "runtime provider settings refused" in result.stderr, "expected settings refusal"
    assert out_path.read_bytes() == previous, "previous target changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


def test_export_refuses_multiline_derived_dispatcher_path(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    unsafe_root = root.with_name("repo\nEXTRA=1")
    root.rename(unsafe_root)
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    env.update(LLM_PROVIDER="mock")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=unsafe_root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode != 0, "multiline derived path was accepted"
    assert "runtime env value refused" in result.stderr, "expected path refusal"
    assert target.read_bytes() == previous, "previous target changed"
    assert "EXTRA=1" not in result.stdout + result.stderr, "value disclosed"


@pytest.mark.parametrize("payload", [b"", b"partial", b"partial\0extra\0"])
def test_runtime_env_update_rejects_incomplete_transport(tmp_path: Path, payload: bytes) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    target = tmp_path / "runtime.env"
    previous = b"KEY=previous\n"
    target.write_bytes(previous)
    env = {"PATH": os.environ["PATH"], "PKM_RUNTIME_ENV_WRITER_TOKEN": "a" * 32}
    subprocess.run(["python3", "scripts/lib/runtime_env_writer.py", "claim", str(target)],
                   cwd=repo_root, env=env, check=True)
    result = subprocess.run(["python3", "scripts/lib/runtime_env_writer.py", "upsert-stdin", str(target), "KEY"],
                            cwd=repo_root, env=env, input=payload, capture_output=True, check=False)
    assert result.returncode != 0, "incomplete transport was accepted"
    assert target.read_bytes() == previous, "previous target changed"


def test_export_encodes_fallback_ollama_model(tmp_path: Path) -> None:
    repo_root, out_path, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    value = "cost-$PLAN # fast"
    (settings / "providers.md").write_text(
        f"{fence}yaml settings\nllm:\n  default_chat:\n    kind: ollama\n"
        f"    model: {json.dumps(value)}\nembedding: invalid\n{fence}\n", encoding="utf-8",
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="", OLLAMA_MODEL="", OPENAI_BASE_URL="",
               OLLAMA_BASE_URL="", OLLAMA_URL="http://synthetic.invalid", OLLAMA_HOST="",
               HOST_SECRET_PROVIDER="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    raw = next(line.split("=", 1)[1] for line in out_path.read_text().splitlines()
               if line.startswith("LLM_MODEL="))
    assert compose_env_value(raw) == value


def test_export_ignores_unused_provider_examples(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f"## Providers\n{fence}yaml settings\nllm:\n  default_chat:\n"
        f"    kind: openai_compat\n    model: fixture-model\n{fence}\n"
        f"{fence}yaml settings\n- unused example\n{fence}\n",
        encoding="utf-8",
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "valid selected provider was refused"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert "LLM_PROVIDER=openai" in lines and "LLM_MODEL=fixture-model" in lines


@pytest.mark.parametrize("source", ["direct", "merged", "invalid-tail"])
def test_export_preserves_safe_yaml_values_after_parsing(tmp_path: Path, source: str) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    if source == "merged":
        fields = "    <<:\n      model: fixture\x85      base_url: http://synthetic.invalid\n"
    else:
        fields = "    model: fixture\x85    base_url: http://synthetic.invalid" + ("\x0b" if source == "invalid-tail" else "") + "\n"
    (settings / "providers.md").write_text(
        f"{fence}yaml settings\nllm:\n  default_chat:\n    kind: openai_compat\n{fields}{fence}\n", encoding="utf-8",
    )
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    env.update(LLM_PROVIDER="", LLM_MODEL="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "safe parsed value was refused"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert "LLM_MODEL=fixture" in lines
    assert not any(line.startswith("UNEXPECTED_FIELD=") for line in lines)


def test_export_preserves_textual_fallback_model(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f"{fence}yaml settings\nllm:\n  default_chat:\n    kind: openai_compat\n"
        f"    model: 2024-01-01\nembedding: invalid\n{fence}\n", encoding="utf-8",
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "textual fallback model was refused"
    assert "LLM_MODEL=2024-01-01" in target.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("fallback", [False, True])
def test_export_preserves_yaml_folded_single_line_model(tmp_path: Path, fallback: bool) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f'{fence}yaml settings\nllm:\n  default_chat:\n'
        f'    kind: openai_compat\n    model: "fixture\n      model"\n'
        f'{"embedding: invalid" if fallback else ""}\n{fence}\n', encoding="utf-8",
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "valid folded model was refused"
    raw = next(line.split("=", 1)[1] for line in target.read_text(encoding="utf-8").splitlines()
               if line.startswith("LLM_MODEL="))
    assert compose_env_value(raw) == "fixture model"


@pytest.mark.parametrize("no_vault", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_export_ignores_overridden_multiline_provider_model(tmp_path: Path, no_vault: bool, fallback: bool) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f'{fence}yaml settings\nllm:\n  default_chat:\n'
        f'    kind: openai_compat\n    model: "private-canary\\nUNEXPECTED_FIELD=1"\n'
        f'{"embedding: invalid" if fallback else ""}\n{fence}\n',
        encoding="utf-8",
    )
    env.update(LLM_PROVIDER="mock", LLM_MODEL="safe", NO_VAULT_MODE=str(int(no_vault)))
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "overridden setting blocked export"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert "LLM_PROVIDER=mock" in lines
    if not no_vault:
        assert "LLM_MODEL=safe" in lines
    assert not any(line.startswith("UNEXPECTED_FIELD=") for line in lines)
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


def test_export_preserves_compiler_trimmed_block_scalar(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f"{fence}yaml settings\nllm:\n  default_chat:\n"
        f"    kind: openai_compat\n    model: |\n      fixture-model\n{fence}\n", encoding="utf-8",
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "effective single-line model was refused"
    assert "LLM_MODEL=fixture-model" in target.read_text(encoding="utf-8").splitlines()


def test_export_preserves_safe_inline_fallback_value(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f"Example {fence}yaml settings\nllm:\n  default_chat:\n"
        f"    kind: openai_compat\n    model: \"private-canary\x85UNEXPECTED_FIELD=1\"\n{fence}\n"
        f"{fence}yaml settings\nembedding: invalid\n{fence}\n", encoding="utf-8",
    )
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    env.update(LLM_PROVIDER="", LLM_MODEL="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "safe parsed fallback was refused"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert "LLM_MODEL=private-canary UNEXPECTED_FIELD=1" in lines
    assert not any(line.startswith("UNEXPECTED_FIELD=") for line in lines)
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


def test_export_preserves_safe_value_after_repeated_sections(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f'## A\n{fence}yaml settings\nllm:\n  default_chat:\n'
        f'    kind: openai_compat\n    model: "private-canary\x85UNEXPECTED_FIELD=1"\n{fence}\n'
        f'## B\n{fence}yaml settings\nllm:\n  default_chat:\n'
        f'    kind: openai_compat\n    model: safe\n{fence}\n'
        f'## B\n{fence}yaml settings\nllm:\n  default_chat: null\n{fence}\n'
        f'## B\n{fence}yaml settings\nllm:\n  default_chat:\n'
        f'    kind: openai_compat\n{fence}\n'
        f'## Example\n{fence}yaml settings\n- unrelated example\n{fence}\n', encoding="utf-8",
    )
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    env.update(LLM_PROVIDER="", LLM_MODEL="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "safe effective value was refused"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert "LLM_MODEL=private-canary UNEXPECTED_FIELD=1" in lines
    assert not any(line.startswith("UNEXPECTED_FIELD=") for line in lines)
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


def test_export_ignores_overridden_inline_sibling(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f'{fence}yaml settings\nllm: {{default_chat: {{kind: openai_compat, '
        f'model: "private-canary\x85UNEXPECTED_FIELD=1"}}}}\n{fence}\n', encoding="utf-8",
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="safe")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "unused inline sibling blocked export"
    assert "LLM_MODEL=safe" in target.read_text(encoding="utf-8").splitlines()
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


def test_export_ignores_unusable_optional_provider_block(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(f"{fence}yaml settings\nllm: []\n{fence}\n")
    env.update(LLM_PROVIDER="mock", LLM_MODEL="safe")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "unused provider block blocked export"
    assert "LLM_MODEL=safe" in target.read_text(encoding="utf-8").splitlines()


def test_export_fallback_preserves_merged_provider_values(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f"{fence}yaml settings\nllm:\n  default_chat:\n"
        f"    <<: {{kind: openai_compat, model: chosen, base_url: http://synthetic.invalid}}\n"
        f"embedding: invalid\n{fence}\n"
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="", OPENAI_BASE_URL="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "merged fallback was refused"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert "LLM_PROVIDER=openai" in lines and "LLM_MODEL=chosen" in lines
    assert "OPENAI_BASE_URL=http://synthetic.invalid" in lines


def test_export_fallback_preserves_ollama_endpoint(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f"{fence}yaml settings\nllm:\n  default_chat:\n"
        "    kind: ollama\n    model: chosen\n    base_url: http://synthetic.invalid\n"
        f"embedding: invalid\n{fence}\n"
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "selected fallback endpoint was refused"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert "LLM_PROVIDER=ollama" in lines
    assert "OLLAMA_HOST=http://synthetic.invalid" in lines
    assert "OLLAMA_URL=http://synthetic.invalid" in lines


def test_export_fallback_tolerates_unrelated_yaml_constructor_error(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f"{fence}yaml settings\nllm:\n  default_chat:\n"
        f"    kind: openai_compat\n    model: chosen\nother: !!bool invalid\n{fence}\n"
    )
    env.update(LLM_PROVIDER="", LLM_MODEL="")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "unrelated constructor error blocked export"
    assert "LLM_MODEL=chosen" in target.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("source", ["operator", "defaults"])
def test_idle_export_ignores_unused_multiline_layout(tmp_path: Path, source: str) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    env.update(NO_VAULT_MODE="1", LLM_PROVIDER="mock")
    if source == "operator":
        env["VAULT_DESK_DIR_REL"] = "unused\nUNEXPECTED_FIELD=1"
        env["WATCHER_SCOPE_GLOB"] = "unused\nUNEXPECTED_FIELD=1"
    else:
        (root / ".env").write_text(
            "VAULT_DESK_DIR_REL='unused\nUNEXPECTED_FIELD=1'\n"
            "WATCHER_SCOPE_GLOB='unused\nUNEXPECTED_FIELD=1'\n"
        )
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "unused idle layout blocked export"
    assert not any(line.startswith("UNEXPECTED_FIELD=") for line in target.read_text().splitlines())


def test_export_ignores_overridden_multiline_model_alias(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    env.update(LLM_PROVIDER="ollama", OLLAMA_MODEL="chosen", LLM_MODEL="unused\nUNEXPECTED_FIELD=1",
               OLLAMA_URL="http://synthetic.invalid")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "overridden model blocked export"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert "LLM_MODEL=chosen" in lines and "OLLAMA_MODEL=chosen" in lines
    assert not any(line.startswith("UNEXPECTED_FIELD=") for line in lines)


def test_export_preserves_literal_leading_quote_in_runtime_path(tmp_path: Path) -> None:
    root, _, env = _synthetic_runtime_env_with_db(tmp_path)
    env.pop("RUNTIME_ENV_PATH")
    env.update(LLM_PROVIDER="mock")
    (root / ".env").write_text("RUNTIME_ENV_PATH='synthetic.env\n")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "literal path was refused"
    assert (root / "'synthetic.env").is_file()


@pytest.mark.parametrize("overridden", [False, True])
def test_export_fallback_tolerates_unrelated_malformed_yaml(tmp_path: Path, overridden: bool) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f"{fence}yaml settings\nllm:\n  default_chat:\n"
        f"    kind: openai_compat\n    model: chosen\nembedding: [\n{fence}\n"
    )
    env.update(LLM_PROVIDER="mock" if overridden else "", LLM_MODEL="safe" if overridden else "")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "unrelated malformed setting blocked export"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert ("LLM_MODEL=safe" if overridden else "LLM_MODEL=chosen") in lines
    assert ("LLM_PROVIDER=mock" if overridden else "LLM_PROVIDER=openai") in lines


def test_export_ignores_unused_unclosed_default(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    (root / ".env").write_text("UNUSED='literal\nTTS_ENABLED=true\n")
    env.update(LLM_PROVIDER="mock")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "unused default blocked export"
    assert "TTS_ENABLED=true" in target.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("key", ["OLLAMA_BASE_URL", "DOCKER_OLLAMA_BASE_URL"])
@pytest.mark.parametrize("active", [False, True])
def test_export_checks_ollama_urls_only_when_used(tmp_path: Path, key: str, active: bool) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    env.update(LLM_PROVIDER="ollama" if active else "mock", LLM_MODEL="safe",
               OPENAI_BASE_URL="http://localhost:11434")
    env[key] = "http://synthetic.invalid\nUNEXPECTED_FIELD=1"
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    if active:
        assert result.returncode != 0, "selected multiline URL was accepted"
        assert target.read_bytes() == previous
    else:
        assert result.returncode == 0, "inactive URL blocked export"
        assert not any(line.startswith("UNEXPECTED_FIELD=") for line in target.read_text().splitlines())


@pytest.mark.parametrize("key", ["OLLAMA_BASE_URL", "DOCKER_OLLAMA_BASE_URL", "OLLAMA_URL", "OLLAMA_HOST"])
@pytest.mark.parametrize("active", [False, True])
def test_export_checks_selected_multiline_ollama_defaults(tmp_path: Path, key: str, active: bool) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    (root / ".env").write_text(f"{key}='http://synthetic.invalid\nUNEXPECTED_FIELD=1'\n")
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    env.update(LLM_PROVIDER="ollama" if active else "mock", LLM_MODEL="safe")
    if key == "DOCKER_OLLAMA_BASE_URL":
        env["OPENAI_BASE_URL"] = "http://localhost:11434"
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    if active:
        assert result.returncode != 0, "selected multiline default was accepted"
        assert target.read_bytes() == previous
    else:
        assert result.returncode == 0, "inactive multiline default blocked export"
        assert not any(line.startswith("UNEXPECTED_FIELD=") for line in target.read_text().splitlines())


@pytest.mark.parametrize("model", ["fixture-model", "fixture-model # selected", "|\n      private-canary"])
def test_export_without_pyyaml_uses_bounded_fallback(tmp_path: Path, model: str) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f"{fence}yaml settings\nllm:\n  default_chat:\n    kind: ollama\n"
        f"    model: {model}\n{fence}\n", encoding="utf-8",
    )
    binary = tmp_path / "bin"
    binary.mkdir()
    python = binary / "python3"
    python.write_text('#!/bin/sh\nexec "$REAL_PYTHON" -S "$@"\n')
    python.chmod(0o755)
    env.update(PATH=f"{binary}:{env['PATH']}", REAL_PYTHON=sys.executable, LLM_PROVIDER="", LLM_MODEL="",
               OLLAMA_URL="http://synthetic.invalid")
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    if model.startswith("fixture-model"):
        assert result.returncode == 0, "plain fallback was refused"
        assert "LLM_MODEL=fixture-model" in target.read_text(encoding="utf-8").splitlines()
    else:
        assert result.returncode != 0, "multiline fallback was accepted"
        assert target.read_bytes() == previous, "previous target changed"
        assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


@pytest.mark.parametrize("overridden", [False, True])
def test_export_without_pyyaml_defers_unsupported_model(tmp_path: Path, overridden: bool) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    settings = Path(env["VAULT_ROOT"]) / "settings"
    settings.mkdir()
    fence = chr(96) * 3
    (settings / "providers.md").write_text(
        f'{fence}yaml settings\nllm:\n  default_chat:\n    kind: openai_compat\n'
        f'    model: "fixture\\\\model"\n{fence}\n', encoding="utf-8",
    )
    binary = tmp_path / "bin"
    binary.mkdir()
    python = binary / "python3"
    python.write_text('#!/bin/sh\nexec "$REAL_PYTHON" -S "$@"\n')
    python.chmod(0o755)
    env.update(PATH=f"{binary}:{env['PATH']}", REAL_PYTHON=sys.executable,
               LLM_PROVIDER="mock" if overridden else "", LLM_MODEL="safe" if overridden else "")
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    if overridden:
        assert result.returncode == 0, "unused fallback model blocked export"
        assert "LLM_MODEL=safe" in target.read_text(encoding="utf-8").splitlines()
    else:
        assert result.returncode != 0, "unsupported selected fallback model was accepted"
        assert target.read_bytes() == previous, "previous target changed"


@pytest.mark.parametrize("no_vault", [False, True])
def test_export_preserves_single_line_host_values(tmp_path: Path, no_vault: bool) -> None:
    repo_root, out_path, env = _synthetic_runtime_env_with_db(tmp_path)
    value = 'a = "quoted" $literal # text'
    env.update(LLM_PROVIDER="mock", NO_VAULT_MODE=str(int(no_vault)), HOST_SECRET_PROVIDER="",
               TTS_HOST_ROOT=value, API_KEY=value)
    subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    lines = out_path.read_text(encoding="utf-8").splitlines()
    for key in ("TTS_HOST_ROOT", "API_KEY"):
        matching = [line.partition("=")[2] for line in lines if line.startswith(key + "=")]
        assert len(matching) == 1, "assignment count mismatch"
        assert matching[0] == value, "host value serialization changed"


@pytest.mark.parametrize("no_vault", [False, True])
@pytest.mark.parametrize("extra_key", ["WATCHER_ENABLE", "UNEXPECTED_FIELD"])
@pytest.mark.parametrize("separator", ["\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_export_refuses_multiline_runtime_values(
    tmp_path: Path, no_vault: bool, extra_key: str, separator: str
) -> None:
    repo_root, out_path, env = _synthetic_runtime_env_with_db(tmp_path)
    previous = b"previous=preserved\n"
    out_path.write_bytes(previous)
    env.update(LLM_PROVIDER="mock", NO_VAULT_MODE=str(int(no_vault)), HOST_SECRET_PROVIDER="")
    env["TTS_HOST_ROOT"] = f"/synthetic/private-canary{separator}{extra_key}=0"
    result = subprocess.run(
        ["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env,
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0, "multiline export was accepted"
    assert out_path.read_bytes() == previous, "previous target changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"
    assert not list(out_path.parent.glob(".runtime.env.*"))


@pytest.mark.parametrize("separator", ["\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_export_refuses_nonphysical_defaults_separators(tmp_path: Path, separator: str) -> None:
    source = Path(__file__).resolve().parents[2]
    root = tmp_path / "synthetic-repo"
    for relative in (
        "scripts/export_runtime_env.sh", "scripts/compose_env.py",
        "scripts/lib/load_env_defaults.sh", "scripts/lib/runtime_env_writer.py",
    ):
        dest = root / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, dest)
    (root / ".env").write_text(
        f"TTS_HOST_ROOT=/synthetic/private-canary{separator}TTS_ENABLED=true\n", encoding="utf-8",
    )
    target = tmp_path / "runtime.env"
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "RUNTIME_ENV_PATH": str(target),
           "NO_VAULT_MODE": "1", "LLM_PROVIDER": "mock"}
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode != 0, "unsafe defaults were accepted"
    assert "runtime environment defaults contain a line separator" in result.stderr, "expected refusal"
    assert target.read_bytes() == previous, "previous target changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


@pytest.mark.parametrize("key", ["LLM_MODEL", "OPENAI_BASE_URL", "WATCHER_SCOPE_GLOB", "VAULT_ROOT"])
def test_export_refuses_untrimmed_runtime_inputs(tmp_path: Path, key: str) -> None:
    repo_root, out_path, env = _synthetic_runtime_env_with_db(tmp_path)
    previous = b"previous=preserved\n"
    out_path.write_bytes(previous)
    env.update(LLM_PROVIDER="mock", HOST_SECRET_PROVIDER="")
    env[key] = "\nprivate-canary=1"
    result = subprocess.run(
        ["bash", "scripts/export_runtime_env.sh"], cwd=repo_root, env=env,
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0, "multiline input was accepted"
    assert out_path.read_bytes() == previous, "previous target changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


@pytest.mark.parametrize("separator", ["\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_runtime_env_update_refuses_multiline_values(tmp_path: Path, separator: str) -> None:
    helper = Path(__file__).resolve().parents[2] / "scripts/lib/runtime_env_writer.py"
    target = tmp_path / "runtime.env"
    previous = b"KEY=old\nOTHER=kept\n"
    target.write_bytes(previous)
    env = {"PATH": os.environ["PATH"], "PKM_RUNTIME_ENV_WRITER_TOKEN": "a" * 32}
    subprocess.run(["python3", str(helper), "claim", str(target)], env=env, check=True)
    result = subprocess.run(
        ["python3", str(helper), "upsert", str(target), "KEY", f"private-canary{separator}OTHER=bad"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0, "multiline update was accepted"
    assert target.read_bytes() == previous, "previous target changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"

    value = 'a = "quoted" $literal # text'
    subprocess.run(["python3", str(helper), "upsert", str(target), "KEY", value], env=env, check=True)
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert compose_env_value(lines[0].partition("=")[2]) == value


def test_endpoint_probe_refuses_multiline_resolved_value(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    target = tmp_path / "runtime.env"
    previous = b"OLLAMA_URL=http://previous.invalid\n"
    target.write_bytes(previous)
    env = {"PATH": os.environ["PATH"], "PKM_RUNTIME_ENV_WRITER_TOKEN": "a" * 32,
           "SYNTHETIC_PROBE": json.dumps({"chosen_base": "http://synthetic.invalid\nprivate-canary=1"}),
           "TARGET": str(target)}
    subprocess.run(["python3", "scripts/lib/runtime_env_writer.py", "claim", str(target)],
                   cwd=repo_root, env=env, check=True)
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/runtime_endpoint_probe.sh; '
         'probe_ollama_candidates_in_api_container() { printf "%s" "$SYNTHETIC_PROBE"; }; '
         'auto_resolve_ollama_runtime_endpoint "$TARGET" synthetic-api'],
        cwd=repo_root, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0, "multiline endpoint was accepted"
    assert target.read_bytes() == previous, "previous target changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


@pytest.mark.parametrize("key", ["OLLAMA_BASE_URL", "OLLAMA_EMBED_MODEL"])
@pytest.mark.parametrize("suffix", ["\n", "\nprivate-canary=1"])
def test_endpoint_probe_refuses_multiline_inputs_before_docker(
    tmp_path: Path, key: str, suffix: str,
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    target = tmp_path / "runtime.env"
    previous = b"OLLAMA_URL=http://previous.invalid\n"
    target.write_bytes(previous)
    binary = tmp_path / "docker"
    binary.write_text('#!/bin/sh\ntouch "$PROBE_MARKER"\nexit 1\n', encoding="utf-8")
    binary.chmod(0o755)
    marker = tmp_path / "docker-called"
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "PKM_RUNTIME_ENV_WRITER_TOKEN": "a" * 32,
           "TARGET": str(target), "PROBE_MARKER": str(marker),
           key: "http://synthetic.invalid" + suffix}
    subprocess.run(["python3", "scripts/lib/runtime_env_writer.py", "claim", str(target)],
                   cwd=repo_root, env=env, check=True)
    result = subprocess.run(
        ["bash", "-c", 'source scripts/lib/runtime_endpoint_probe.sh; '
         'auto_resolve_ollama_runtime_endpoint "$TARGET" synthetic-api'],
        cwd=repo_root, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 78, "expected input refusal"
    assert not marker.exists(), "probe ran for invalid input"
    assert target.read_bytes() == previous, "previous target changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"


def test_runtime_writer_rejects_duplicate_snapshots_without_fencing_owner(tmp_path: Path) -> None:
    from scripts.lib import runtime_env_writer as writer

    target = tmp_path / "runtime.env"
    candidate = tmp_path / "candidate.env"
    target.write_text("export KEY = old\nOTHER=kept\n", encoding="utf-8")
    candidate.write_text("KEY=one\nexport KEY=two\n", encoding="utf-8")
    from unittest.mock import patch
    with patch.dict(os.environ, {"PKM_RUNTIME_ENV_WRITER_TOKEN": "a" * 32}):
        writer.claim(target)
        with patch.dict(os.environ, {"PKM_RUNTIME_ENV_WRITER_TOKEN": ""}):
            with pytest.raises(writer.DuplicateAssignment):
                writer.publish(target, candidate)
        writer.upsert(target, "KEY", "new")
        lines = target.read_text(encoding="utf-8").splitlines()
        assert lines == ["KEY=new", "OTHER=kept"], "update introduced duplicate"
        target.write_text("KEY=one\nexport KEY=two\n", encoding="utf-8")
        previous = target.read_bytes()
        with pytest.raises(writer.DuplicateAssignment):
            writer.upsert(target, "OTHER", "new")
        assert target.read_bytes() == previous, "duplicate snapshot changed"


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


@pytest.mark.parametrize("no_vault", [False, True])
def test_export_ignores_unused_multiline_ollama_model_default(tmp_path: Path, no_vault: bool) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    (root / ".env").write_text("OLLAMA_MODEL='unused\nUNEXPECTED_FIELD=1'\n", encoding="utf-8")
    env.update(LLM_PROVIDER="mock", NO_VAULT_MODE=str(int(no_vault)))
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "unused default blocked export"
    lines = target.read_text(encoding="utf-8").splitlines()
    keys = [line.partition("=")[0] for line in lines if "=" in line]
    assert len(keys) == len(set(keys))
    assert "LLM_PROVIDER=mock" in lines
    assert "OLLAMA_MODEL" not in keys and "UNEXPECTED_FIELD" not in keys


def test_export_validates_selected_ollama_model_default(tmp_path: Path) -> None:
    root, target, env = _synthetic_runtime_env_with_db(tmp_path)
    (root / ".env").write_text("OLLAMA_MODEL='private-canary\nUNEXPECTED_FIELD=1'\n", encoding="utf-8")
    previous = b"previous=preserved\n"
    target.write_bytes(previous)
    env.update(LLM_PROVIDER="ollama", OLLAMA_URL="http://synthetic.invalid")
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode != 0, "selected multiline model was accepted"
    assert target.read_bytes() == previous, "previous target changed"
    assert "private-canary" not in result.stdout + result.stderr, "value disclosed"
    env["OLLAMA_MODEL"] = "explicit-model"
    result = subprocess.run(["bash", "scripts/export_runtime_env.sh"], cwd=root, env=env,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, "explicit model did not override default"
    lines = target.read_text(encoding="utf-8").splitlines()
    assert "OLLAMA_MODEL=explicit-model" in lines and "LLM_MODEL=explicit-model" in lines
    assert not any(line.startswith("UNEXPECTED_FIELD=") for line in lines)


def test_export_runtime_env_writes_absolute_self_reference_for_relative_path(tmp_path: Path) -> None:
    # #7069: native deploy tooling reads the runtime env outside its checkout,
    # so a relative RUNTIME_ENV_PATH must still produce an absolute selector.
    repo_root, _, env = _runtime_env_base(tmp_path)
    relative = Path("tmp") / f"pytest-7069-{os.getpid()}-{tmp_path.name}" / "runtime.env"
    env["RUNTIME_ENV_PATH"] = f"./{relative}"
    try:
        subprocess.check_call(["bash", "scripts/export_runtime_env.sh"], cwd=str(repo_root), env=env)
        text = (repo_root / relative).read_text(encoding="utf-8")
    finally:
        shutil.rmtree(repo_root / relative.parent, ignore_errors=True)
    assert f"WATCHER_RUNTIME_ENV_FILE={repo_root / relative}\n" in text
