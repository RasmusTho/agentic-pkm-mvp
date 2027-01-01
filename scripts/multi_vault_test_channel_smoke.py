"""MVR-07A. Fixture-only smoke, never a deployment command.

Operator inputs: MVR_TEST_SANDBOX_ROOT (private existing scratch directory),
MVR_TEST_BASELINE_ROOT (standing fixture state, including registry and ledger).
Manifest: {"bindings":[{"id":"a","root":"/absolute/sandbox/a"}, ...]}.
Both roots must be new direct children. No runtime configuration comes from the manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MARK = ".mvr-owner"


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("fixture isolation check failed")


def identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode))
    return info.st_dev, info.st_ino


def fingerprint(root: Path) -> bytes:
    """Compare the complete fixture baseline, including revisions and intent mode."""
    digest = hashlib.sha256()
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        digest.update(
            repr(
                (path.relative_to(root), info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)
            ).encode()
        )
        if stat.S_ISREG(info.st_mode):
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
        else:
            require(stat.S_ISDIR(info.st_mode))
    return digest.digest()


def preflight(manifest: Path, env: dict[str, str]):
    require(not manifest.is_symlink() and manifest.is_file() and manifest.stat().st_size <= 8192)

    def unique(pairs):
        require(len(dict(pairs)) == len(pairs))
        return dict(pairs)

    data = json.loads(manifest.read_bytes(), object_pairs_hook=unique)
    require(
        isinstance(data, dict)
        and set(data) == {"bindings"}
        and isinstance(data["bindings"], list)
        and len(data["bindings"]) == 2
    )
    configured = Path(env["MVR_TEST_SANDBOX_ROOT"])
    require(configured.is_absolute() and configured.resolve(strict=True) == configured)
    sandbox = configured
    require(sandbox != Path("/") and sandbox.is_dir() and shutil.rmtree.avoids_symlink_attacks)
    require(
        not any(
            env.get(k, "test").strip().lower() in {"prod", "production", "dev", "native"}
            for k in ("PKM_CHANNEL", "PKM_ENVIRONMENT")
        )
    )
    require(not REPO.is_relative_to(sandbox))
    require(sandbox.stat().st_uid == os.geteuid() and not sandbox.stat().st_mode & 0o022)
    baseline = Path(env["MVR_TEST_BASELINE_ROOT"]).resolve(strict=True)
    require(baseline.is_dir() and baseline != sandbox and not sandbox.is_relative_to(baseline))
    require(not baseline.is_relative_to(sandbox))
    excluded = [baseline, REPO / "vault", REPO / "vault-test", REPO / "vault-dev"]
    for key, raw in env.items():
        # Include the channel prefix/suffix spellings used by native launchers
        # and Compose, even if the single-root channel adapter ignores one.
        selector = re.fullmatch(
            r"(?:(?:TEST|PROD|DEV|NATIVE|HOST)_)?VAULT_(?:ROOT|PATH|DIR)"
            r"(?:_(?:TEST|PROD|DEV|NATIVE|HOST))?",
            key,
        )
        if raw.strip() and (
            selector
            or key
            in {
                "WATCHER_VAULT_PATH",
                "MCP_VAULT_ROOT",
                "EPISODES_VAULT_ROOT",
                "INSTANCE_VAULT_REGISTRY_PATH",
                "INSTANCE_OWNERSHIP_ROOT",
                "INSTANCE_STATE_ROOT",
                "HOST_GLOBAL_ROOT",
                "VAULT_HOST_ROOT",
                "DEPLOY_VAULT_HOST_ROOT",
                "DEPLOY_VAULT_CONTAINER_ROOT",
            }
        ):
            protected = Path(raw.strip()).expanduser()
            require(protected.is_absolute())
            excluded.append(protected.resolve())
    roots, ids = [], []
    for item in data["bindings"]:
        require(
            isinstance(item, dict)
            and set(item) == {"id", "root"}
            and re.fullmatch(r"[a-z0-9]{1,32}", item["id"]) is not None
        )
        root = Path(item["root"])
        require(root.is_absolute() and ".." not in root.parts and root.parent == sandbox)
        require(root.resolve() == root and not os.path.lexists(root))
        require(
            all(
                not (root.is_relative_to(other) or other.is_relative_to(root)) for other in excluded
            )
        )
        ids.append(item["id"])
        roots.append(root)
    require(len(set(ids)) == len(set(roots)) == 2)
    require(all(not sandbox.is_relative_to(path) for path in excluded))
    return sandbox, baseline, roots, ids


class OwnedDirectory:
    """Only an exclusively created directory bearing this invocation's private marker."""

    def __init__(self, path: Path, nonce: bytes) -> None:
        self.path = path
        self.nonce = nonce
        self.marker = path / MARK
        self.parent = identity(path.parent)
        path.mkdir(mode=0o700)
        self.created = identity(path)
        require(path.resolve(strict=True) == path and identity(path.parent) == self.parent)
        # Pin the directory descriptor while writing the ownership proof.
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            actual = os.fstat(directory)
            require((actual.st_dev, actual.st_ino) == self.created)
            fd = os.open(
                MARK,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                mode=0o600,
                dir_fd=directory,
            )
        finally:
            os.close(directory)
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(nonce)
            self.marker_id = os.fstat(handle.fileno()).st_ino

    def evidence(self) -> dict:
        return {
            "parent": self.parent,
            "created": self.created,
            "marker": self.marker_id,
            "nonce": self.nonce.decode(),
        }

    def verify(self) -> None:
        self.verify_marker(self.path, self.evidence())

    @staticmethod
    def verify_marker(path: Path, owner: dict) -> None:
        require(path.resolve(strict=True) == path)
        require(
            identity(path.parent) == tuple(owner["parent"])
            and identity(path) == tuple(owner["created"])
        )
        with os.fdopen(
            os.open((path / MARK), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
        ) as stream:
            info = os.fstat(stream.fileno())
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_ino == owner["marker"]
                and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600
            )
            require(stream.read(len(owner["nonce"].encode()) + 1) == owner["nonce"].encode())

    def cleanup(self) -> None:
        self.verify()
        # Isolate the checked inode from the public fixture name. A replacement
        # at the old name is never part of this cleanup.
        original = self.path
        holding = original.with_name(".remove-" + secrets.token_hex(24))
        self.path.rename(holding)
        self.path = holding
        self.marker = holding / MARK
        self.verify()
        shutil.rmtree(self.path)
        require(not os.path.lexists(original))
        require(not os.path.lexists(self.path))


