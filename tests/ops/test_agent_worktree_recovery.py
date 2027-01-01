from __future__ import annotations

import json
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import agent_worktree


SOURCE = Path(__file__).resolve().parents[2]
OWNER = "retained-local-owner"
BRANCH = "codex/retained-local-candidate"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _fixture_mount(repo: Path) -> Path:
    if sys.platform == "darwin" and os.stat(repo).st_dev != os.stat("/").st_dev:
        return Path("/System/Volumes/Data")
    return Path("/")


@pytest.fixture
def retained(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for key in list(os.environ):
        if key.startswith("GIT_CONFIG_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(agent_worktree, "_recovery_snapshot_identity", lambda *_: "fixture-snapshot")
    monkeypatch.setattr(agent_worktree, "_recovery_system_configs",
                        lambda *_: (home / "xcode-gitconfig", home / "system-gitconfig"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.name", "Recovery Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "base.txt").write_text("base\n")
    (repo / ".gitignore").write_text("ignored-private\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fixture base")
    worktree = tmp_path / "worker"
    _git(repo, "worktree", "add", "-b", BRANCH, str(worktree))
    (worktree / "committed.py").write_text("unpublished = True\n")
    _git(worktree, "add", "committed.py")
    _git(worktree, "commit", "-m", "unpublished fixture candidate")
    registration = agent_worktree.register_worktree(repo, worktree=worktree, owner=OWNER, now=10, ttl_seconds=1)
    head = _git(worktree, "rev-parse", "HEAD")
    return repo, worktree, registration, head


def _report(retained, **overrides):
    repo, worktree, registration, head = retained
    arguments = {"worktree": worktree, "owner": OWNER, "branch": BRANCH,
                 "generation": registration["generation"], "expected_head": head,
                 "snapshot_root": _fixture_mount(repo)}
    arguments.update(overrides)
    return agent_worktree.recovery_report(repo, **arguments)


def _cli(retained, *, snapshot_root=None, attest_fixture=True, audit_candidate_writes=False, global_args=()):
    repo, worktree, registration, head = retained
    script = str(SOURCE / "scripts/agent_worktree.py")
    command = [sys.executable, "-B", script]
    if attest_fixture:
        # Substitute the kernel mount attestation only in this test process.
        command = [sys.executable, "-B", "-c", """
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
audit_root = sys.argv.pop(1)
config_home = Path(sys.argv.pop(1))
from scripts import agent_worktree
agent_worktree._recovery_snapshot_identity = lambda *_: "fixture-snapshot"
agent_worktree._recovery_system_configs = lambda *_: (config_home / "xcode-gitconfig", config_home / "system-gitconfig")
def reject_live_resolution(_path):
    raise AssertionError("recovery attempted live path canonicalization")
agent_worktree._canonical = reject_live_resolution
if audit_root:
    def reject_candidate_writes(event, values):
        if event == "open" and values[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
            name = values[0]
            if isinstance(name, (str, bytes)) and Path(os.fsdecode(name)).is_relative_to(audit_root):
                raise AssertionError("attempted write in the original worktree")
    sys.addaudithook(reject_candidate_writes)
raise SystemExit(agent_worktree.main())
""", str(SOURCE), str(worktree) if audit_candidate_writes else "", str(repo.parent / "home")]
    return subprocess.run(
        [*command, "--cwd", str(repo), *global_args,
         "recovery-report", "--worktree", str(worktree), "--owner", OWNER, "--branch", BRANCH,
         "--generation", registration["generation"], "--expected-head", head,
         "--snapshot-root", str(snapshot_root or _fixture_mount(repo))],
        cwd=repo, capture_output=True, text=True, timeout=30,
    )


@pytest.mark.parametrize("dirty", [False, True])
def test_recovery_cli_binds_candidate_without_writes(retained, dirty):
    repo, worktree, registration, head = retained
    if dirty:
        (worktree / "base.txt").write_text("staged content must not be printed\n")
        _git(worktree, "add", "base.txt")
        (worktree / "base.txt").write_text("unstaged content must not be printed\n")
        (worktree / "local.py").write_text("untracked content must not be printed\n")
    (worktree / "ignored-private").write_text("private content must not be read or printed\n")
    registry = agent_worktree._default_registry_path(repo)
    payload = json.loads(registry.read_text())
    payload["worktrees"][str(worktree)]["unrecognized_private_field"] = "do not emit this value"
    registry.write_text(json.dumps(payload))
    trap = repo / "helper-ran"
    helper = repo / "fsmonitor-helper"
    helper.write_text(f"#!/bin/sh\ntouch '{trap}'\n")
    helper.chmod(0o700)
    _git(repo, "config", "core.fsmonitor", str(helper))
    index = Path(_git(worktree, "rev-parse", "--git-path", "index"))
    before_index = index.read_bytes()
    before_registry = registry.read_bytes()
    before_objects = sorted(str(p.relative_to(repo / ".git")) for p in (repo / ".git/objects").rglob("*"))
    result = _cli(retained)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["authority"] == "observation-only"
    assert report["ownership_transferred"] is False
    assert report["writer_absence"] == "not-proven"
    assert report["process_closure"] == "unknown"
    assert report["preservation_backup"] is False
    assert report["registration"]["owner"] == OWNER
    assert report["registration"]["generation"] == registration["generation"]
    assert report["registration"]["expires_at"] == 11  # Expiry was not renewed.
    assert report["candidate"]["head"] == head
    assert len(report["candidate"]["index_flags_sha256"]) == 64
    assert len(report["candidate"]["raw_worktree_sha256"]) == 64
    assert len(report["registry_sha256"]) == 64
    assert report["candidate"]["clean"] is not dirty
    assert len(report["candidate_sha256"]) == 64
    assert "must not" not in result.stdout
    assert "ignored-private" not in result.stdout
    assert "do not emit this value" not in result.stdout
    assert registry.read_bytes() == before_registry
    assert index.read_bytes() == before_index
    assert not trap.exists()
    assert sorted(str(p.relative_to(repo / ".git")) for p in (repo / ".git/objects").rglob("*")) == before_objects
    assert _git(worktree, "rev-parse", "HEAD") == head
    if dirty:
        assert {entry["path"]: entry["status"] for entry in report["candidate"]["files"]} == {
            "base.txt": "MM", "local.py": "??"}
        (worktree / "local.py").write_text("changed untracked content\n")
        changed = json.loads(_cli(retained).stdout)
        assert changed["candidate_sha256"] != report["candidate_sha256"]
        _git(worktree, "add", "base.txt")
        staged = json.loads(_cli(retained).stdout)
        assert staged["candidate"]["index_sha256"] != changed["candidate"]["index_sha256"]
        assert staged["candidate_sha256"] != changed["candidate_sha256"]
        assert staged["candidate"]["head"] == head


@pytest.mark.parametrize("change", ["owner", "branch", "generation", "head", "bytes", "registry",
                                  "registry-envelope", "foreign-registry", "policy-metadata"])
def test_recovery_report_refuses_drift(retained, monkeypatch, change):
    repo, worktree, registration, _head = retained
    if change in {"owner", "branch", "generation", "head"}:
        key = "expected_head" if change == "head" else change
        value = "0" * 40 if change == "head" else ("0" * 32 if change == "generation" else "foreign")
        with pytest.raises(agent_worktree.WorktreeLifecycleError):
            _report(retained, **{key: value})
        return
    (worktree / "base.txt").write_text("first candidate\n")
    original = agent_worktree._recovery_candidate
    calls = 0

    def changed_candidate(*args):
        nonlocal calls
        calls += 1
        result = original(*args)
        if calls == 1:
            if change == "bytes":
                (worktree / "base.txt").write_text("other candidate\n")
            elif change == "policy-metadata":
                policy = repo / ".git/info/exclude"
                info = policy.stat()
                os.utime(policy, ns=(info.st_atime_ns, info.st_mtime_ns - 1_000_000_000))
            else:
                registry = agent_worktree._default_registry_path(repo)
                payload = json.loads(registry.read_text())
                if change == "registry-envelope":
                    payload["unrelated_envelope"] = "changed"
                elif change == "foreign-registry":
                    payload["worktrees"]["unrelated"] = {"status": "changed"}
                else:
                    payload["worktrees"][str(worktree)]["heartbeat_at"] = registration["heartbeat_at"] + 0.5
                registry.write_text(json.dumps(payload))
        return result

    monkeypatch.setattr(agent_worktree, "_recovery_candidate", changed_candidate)
    with pytest.raises(agent_worktree.WorktreeLifecycleError, match="changed"):
        _report(retained)


@pytest.mark.parametrize("case", ["symlink", "fifo", "hardlink", "aggregate", "count", "git-bytes", "ignored", "malformed", "missing"])
def test_recovery_report_bounds_and_exclusions(retained, monkeypatch, case):
    repo, worktree, _registration, _head = retained
    if case == "ignored":
        (worktree / "ignored-private").write_bytes(b"secret" * 100)
        tracked_bytes = sum((worktree / name).stat().st_size for name in (
            "base.txt", "committed.py", ".gitignore"))
        monkeypatch.setattr(agent_worktree, "RECOVERY_MAX_CONTENT_BYTES", tracked_bytes)
        assert _report(retained)["candidate"]["files"] == []
        return
    if case == "symlink":
        target = repo / "private-target"
        target.write_text("never traverse this input")
        (worktree / "local").symlink_to(target)
    elif case == "fifo":
        # An untracked FIFO is not a Git candidate. A tracked path replaced by a FIFO is.
        (worktree / "base.txt").unlink()
        os.mkfifo(worktree / "base.txt")
    elif case == "hardlink":
        os.link(worktree / "base.txt", worktree / "linked")
    elif case == "aggregate":
        (worktree / "base.txt").write_text("too large")
        monkeypatch.setattr(agent_worktree, "RECOVERY_MAX_CONTENT_BYTES", 1)
        def no_content_hash(*_args, **_kwargs):
            raise AssertionError("aggregate validation must precede content hashing")
        monkeypatch.setattr(agent_worktree.hashlib, "sha256", no_content_hash)
    elif case == "count":
        (worktree / "first").write_text("first")
        (worktree / "second").write_text("second")
        monkeypatch.setattr(agent_worktree, "RECOVERY_MAX_FILES", 1)
    elif case == "git-bytes":
        monkeypatch.setattr(agent_worktree, "RECOVERY_MAX_GIT_BYTES", 1)
        with pytest.raises(agent_worktree.WorktreeLifecycleError, match="byte bound"):
            agent_worktree._recovery_git(worktree, "rev-parse", "HEAD")
        return
    else:
        registry = agent_worktree._default_registry_path(repo)
        if case == "malformed":
            registry.write_text("not json")
        else:
            registry.unlink()
    with pytest.raises(agent_worktree.WorktreeLifecycleError):
        _report(retained)
    if case == "missing":
        assert not agent_worktree._default_registry_path(repo).exists()


def test_recovery_report_keeps_deleted_paths_and_literal_names(retained):
    _repo, worktree, _registration, _head = retained
    (worktree / "base.txt").unlink()
    (worktree / "literal\nname.py").write_text("retained data\n")
    result = _report(retained)
    entries = {entry["path"]: entry for entry in result["candidate"]["files"]}
    assert entries["base.txt"] == {"path": "base.txt", "status": " D", "worktree": "absent"}
    assert entries["literal\nname.py"]["status"] == "??"
    assert entries["literal\nname.py"]["size"] == len("retained data\n")


def test_recovery_cli_distinguishes_staged_delete_from_recreated_untracked_file(retained):
    _repo, worktree, _registration, _head = retained
    _git(worktree, "rm", "--cached", "base.txt")
    result = _cli(retained)
    assert result.returncode == 0, result.stdout
    entries = json.loads(result.stdout)["candidate"]["files"]
    assert [(entry["status"], entry["path"]) for entry in entries] == [
        ("D ", "base.txt"), ("??", "base.txt"),
    ]
    assert entries[1]["sha256"] == hashlib.sha256(b"base\n").hexdigest()


@pytest.mark.parametrize("invalid", ["tree-head", "missing-staged-blob"])
def test_recovery_cli_refuses_invalid_candidate_object_types(retained, invalid):
    repo, worktree, registration, head = retained
    if invalid == "tree-head":
        head = _git(worktree, "rev-parse", "HEAD^{tree}")
        (repo / ".git/refs/heads" / BRANCH).write_text(head + "\n")
    else:
        _git(worktree, "update-index", "--add", "--cacheinfo", f"100644,{'1' * 40},missing")
    result = _cli((repo, worktree, registration, head))
    assert result.returncode == 1
    assert "Git object is missing or has the wrong type" in json.loads(result.stdout)["error"]


def test_recovery_bounds_commit_before_materializing_metadata(retained, tmp_path, monkeypatch):
    repo, worktree, registration, _head = retained
    message = tmp_path / "commit-message"
    message.write_text("x" * 32768)
    _git(worktree, "commit", "--allow-empty", "-F", str(message))
    head = _git(worktree, "rev-parse", "HEAD")
    monkeypatch.setattr(agent_worktree, "RECOVERY_MAX_GIT_BYTES", 8192)
    original_git = agent_worktree._recovery_git

    def metadata_only(path, *args, **kwargs):
        assert args != ("cat-file", "--batch"), "oversized commit was materialized"
        return original_git(path, *args, **kwargs)

    monkeypatch.setattr(agent_worktree, "_recovery_git", metadata_only)
    with pytest.raises(agent_worktree.WorktreeLifecycleError, match="commit or tree exceeds"):
        _report((repo, worktree, registration, head))


def test_recovery_bounds_packed_delta_bases_before_materialization():
    target, base, loose = "a" * 40, "b" * 40, "0" * 40

    def metadata_only(*args, input_data):
        assert args[1].startswith("--batch-check")
        if input_data == (target + "\n").encode():
            return f"{target} tree 12 {base}\n".encode()
        assert input_data == (base + "\n").encode()
        return f"{base} tree 1024 {loose}\n".encode()

    with pytest.raises(agent_worktree.WorktreeLifecycleError, match="commit or tree exceeds"):
        agent_worktree._recovery_object_sizes(metadata_only, {target}, b"tree", 512)


def test_recovery_bounds_repeated_logical_delta_bases():
    first, second = "a" * 40, "b" * 40

    def metadata_only(*_args, input_data):
        if input_data == (first + "\n").encode():
            return f"{first} tree 24 {second}\n".encode()
        assert input_data == (second + "\n").encode()
        return f"{second} tree 32 {first}\n".encode()

    assert agent_worktree._recovery_object_sizes(metadata_only, {first}, b"tree", 128) == (
        {first: 24}, 72,
    )


def test_recovery_cli_observes_packed_candidate_metadata(retained):
    repo, _worktree, _registration, head = retained
    _git(repo, "repack", "-ad")
    assert list((repo / ".git/objects/pack").glob("*.pack"))
    result = _cli(retained)
    assert result.returncode == 0, result.stdout + result.stderr
    candidate = json.loads(result.stdout)["candidate"]
    assert candidate["head"] == head
    assert candidate["clean"]


@pytest.mark.parametrize("stage_mode, physical_mode, is_dirty", [(0o755, 0o655, True), (0o644, 0o654, False)])
def test_recovery_matches_git_owner_execute_mode(retained, stage_mode, physical_mode, is_dirty):
    repo, worktree, registration, _head = retained
    data = worktree / "directory/data"
    data.parent.mkdir()
    data.write_bytes(b"fixture")
    data.chmod(stage_mode)
    _git(repo, "config", "core.filemode", "true")
    _git(worktree, "add", "directory")
    _git(worktree, "commit", "-m", "Build nested tree fixture")
    head = _git(worktree, "rev-parse", "HEAD")
    data.chmod(physical_mode)
    assert bool(_git(worktree, "status", "--porcelain", "--", "directory/data")) is is_dirty
    candidate = _report((repo, worktree, registration, head))["candidate"]
    assert candidate["clean"] is not is_dirty
    if is_dirty:
        assert candidate["files"][0]["mode"] == physical_mode


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_recovery_cli_refuses_hidden_index_changes(retained, flag):
    _repo, worktree, _registration, _head = retained
    _git(worktree, "update-index", flag, "base.txt")
    (worktree / "base.txt").write_text("hidden unpublished content\n")
    index = Path(_git(worktree, "rev-parse", "--git-path", "index"))
    before = index.read_bytes()
    result = _cli(retained)
    assert result.returncode == 1, result.stdout
    assert json.loads(result.stdout)["ok"] is False
    assert "index" in json.loads(result.stdout)["error"]
    assert "hidden unpublished content" not in result.stdout
    assert index.read_bytes() == before  # Refusal must not clear or normalize the hints.
    assert (worktree / "base.txt").read_text() == "hidden unpublished content\n"


@pytest.mark.parametrize("damage", ["truncated", "checksum"])
def test_recovery_refuses_malformed_index_before_candidate_reads(retained, damage):
    _repo, worktree, _registration, _head = retained
    index = Path(_git(worktree, "rev-parse", "--git-path", "index"))
    data = index.read_bytes()
    index.write_bytes(data[:8] if damage == "truncated" else data[:-1] + bytes([data[-1] ^ 1]))
    result = _cli(retained)
    assert result.returncode == 1
    assert "index" in json.loads(result.stdout)["error"]


def test_recovery_refuses_intent_to_add_but_accepts_staged_empty_blobs(retained):
    _repo, worktree, _registration, _head = retained
    for number in range(82):
        (worktree / f"empty-{number}").write_bytes(b"")
    _git(worktree, "add", ".")
    accepted = _cli(retained)
    assert accepted.returncode == 0, accepted.stdout
    (worktree / "intent").write_bytes(b"")
    _git(worktree, "add", "-N", "intent")
    index = Path(_git(worktree, "rev-parse", "--git-path", "index"))
    before = index.read_bytes()
    refused = _cli(retained)
    assert refused.returncode == 1
    assert "index flags" in json.loads(refused.stdout)["error"]
    assert index.read_bytes() == before


def test_recovery_refuses_unsorted_index_with_valid_checksum(retained):
    _repo, worktree, _registration, _head = retained
    index = Path(_git(worktree, "rev-parse", "--git-path", "index"))
    data = index.read_bytes()
    def entry_end(start):
        end = data.index(b"\0", start + 62) + 1
        return start + ((end - start + 7) & ~7)
    first_end = entry_end(12)
    second_end = entry_end(first_end)
    body = data[:12] + data[first_end:second_end] + data[12:first_end] + data[second_end:-20]
    index.write_bytes(body + hashlib.sha1(body, usedforsecurity=False).digest())
    result = _cli(retained)
    assert result.returncode == 1
    assert "index" in json.loads(result.stdout)["error"]


def test_recovery_uses_snapshotted_ignore_precedence_without_reading_ignored_files(retained, tmp_path, monkeypatch):
    repo, worktree, _registration, _head = retained
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    global_policy = tmp_path / "global-ignore"
    global_policy.write_text("private*\n*.log\n")
    _git(repo, "config", "core.excludesfile", str(global_policy))
    (repo / ".git/info/exclude").write_text("!private-keep\nlocal-only\n")
    (worktree / ".gitignore").write_text("!keep.log\nignored-private\nignored-dir/\n")
    for name in ("private-hidden", "private-keep", "local-only", "drop.log", "keep.log", "visible"):
        (worktree / name).write_text(name)
    (worktree / "ignored-private").write_text("private bytes must not be opened")
    ignored_dir = worktree / "ignored-dir"
    ignored_dir.mkdir()
    for number in range(2565):
        (ignored_dir / str(number)).write_text("ignored material")
    expected = set(_git(worktree, "ls-files", "--others", "--exclude-standard").splitlines())
    original_open = os.open
    def refuse_ignored_content(path, *args, **kwargs):
        if os.fspath(path) in {"ignored-private", str(worktree / "ignored-private")}:
            raise AssertionError("ignored file content was opened")
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(agent_worktree.os, "open", refuse_ignored_content)
    report = _report(retained)["candidate"]
    actual = {item["path"] for item in report["files"] if item["status"] == "??"}
    assert actual == expected == {"private-keep", "keep.log", "visible"}
    assert report["observed_files"] == 6


@pytest.mark.parametrize("source", ["global", "repository", "root"])
def test_recovery_parses_each_ignore_file_like_git(retained, tmp_path, monkeypatch, source):
    repo, worktree, _registration, _head = retained
    policy = {
        "global": tmp_path / "global-ignore",
        "repository": repo / ".git/info/exclude",
        "root": worktree / ".gitignore",
    }[source]
    if source == "global":
        _git(repo, "config", "core.excludesfile", str(policy))
    policy.write_bytes(b"\xef\xbb\xbfprivate-bom\n")
    (worktree / "private-bom").write_text("fixture private data")
    assert _git(worktree, "check-ignore", "private-bom") == "private-bom"

    original_open = os.open

    def reject_private_read(path, *args, **kwargs):
        assert os.fspath(path) != "private-bom"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(agent_worktree.os, "open", reject_private_read)
    assert all(entry["path"] != "private-bom" for entry in _report(retained)["candidate"]["files"])


@pytest.mark.parametrize("source", ["global", "unversioned-repository"])
def test_recovery_does_not_activate_stale_worktree_config(retained, tmp_path, monkeypatch, source):
    repo, worktree, _registration, _head = retained
    global_rules = tmp_path / "ignore-global"
    global_rules.write_text("private-global\n")
    if source == "global":
        _git(repo, "config", "--global", "extensions.worktreeConfig", "true")
    else:
        _git(repo, "config", "extensions.worktreeConfig", "true")
        _git(repo, "config", "--unset", "core.repositoryformatversion")
    _git(repo, "config", "--global", "core.excludesfile", str(global_rules))
    harmless_rules = tmp_path / "ignore-empty"
    harmless_rules.write_text("")
    config_worktree = Path(_git(worktree, "rev-parse", "--git-path", "config.worktree"))
    config_worktree.write_text(f"[core]\nexcludesFile = {harmless_rules}\n")
    (worktree / "private-global").write_text("fixture private data")
    assert _git(worktree, "check-ignore", "private-global") == "private-global"

    original_open = os.open

    def reject_private_read(path, *args, **kwargs):
        assert os.fspath(path) not in {"private-global", "config.worktree"}
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(agent_worktree.os, "open", reject_private_read)
    assert _report(retained)["candidate"]["files"] == []


@pytest.mark.parametrize("setting,value", [
    ("core.worktree", "/outside-registered-worktree"),
    ("core.bare", "true"),
    ("extensions.objectformat", "sha1"),
])
def test_recovery_refuses_unsupported_effective_setup(retained, setting, value):
    repo, worktree, _registration, _head = retained
    if setting.startswith("core."):
        _git(repo, "config", "extensions.worktreeConfig", "true")
        _git(worktree, "config", "--worktree", setting, value)
    else:
        _git(repo, "config", setting, value)
    result = _cli(retained)
    assert result.returncode == 1
    assert ("redirected or bare" if setting.startswith("core.") else "needs version 1") in (
        json.loads(result.stdout)["error"]
    )


def test_recovery_refuses_parent_path_in_relative_excludes_before_reading(retained, tmp_path, monkeypatch):
    repo, worktree, _registration, _head = retained
    ancestor = tmp_path / "external"
    nested = ancestor / "more/nested"
    nested.mkdir(parents=True)
    (ancestor / "rules").write_text("private-relative\n")
    (tmp_path / "rules").write_text("")
    (worktree / "control-link").symlink_to(nested)
    _git(repo, "config", "core.excludesfile", "control-link/../../rules")
    (worktree / "private-relative").write_text("fixture private data")
    assert _git(worktree, "check-ignore", "private-relative") == "private-relative"

    original_open = os.open

    def reject_private_read(path, *args, **kwargs):
        assert os.fspath(path) != "private-relative"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(agent_worktree.os, "open", reject_private_read)
    with pytest.raises(agent_worktree.WorktreeLifecycleError, match="absolute configured"):
        _report(retained)


def test_recovery_expands_own_home_excludes_like_git(retained):
    repo, worktree, _registration, _head = retained
    rules = Path(os.environ["HOME"]) / "rules"
    rules.write_text("private-home\n")
    (worktree / "private-home").write_text("fixture private data")
    _git(repo, "config", "core.excludesfile", "~//rules")
    assert _git(worktree, "check-ignore", "private-home") == "private-home"
    assert _report(retained)["candidate"]["files"] == []

    _git(repo, "config", "core.excludesfile", f"{rules}/.")
    with pytest.raises(agent_worktree.WorktreeLifecycleError, match="unsupported path components"):
        _report(retained)


@pytest.mark.parametrize("case", ["untracked-policy", "nested-policy", "case-policy", "policy-symlink",
                                  "global-policy-symlink", "policy-hardlink", "oversized-root-policy",
                                  "oversized-global-policy", "missing-configured-policy", "config-include",
                                  "split-index", "alternates", "object-symlink"])
def test_recovery_refuses_unsafe_policy_and_index_inputs(retained, tmp_path, monkeypatch, case):
    repo, worktree, _registration, _head = retained
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(sys.path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    if case == "untracked-policy":
        _git(worktree, "rm", "--cached", ".gitignore")
    elif case == "nested-policy":
        (worktree / "sub").mkdir()
        (worktree / "sub/.gitignore").write_text("secret\n")
    elif case == "case-policy":
        (worktree / "sub").mkdir()
        (worktree / "sub/.GITIGNORE").write_text("secret\n")
    elif case == "policy-symlink":
        (worktree / ".gitignore").unlink()
        (worktree / ".gitignore").symlink_to(repo / "private-target")
    elif case == "global-policy-symlink":
        policy = tmp_path / "global-ignore"
        policy.symlink_to(worktree / "ignored-private")
        _git(repo, "config", "core.excludesfile", str(policy))
    elif case == "policy-hardlink":
        os.link(worktree / ".gitignore", worktree / "ignored-private")
    elif case == "oversized-root-policy":
        (worktree / ".gitignore").write_bytes(b"x" * (agent_worktree.RECOVERY_MAX_GIT_BYTES + 1))
    elif case == "oversized-global-policy":
        policy = tmp_path / "global-ignore"
        policy.write_bytes(b"x" * (agent_worktree.RECOVERY_MAX_GIT_BYTES + 1))
        _git(repo, "config", "core.excludesfile", str(policy))
    elif case == "missing-configured-policy":
        _git(repo, "config", "core.excludesfile", str(tmp_path / "uncaptured-ignore"))
    elif case == "config-include":
        os.mkfifo(worktree / "ignored-private")
        _git(repo, "config", "include.path", str(worktree / "ignored-private"))
    elif case == "split-index":
        _git(worktree, "update-index", "--split-index")
    elif case == "object-symlink":
        # Object hashes vary per run, so a fixed prefix may already be a real directory.
        objects = repo / ".git/objects"
        unused = next(f"{n:02x}" for n in range(256) if not (objects / f"{n:02x}").exists())
        (objects / unused).symlink_to(worktree)
    else:
        (repo / ".git/objects/info/alternates").write_text(str(worktree / "ignored-private") + "\n")
    result = _cli(retained)
    assert result.returncode == 1
    assert result.stdout, result.stderr
    assert json.loads(result.stdout)["ok"] is False


def test_recovery_refuses_ignore_policy_drift_before_candidate_content(retained, monkeypatch):
    _repo, worktree, _registration, _head = retained
    original = agent_worktree._recovery_control_policy
    def change_after_snapshot(*args):
        policy = original(*args)
        (worktree / ".gitignore").write_text("changed policy\n")
        return policy
    monkeypatch.setattr(agent_worktree, "_recovery_control_policy", change_after_snapshot)
    with pytest.raises(agent_worktree.WorktreeLifecycleError, match="policy changed"):
        _report(retained)


def test_recovery_refuses_new_root_policy_before_opening_selected_content(retained, monkeypatch):
    _repo, worktree, _registration, _head = retained
    (worktree / ".gitignore").unlink()
    (worktree / "local-secret").write_text("must never be opened")
    original = agent_worktree._recovery_control_policy
    def create_after_snapshot(*args):
        policy = original(*args)
        (worktree / ".gitignore").write_text("local-secret\n")
        return policy
    monkeypatch.setattr(agent_worktree, "_recovery_control_policy", create_after_snapshot)
    original_open = os.open
    def refuse_secret(path, *args, **kwargs):
        if os.fspath(path) == "local-secret":
            raise AssertionError("newly ignored content was opened")
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(agent_worktree.os, "open", refuse_secret)
    with pytest.raises(agent_worktree.WorktreeLifecycleError, match="policy changed"):
        _report(retained)


@pytest.mark.parametrize("source", ["repository", "global", "config"])
def test_recovery_refuses_repository_exclude_change_before_candidate_open(retained, tmp_path, monkeypatch, source):
    repo, worktree, _registration, _head = retained
    (worktree / "local-secret").write_text("must never be opened while ignored")
    if source == "global":
        target = tmp_path / "global-ignore"
        target.write_bytes(b"# initial\n")
        _git(repo, "config", "core.excludesfile", str(target))
        change = b"\nlocal-secret\n"
    elif source == "config":
        policy = tmp_path / "other-ignore"
        policy.write_bytes(b"local-secret\n")
        target = repo / ".git/config"
        change = f"\n[core]\n excludesfile = {policy}\n".encode()
    else:
        target = repo / ".git/info/exclude"
        change = b"\nlocal-secret\n"
    original_policy = target.read_bytes()
    original_git = agent_worktree._recovery_git
    selected = False
    def change_after_selection(path, *args, **kwargs):
        nonlocal selected
        result = original_git(path, *args, **kwargs)
        if args[:2] == ("ls-files", "--others") and not selected:
            target.write_bytes(original_policy + change)
            selected = True
        return result
    monkeypatch.setattr(agent_worktree, "_recovery_git", change_after_selection)
    original_open = os.open
    def catch_open(path, *args, **kwargs):
        if os.fspath(path) == "local-secret":
            # Re-create the ABA the reviewer described: the second observation
            # would see the old policy even though this file was opened ignored.
            target.write_bytes(original_policy)
            raise AssertionError("ignored content was opened before policy revalidation")
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(agent_worktree.os, "open", catch_open)
    with pytest.raises(agent_worktree.WorktreeLifecycleError, match="policy changed"):
        _report(retained)


def test_recovery_refuses_new_nested_policy_before_candidate_open(retained, monkeypatch):
    _repo, worktree, _registration, _head = retained
    directory = worktree / "selected-dir"
    directory.mkdir()
    (directory / "local-secret").write_text("must never be opened while ignored")
    nested_policy = directory / ".gitignore"
    original_scan = agent_worktree._recovery_scan_policy_files
    scans = 0
    def change_after_scan(*args):
        nonlocal scans
        result = original_scan(*args)
        scans += 1
        if scans == 2:
            nested_policy.write_text("local-secret\n")
        return result
    monkeypatch.setattr(agent_worktree, "_recovery_scan_policy_files", change_after_scan)
    original_open = os.open
    def catch_open(path, *args, **kwargs):
        if os.fspath(path) == "local-secret":
            nested_policy.unlink()
            raise AssertionError("content was opened after a new nested ignore policy")
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(agent_worktree.os, "open", catch_open)
    with pytest.raises(agent_worktree.WorktreeLifecycleError, match="policy changed"):
        _report(retained)


@pytest.mark.parametrize(
    ("on_disk", "indexed_name", "ignorecase"),
    [("selectedalias", "SelectedAlias", "false"), ("åliasselected", "Åliasselected", "true")],
)
def test_recovery_refuses_index_alias_of_ignored_file_before_open(
    retained, tmp_path, monkeypatch, on_disk, indexed_name, ignorecase
):
    repo, worktree, _registration, _head = retained
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    _git(repo, "config", "core.ignorecase", ignorecase)
    (worktree / ".gitignore").write_text(f"ignored-private\n{on_disk}\n")
    actual = worktree / on_disk
    actual.write_bytes(b"synthetic ignored material")
    alias = worktree / indexed_name
    if not alias.exists() or not os.path.samefile(actual, alias):
        pytest.skip("filesystem does not equate these names")
    oid = _git(worktree, "hash-object", "-w", on_disk)
    _git(worktree, "update-index", "--add", "--cacheinfo", f"100644,{oid},{indexed_name}")
    ignored = subprocess.run(["git", "check-ignore", "-q", "--", on_disk], cwd=worktree, check=False)
    assert ignored.returncode == 0
    original_open = os.open
    def refuse_alias_open(path, *args, **kwargs):
        if os.fspath(path) == indexed_name:
            raise AssertionError("ignored inode opened through an index alias")
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(agent_worktree.os, "open", refuse_alias_open)
    with pytest.raises(agent_worktree.WorktreeLifecycleError, match="candidate path spelling"):
        _report(retained)


def test_recovery_cli_refuses_unverified_snapshot_before_inventory(retained):
    repo, _worktree, _registration, _head = retained
    agent_worktree._default_registry_path(repo).unlink()
    result = _cli(retained, snapshot_root=repo, attest_fixture=False)
    assert result.returncode == 1
    assert "verified read-only APFS snapshot" in json.loads(result.stdout)["error"]


@pytest.mark.parametrize("option", ["--registry-file", "--lease-file"])
def test_recovery_cli_refuses_other_state_paths_without_live_resolution(retained, option):
    repo, _worktree, _registration, _head = retained
    result = _cli(retained, global_args=(option, str(repo / "external-state")))
    assert result.returncode == 1
    assert "uses only the existing repository registry" in json.loads(result.stdout)["error"]


@pytest.mark.parametrize("source", ["git-directory", "global-excludes"])
def test_recovery_refuses_physical_candidate_aliases_for_control_files(retained, monkeypatch, source):
    repo, worktree, _registration, _head = retained
    alias = worktree.with_name(worktree.name.upper())
    if source == "git-directory":
        (worktree / "private").mkdir()
        (worktree / "private/commondir").write_text("fixture private data")
        (worktree / ".git").write_text(f"gitdir: {alias / 'private'}\n")
        protected = "commondir"
    else:
        (worktree / "ignored-private").write_text("fixture private data")
        _git(repo, "config", "core.excludesfile", str(alias / "ignored-private"))
        protected = "ignored-private"

    original_open = os.open

    def open_case_alias(path, *args, **kwargs):
        assert os.fspath(path) != protected, "candidate content was opened as control input"
        # Exercise the actual descriptor identity check on all CI filesystems.
        return original_open(worktree.name if path == alias.name else path, *args, **kwargs)

    monkeypatch.setattr(agent_worktree.os, "open", open_case_alias)
    with pytest.raises(agent_worktree.WorktreeLifecycleError, match="outside the candidate"):
        _report(retained)


@pytest.mark.parametrize("flags, filesystem, accepted", [
    (0x00000001, b"apfs", False),
    (0x40000000, b"apfs", False),
    (0x40000001, b"other", False),
    (0x40000001, b"apfs", True),
])
def test_recovery_attests_both_snapshot_and_read_only_kernel_flags(monkeypatch, flags, filesystem, accepted):
    class Statfs:
        def __call__(self, _fd, output):
            info = output._obj
            info.flags = flags
            info.filesystem = filesystem
            info.mountpoint = b"/snapshot"
            info.source = b"fixture-source"
            return 0

    class Library:
        fstatfs = Statfs()

    monkeypatch.setattr(agent_worktree.sys, "platform", "darwin")
    monkeypatch.setattr(agent_worktree.ctypes, "CDLL", lambda *_args, **_kwargs: Library())
    if accepted:
        assert len(agent_worktree._recovery_snapshot_identity(0, Path("/snapshot"))) == 64
        with pytest.raises(agent_worktree.WorktreeLifecycleError, match="mount root"):
            agent_worktree._recovery_snapshot_identity(0, Path("/snapshot/subdirectory"))
    else:
        with pytest.raises(agent_worktree.WorktreeLifecycleError, match="mount root"):
            agent_worktree._recovery_snapshot_identity(0, Path("/snapshot"))


def test_recovery_reads_only_the_attested_snapshot_tree(retained, tmp_path, monkeypatch):
    repo, worktree, _registration, _head = retained
    (worktree / "ignored-private").write_bytes(b"fixture excluded by the snapshot")
    (worktree / "selected-file").write_bytes(b"fixture captured by the snapshot")
    snapshot = tmp_path / "captured"
    snapshot.mkdir()
    for path in (repo, worktree, Path(os.environ["HOME"])):
        destination = snapshot / path.relative_to("/")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(path, destination)
    (worktree / "selected-file").write_bytes(b"different live file")
    (repo / ".git/info/exclude").write_text("selected-file\n")
    (worktree / ".gitignore").write_text("selected-file\n")

    original_open = os.open

    def observe_open(path, *args, **kwargs):
        assert os.fspath(path) != "ignored-private"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(agent_worktree.os, "open", observe_open)
    report = _report(retained, snapshot_root=snapshot)
    candidates = {entry["path"]: entry for entry in report["candidate"]["files"]}
    assert "ignored-private" not in candidates
    assert candidates["selected-file"]["sha256"] == hashlib.sha256(
        b"fixture captured by the snapshot"
    ).hexdigest()
    assert report["snapshot_sha256"] == "fixture-snapshot"


def test_recovery_refuses_replaced_worktree_without_traversing_target(retained, tmp_path, monkeypatch):
    _repo, worktree, _registration, _head = retained
    other = tmp_path / "symlink-target"
    other.mkdir()
    (other / "private").write_text("must never be opened")
    original = agent_worktree._recovery_control_policy
    def swap_root(*args):
        policy = original(*args)
        worktree.rename(tmp_path / "moved-worker")
        worktree.symlink_to(other, target_is_directory=True)
        return policy
    monkeypatch.setattr(agent_worktree, "_recovery_control_policy", swap_root)
    original_open = os.open
    def refuse_target(path, *args, **kwargs):
        if os.fspath(path).startswith(str(other)):
            raise AssertionError("replacement target was traversed")
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(agent_worktree.os, "open", refuse_target)
    with pytest.raises(agent_worktree.WorktreeLifecycleError):
        _report(retained)


def test_recovery_cli_keeps_temporary_storage_out_of_candidate(retained, monkeypatch):
    _repo, worktree, _registration, _head = retained
    before = set(worktree.iterdir())
    monkeypatch.setenv("TMPDIR", str(worktree))
    result = _cli(retained, audit_candidate_writes=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert set(worktree.iterdir()) == before


def test_recovery_cli_never_runs_configured_clean_filter(retained):
    repo, worktree, _registration, _head = retained
    trap = repo / "filter-ran"
    helper = repo / "clean-helper"
    helper.write_text(f"#!/bin/sh\nprintf x >> '{trap}'\ncat\n")
    helper.chmod(0o700)
    (worktree / ".gitattributes").write_text("base.txt filter=fixture\n")
    _git(repo, "config", "filter.fixture.clean", str(helper))
    _git(repo, "config", "filter.fixture.required", "true")
    (worktree / "base.txt").write_text("dirty raw bytes\n")
    result = _cli(retained)
    assert result.returncode == 0, result.stdout
    assert not trap.exists()
    assert json.loads(result.stdout)["candidate"]["clean"] is False


def test_recovery_cli_does_not_emit_git_traces(retained, monkeypatch, tmp_path):
    trace = tmp_path / "git-trace"
    trace2 = tmp_path / "git-trace2"
    trap = tmp_path / "candidate-helper-ran"
    helper = tmp_path / "candidate-helper"
    helper.write_text(f"#!/bin/sh\ntouch '{trap}'\n")
    helper.chmod(0o700)
    monkeypatch.setenv("GIT_TRACE", str(trace))
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace2))
    monkeypatch.setenv("GIT_EDITOR", str(helper))
    monkeypatch.setenv("ENV", str(helper))
    monkeypatch.setenv("BASH_ENV", str(helper))
    result = _cli(retained)
    assert result.returncode == 0, result.stdout
    assert not trace.exists()
    assert not trace2.exists()
    assert not trap.exists()


def test_recovery_uses_lexical_apple_system_config_paths(tmp_path, monkeypatch):
    prefix = tmp_path / "toolchain/usr"
    monkeypatch.setattr(agent_worktree.sys, "platform", "darwin")

    def exec_path_only(_worktree, *args, **_kwargs):
        assert args == ("--exec-path",)
        return os.fsencode(prefix / "libexec/git-core") + b"\n"

    monkeypatch.setattr(agent_worktree, "_recovery_git", exec_path_only)
    assert agent_worktree._recovery_system_configs(tmp_path, tmp_path, 0) == (
        prefix / "share/git-core/gitconfig", Path("/private/etc/gitconfig"),
    )


def test_recovery_replays_snapshot_platform_configs_and_disables_live_git_system_config(
    retained, tmp_path, monkeypatch,
):
    _repo, worktree, _registration, _head = retained
    home = Path(os.environ["HOME"])
    xcode_policy = tmp_path / "xcode-rules"
    xcode_policy.write_text("xcode-hidden\n")
    (home / "xcode-gitconfig").write_text(f"[core]\nexcludesFile = {xcode_policy}\n")
    (worktree / "xcode-hidden").write_text("fixture private data")
    (worktree / "system-hidden").write_text("fixture private data")
    original_popen = subprocess.Popen

    def no_live_system_config(*args, **kwargs):
        assert kwargs["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
        return original_popen(*args, **kwargs)

    monkeypatch.setattr(agent_worktree.subprocess, "Popen", no_live_system_config)
    observed = _report(retained)["candidate"]["files"]
    assert [entry["path"] for entry in observed] == ["system-hidden"]

    system_policy = tmp_path / "system-rules"
    system_policy.write_text("system-hidden\n")
    (home / "system-gitconfig").write_text(f"[core]\nexcludesFile = {system_policy}\n")
    observed = _report(retained)["candidate"]["files"]
    assert [entry["path"] for entry in observed] == ["xcode-hidden"]


def test_recovery_never_executes_git_from_candidate_path(retained, tmp_path, monkeypatch):
    _repo, worktree, _registration, _head = retained
    trap = tmp_path / "candidate-git-ran"
    for name in ("git", "python3"):
        helper = worktree / name
        helper.write_text(f"#!/bin/sh\ntouch '{trap}'\n")
        helper.chmod(0o700)
    monkeypatch.setenv("PATH", f"{worktree}{os.pathsep}{os.defpath}")
    result = _cli(retained)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not trap.exists()


def test_recovery_worktree_identity_uses_bounded_metadata_not_git(retained, monkeypatch):
    repo, worktree, _registration, _head = retained
    def no_git(*_args, **_kwargs):
        raise AssertionError("identity must not load Git configuration")
    monkeypatch.setattr(agent_worktree, "_recovery_git", no_git)
    assert agent_worktree._recovery_worktree_identity(repo, worktree) == (worktree, BRANCH)


def test_recovery_cli_binds_bytes_hidden_by_git_normalization(retained):
    _repo, worktree, _registration, _head = retained
    initial = json.loads(_cli(retained).stdout)
    _git(worktree, "config", "core.autocrlf", "true")
    (worktree / ".gitattributes").write_text("base.txt text eol=crlf\n")
    (worktree / "base.txt").unlink()  # Force materialization, not checkout-index's unchanged-file fast path.
    _git(worktree, "checkout-index", "--force", "--index", "--", "base.txt")
    assert (worktree / "base.txt").read_bytes() == b"base\r\n", _git(
        worktree, "check-attr", "text", "eol", "--", "base.txt")
    assert _git(worktree, "status", "--porcelain", "--", "base.txt") == ""  # Actual Git-hidden bytes.
    result = _cli(retained)
    assert result.returncode == 0, result.stdout
    candidate = json.loads(result.stdout)["candidate"]
    assert candidate["clean"] is False
    base = next(entry for entry in candidate["files"] if entry["path"] == "base.txt")
    assert base["size"] == 6
    assert candidate["raw_worktree_sha256"] != initial["candidate"]["raw_worktree_sha256"]


@pytest.mark.parametrize("case", ["oversized", "hardlink"])
def test_recovery_never_asks_git_to_read_blobs_before_refusal(retained, monkeypatch, case):
    _repo, worktree, _registration, head = retained
    if case == "oversized":
        monkeypatch.setattr(agent_worktree, "RECOVERY_MAX_CONTENT_BYTES", 1)
    else:
        os.link(worktree / "base.txt", worktree / "ignored-private")
    original = agent_worktree._recovery_git

    def metadata_only(path, *args, **kwargs):
        assert args[0] in {"config", "ls-files"} or (
            args[0] == "cat-file" and args[1] in {
                "--batch-check=%(objectname) %(objecttype) %(objectsize) %(deltabase)", "--batch",
            }
        ), "Git must not compare or read candidate blob contents"
        return original(path, *args, **kwargs)

    def no_content_hash(*_args, **_kwargs):
        raise AssertionError("whole-vector input validation must precede raw content hashing")

    monkeypatch.setattr(agent_worktree, "_recovery_git", metadata_only)
    monkeypatch.setattr(agent_worktree.hashlib, "sha256", no_content_hash)
    with pytest.raises(agent_worktree.WorktreeLifecycleError):
        agent_worktree._recovery_candidate(worktree, head)
