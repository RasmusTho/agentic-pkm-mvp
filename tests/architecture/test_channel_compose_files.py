"""Every file a DEV or TEST Compose call reads belongs to the version or to the host (#7153)."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterator
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_SCRIPT = REPO_ROOT / "scripts/deploy_channel.sh"
COMPOSE_LIBRARY = REPO_ROOT / "scripts/lib/deploy_channel_compose.sh"

# Installed with the supervisor source. A service only reads them to check the host.
HOST_TOOLING = {
    "scripts/deploy_channel.sh",
    "scripts/export_runtime_env.sh",
    "scripts/scalar_rollback_native.sh",
    "scripts/start_full_system.sh",
}
# Made or filled on the host; no version supplies their content.
HOST_STATE = {
    "config/tts-disabled",
    "config/vm102-receipts-disabled",
    "runtime/dispatcher",
    "tmp/runtime.env",
    "tmp-test/runtime.env",
}


class _ComposeLoader(yaml.SafeLoader):
    """Read Compose files with their merge tags (`!override`, `!reset`)."""


def _construct_tagged(loader: _ComposeLoader, _suffix: str, node: yaml.Node) -> object:
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _construct_tagged)


def _versioned_files() -> list[str]:
    match = re.search(r"^CHANNEL_COMPOSE_FILES=\(\n(.*?)^\)", DEPLOY_SCRIPT.read_text(encoding="utf-8"),
                      re.MULTILINE | re.DOTALL)
    assert match is not None
    return match.group(1).split()


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _relative_inputs(document: object) -> set[str]:
    inputs = set()
    for text in _strings(document):
        resolved = re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::?-([^}]*))?\}", lambda m: m.group(1) or "", text)
        if re.match(r"\.{1,2}/\S+$", resolved):
            inputs.add(resolved.split(":")[0].removeprefix("./"))
    return inputs


def test_every_relative_compose_input_has_an_owner() -> None:
    versioned = _versioned_files()
    assert len(versioned) == len(set(versioned))

    # Every overlay that the wrapper can pass for DEV or TEST follows the version.
    overlays = set(re.findall(r'\$\{root\}/(docker-compose[\w.-]*\.ya?ml)',
                              COMPOSE_LIBRARY.read_text(encoding="utf-8")))
    assert overlays
    assert overlays | {"docker-compose.dev.yml", "docker-compose.test.yml"} <= set(versioned)

    inputs: set[str] = set()
    for name in versioned:
        path = REPO_ROOT / name
        assert path.is_file(), f"{name}: remove it from CHANNEL_COMPOSE_FILES"
        if not name.startswith("docker-compose"):
            continue
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeLoader)
        assert "include" not in document
        assert not any("extends" in service for service in document.get("services", {}).values() if service)
        inputs |= _relative_inputs(document)

    assert "config/runtime.defaults.env" in inputs and "scripts/postgres_entrypoint.sh" in inputs
    unowned = inputs - set(versioned) - HOST_TOOLING - HOST_STATE
    assert not unowned, (
        f"{sorted(unowned)}: add each file to CHANNEL_COMPOSE_FILES in scripts/deploy_channel.sh. "
        "DEV and TEST need that script installed before a version may use the file."
    )
    # Tooling must stay installed: a version may never replace what the supervisor runs.
    assert not set(versioned) & HOST_TOOLING
    tracked = subprocess.check_output(["git", "ls-files", "--", *sorted(HOST_STATE)], cwd=REPO_ROOT, text=True)
    assert all(line.endswith("/.gitkeep") for line in tracked.splitlines())