def worker(
    state: Path, roots: list[Path], *, owned: list[OwnedDirectory], inject_failure: bool
) -> dict:
    # A fresh interpreter also isolates module singletons, projections, selection
    # stores and the memory backend. Never inherit a DB URL, provider or .env cwd.
    program = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.multi_vault_test_channel_smoke import OwnedDirectory
from tests.helpers.multi_vault_fixture import exercise

proof = json.load(sys.stdin)
roots = [Path(p) for p in sys.argv[2:]]
for path, owner in zip([Path.cwd(), *roots], proof["owned"], strict=True):
    OwnedDirectory.verify_marker(path, owner)
result = exercise(Path.cwd(), roots, inject_failure=proof["failure"])
print(json.dumps(result))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(REPO), *map(str, roots)],
        cwd=state,
        env={
            "PATH": os.defpath,
            "HOME": str(state),
            "TMPDIR": str(state),
            "PKM_ENVIRONMENT": "test",
            "PKM_CHANNEL": "test",
            "STORE_BACKEND": "memory",
            "INDEX_OUTBOX_PATH": str(state / "outbox.jsonl"),
            "VAULT_INBOX_DIR_REL": "Inbox",
            "XDG_CACHE_HOME": str(state),
            "XDG_CONFIG_HOME": str(state),
        },
        input=json.dumps(
            {"failure": inject_failure, "owned": [item.evidence() for item in owned]}
        ).encode(),
        capture_output=True,
        timeout=180,
        check=True,
    )
    return json.loads(result.stdout.splitlines()[-1])


def run_smoke(manifest: Path, *, channel: str, inject_failure: bool = False) -> dict:
    receipt = {"status": "FAIL", "teardown": False, "baseline_unchanged": False}
    try:
        require(channel == "test")
        sandbox, baseline, roots, ids = preflight(manifest, dict(os.environ))
        original = fingerprint(baseline)
        nonce = secrets.token_hex(24)
        state = sandbox / f".mvr-{nonce}"
        sha = (
            subprocess.check_output(
                ["git", "-C", str(REPO), "rev-parse", "HEAD"], stderr=subprocess.DEVNULL
            )
            .decode()
            .strip()
        )
        require(bool(re.fullmatch("[0-9a-f]{40}", sha)))
        try:
            with ExitStack() as stack:
                owned = []
                parent = identity(sandbox)
                for root in [state, *roots]:
                    require(sandbox.resolve(strict=True) == sandbox and identity(sandbox) == parent)
                    entry = OwnedDirectory(root, nonce.encode())
                    owned.append(entry)
                    stack.callback(entry.cleanup)
                for entry in owned:
                    entry.verify()
                    require(set(entry.path.iterdir()) == {entry.marker})
                result = worker(state, roots, owned=owned, inject_failure=inject_failure)
            require(not any(os.path.lexists(root) for root in (state, *roots)))
            receipt["teardown"] = True
        finally:
            receipt["baseline_unchanged"] = fingerprint(baseline) == original
        if receipt["baseline_unchanged"] and all(
            result[key] is True for key in ("sessions", "dimension", "write", "health")
        ):
            require(bool(re.fullmatch("authority_receipt_[0-9a-f]{32}", result["receipt_id"])))
            receipt.update(
                status="PASS",
                sha=sha,
                fixture_ids=ids,
                receipt_id=result["receipt_id"],
                sessions=True,
                dimension=True,
                write=True,
                health=True,
            )
    except Exception:
        # Keep exceptions, runtime logs, paths and fixture data off both receipt streams.
        pass
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", required=True)
    parser.add_argument("--fixture-manifest", type=Path, required=True)
    parser.add_argument("--json", action="store_true", required=True)
    args = parser.parse_args()
    receipt = run_smoke(args.fixture_manifest, channel=args.channel)
    print(json.dumps(receipt, sort_keys=True))
    return int(receipt["status"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
