"""Check a candidate against the launch commands of the pinned channel Compose roots (#6992).

A deploy root installed before #7153 does not start a new image with that image's own
``docker-compose.yaml``. The deploy supervisor runs the Compose files of the source installation,
which can be many merges older than the candidate. Retire this module when every DEV and TEST root
installs the deployed version's own Compose files. On 2026-12-25 a merge made ``python -m app.workers.outbox_worker``
exit at once while those roots still ran it, and eleven DEV deploys failed at the health stage.

This module records which entrypoints the pinned roots run (a snapshot committed under
``config/deploy``) and checks that a candidate source tree still provides each of them:

* ``python -m <module>``: the module exists where the service's working directory puts it, it has a
  ``__main__`` block, and that block does not only exit;
* ``python -m app.cli <words>``: the Click command path still exists (``--help`` exits 0);
* ``python -m <module> <words>`` for any other module: each word is still a string literal in
  that module, where its argument parser or dispatch names it;
* ``bash /app/<script>.sh`` or ``python /app/<file>.py``: the file exists, unless the root mounts it into the container.

A refusal carries a named reason, so a broken launch is seen before merge instead of as a health
timeout on DEV.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

SNAPSHOT_SCHEMA = "pinned-compose-entrypoints.v1"
DEFAULT_SNAPSHOT = Path("config/deploy/pinned_compose_entrypoints.json")
# The Compose files a DEV or TEST deploy passes from its root (scripts/deploy_channel.sh and
# app/ops/postgres_deploy_linux.py); a file a revision lacks is skipped.
ROOT_COMPOSE_FILES = (
    "docker-compose.yaml",
    "docker-compose.dev.yml",
    "docker-compose.test.yml",
    "docker-compose.full-host-vault.yml",
    "docker-compose.test-vault.yml",
    "docker-compose.bws.yml",
)
CONTAINER_APP_ROOT = PurePosixPath("/app")
# Click command groups: ``--help`` on a command path only parses arguments and exits.
CLICK_MODULES = frozenset({"app.cli"})

MISSING = "pinned_entrypoint_missing"
NOT_RUNNABLE = "pinned_entrypoint_not_runnable"
EXITS = "pinned_entrypoint_exits"
COMMAND_MISSING = "pinned_entrypoint_command_missing"
SCRIPT_MISSING = "pinned_entrypoint_script_missing"

_MODULE = re.compile(
    r"\bpython3?\s+-m\s+\"?(?:\$\$?\{[A-Z_]+:-)?([A-Za-z_][\w.]*)\}?\"?((?:[ \t]+[a-z][\w-]*)*)"
)
# A shell script or a Python file run by path, with single-letter interpreter flags
# such as ``bash -p`` and ``python -I -S``.
_SCRIPT = re.compile(
    r"\b(?:bash(?:\s+-[A-Za-z]+)*\s+(/app/[\w./-]+\.sh)|python3?(?:\s+-[A-Za-z]+)*\s+(/app/[\w./-]+\.py))\b"
)
_ENV = re.compile(r"\$\{[A-Z_]+:-([^}]*)\}")


@dataclass(frozen=True)
class Entrypoint:
    service: str
    kind: str  # "module" or "script"
    target: str
    words: tuple[str, ...] = ()
    working_dir: str = str(CONTAINER_APP_ROOT)


@dataclass(frozen=True)
class Refusal:
    service: str
    target: str
    reason: str

    def line(self) -> str:
        return (f"pinned compose entrypoint refused: service={self.service} "
                f"target={self.target} reason={self.reason}")


def _command_text(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(str(part) for part in value)
    return str(value) if value is not None else ""


def _compose_loader() -> type:
    import yaml

    class ComposeLoader(yaml.SafeLoader):
        """Safe loading that reads Compose merge tags (``!override``, ``!reset``) as plain values."""

    def untagged(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
        if isinstance(node, yaml.MappingNode):
            return loader.construct_mapping(node, deep=True)
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node, deep=True)
        if isinstance(node, yaml.ScalarNode):
            return loader.construct_scalar(node)
        return None

    ComposeLoader.add_multi_constructor("!", untagged)
    return ComposeLoader


def _merge_services(compose_texts: Iterable[str]) -> dict[str, dict[str, Any]]:
    import yaml

    loader = _compose_loader()
    services: dict[str, dict[str, Any]] = {}
    for text in compose_texts:
        document = yaml.load(text, Loader=loader) or {}  # noqa: S506 - SafeLoader subclass
        for name, spec in (document.get("services") or {}).items():
            if not isinstance(spec, dict):
                continue
            merged = services.setdefault(name, {"volumes": []})
            for key in ("command", "entrypoint", "working_dir", "healthcheck"):
                if key in spec:
                    merged[key] = spec[key]
            merged["volumes"].extend(spec.get("volumes") or [])
    return services


def _mounted_targets(volumes: list[Any]) -> set[str]:
    targets = set()
    for volume in volumes:
        if isinstance(volume, str) and ":" in volume:
            targets.add(volume.split(":")[1])
        elif isinstance(volume, dict) and volume.get("target"):
            targets.add(str(volume["target"]))
    return targets


def extract_entrypoints(compose_texts: Iterable[str]) -> list[Entrypoint]:
    """The module and script entrypoints that the merged Compose services launch."""
    found: dict[tuple[Any, ...], Entrypoint] = {}
    for service, spec in sorted(_merge_services(compose_texts).items()):
        working_dir = _ENV.sub(lambda m: m.group(1), str(spec.get("working_dir") or CONTAINER_APP_ROOT))
        raw_healthcheck = spec.get("healthcheck")
        healthcheck: dict[str, Any] = raw_healthcheck if isinstance(raw_healthcheck, dict) else {}
        text = " ".join(_command_text(spec.get(key)) for key in ("entrypoint", "command"))
        text += " " + _command_text(healthcheck.get("test"))
        for match in _MODULE.finditer(text):
            entry = Entrypoint(service, "module", match.group(1), tuple(match.group(2).split()), working_dir)
            found[(service, entry.kind, entry.target, entry.words)] = entry
        mounted = _mounted_targets(spec.get("volumes") or [])
        for match in _SCRIPT.finditer(text):
            target = match.group(1) or match.group(2)
            if target not in mounted:
                entry = Entrypoint(service, "script", target, (), working_dir)
                found[(service, entry.kind, entry.target, entry.words)] = entry
    return list(found.values())


def _host_dir(candidate: Path, container_dir: str) -> Path | None:
    try:
        relative = PurePosixPath(container_dir).relative_to(CONTAINER_APP_ROOT)
    except ValueError:
        return None
    return candidate.joinpath(*relative.parts)


def _module_file(base: Path, module: str) -> Path | None:
    stem = base.joinpath(*module.split("."))
    for path in (stem.with_suffix(".py"), stem / "__main__.py"):
        if path.is_file():
            return path
    return None


def _is_main_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
        return False
    sides = [node.test.left, *node.test.comparators]
    names = {s.id for s in sides if isinstance(s, ast.Name)}
    values = {s.value for s in sides if isinstance(s, ast.Constant)}
    return names == {"__name__"} and values == {"__main__"}


def _only_exits(body: list[ast.stmt]) -> bool:
    """True when the main block does nothing but exit with an error or a message."""
    if len(body) != 1:
        return False
    node = body[0]
    call = node.exc if isinstance(node, ast.Raise) else node.value if isinstance(node, ast.Expr) else None
    if not isinstance(call, ast.Call) or not call.args:
        return False
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    arg = call.args[0]
    return name in {"SystemExit", "exit"} and isinstance(arg, ast.Constant) and arg.value not in (0, None)


def _check_module(candidate: Path, entry: Entrypoint, probe_commands: bool) -> str | None:
    base = _host_dir(candidate, entry.working_dir)
    path = _module_file(base, entry.target) if base is not None else None
    if base is None or path is None:
        return MISSING
    if path.name != "__main__.py":
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        guards = [node for node in tree.body if isinstance(node, ast.If) and _is_main_guard(node)]
        if not guards:
            return NOT_RUNNABLE
        if all(_only_exits(guard.body) for guard in guards):
            return EXITS
        if entry.target not in CLICK_MODULES and entry.words:
            # Running these modules can start real work, so their subcommands are read, not run.
            literals = {node.value for node in ast.walk(tree)
                        if isinstance(node, ast.Constant) and isinstance(node.value, str)}
            if not set(entry.words) <= literals:
                return COMMAND_MISSING
    if probe_commands and entry.words and entry.target in CLICK_MODULES:
        env = dict(os.environ, PYTHONPATH=str(base), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(
            [sys.executable, "-m", entry.target, *entry.words, "--help"],
            cwd=base, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=120, check=False,
        )
        if result.returncode != 0:
            return COMMAND_MISSING
    return None


def check_candidate(candidate: Path, entrypoints: Iterable[Entrypoint], *,
                    probe_commands: bool = True) -> list[Refusal]:
    """Every pinned entrypoint the candidate source tree no longer provides."""
    refusals = []
    for entry in entrypoints:
        if entry.kind == "module":
            reason = _check_module(candidate, entry, probe_commands)
        else:
            script = _host_dir(candidate, entry.target)
            reason = None if script is not None and script.is_file() else SCRIPT_MISSING
        if reason is not None:
            refusals.append(Refusal(entry.service, " ".join((entry.target, *entry.words)), reason))
    return refusals


def _git_show(repo: Path, revision: str, path: str) -> str | None:
    result = subprocess.run(["git", "-C", str(repo), "show", f"{revision}:{path}"],
                            capture_output=True, text=True, check=False)
    return result.stdout if result.returncode == 0 else None


def root_entrypoints(repo: Path, revision: str) -> list[Entrypoint]:
    """The entrypoints a pinned root at ``revision`` launches, read from git."""
    texts = [text for name in ROOT_COMPOSE_FILES if (text := _git_show(repo, revision, name)) is not None]
    if not texts:
        raise ValueError(f"no compose files at {revision}")
    return extract_entrypoints(texts)


def load_snapshot(path: Path) -> dict[str, list[Entrypoint]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != SNAPSHOT_SCHEMA:
        raise ValueError("unknown pinned compose entrypoint snapshot schema")
    return {
        root["revision"]: [
            Entrypoint(e["service"], e["kind"], e["target"], tuple(e["words"]), e["working_dir"])
            for e in root["entrypoints"]
        ]
        for root in data["roots"]
    }


def render_snapshot(roots: dict[str, tuple[list[str], list[Entrypoint]]]) -> str:
    payload = {
        "schema": SNAPSHOT_SCHEMA,
        "roots": [
            {"revision": revision, "used_by": used_by,
             "entrypoints": [asdict(e) | {"words": list(e.words)} for e in entries]}
            for revision, (used_by, entries) in sorted(roots.items())
        ],
    }
    return json.dumps(payload, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    check = sub.add_parser("check", help="refuse a candidate tree that lacks a pinned entrypoint")
    check.add_argument("--candidate", type=Path, default=Path("."))
    check.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT)
    snap = sub.add_parser("snapshot", help="print the snapshot for pinned root revisions")
    snap.add_argument("--repo", type=Path, default=Path("."))
    snap.add_argument("--root", action="append", required=True, metavar="REVISION=CHANNEL[,CHANNEL]")
    args = parser.parse_args(argv)
    if args.action == "snapshot":
        roots: dict[str, tuple[list[str], list[Entrypoint]]] = {}
        for spec in args.root:
            revision, _, used_by = spec.partition("=")
            roots[revision] = (sorted(filter(None, used_by.split(","))), root_entrypoints(args.repo, revision))
        sys.stdout.write(render_snapshot(roots))
        return 0
    candidate = args.candidate.resolve()
    snapshot = args.snapshot if args.snapshot.is_absolute() else candidate / args.snapshot
    refusals = [r for entries in load_snapshot(snapshot).values() for r in check_candidate(candidate, entries)]
    for refusal in dict.fromkeys(refusals):
        print(refusal.line(), file=sys.stderr)
    return 1 if refusals else 0


if __name__ == "__main__":
    raise SystemExit(main())
