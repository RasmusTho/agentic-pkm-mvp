"""Executing-authority code check: one Git reader, every object authenticated."""
from __future__ import annotations

import shutil
import subprocess
import zlib
from pathlib import Path

import pytest

from app.builderops import issue_delivery_effect_executor as executor

REPO_ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = "app/builderops/cli.py"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=test@example.com", "-c", "user.name=Test", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def workflow(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    root = tmp_path / "workflow"
    for name in executor.FRESH_EXECUTION_DEPENDENCIES:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / name, target)
        target.chmod(0o644)
    _git(tmp_path, "init", "-q", str(root))
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    return root, {
        "contract_version": "fca-issue-delivery.v1",
        "source": {"revision": _git(root, "rev-parse", "HEAD")},
    }


@pytest.mark.parametrize("drift", ["trusted", "executing"])
def test_shared_verification_request_is_bound_at_both_roots(workflow, monkeypatch, tmp_path, drift):
    root, approval = workflow
    executing = tmp_path / "executing"
    for name in executor.FRESH_EXECUTION_DEPENDENCIES:
        target = executing / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, target)
    monkeypatch.setattr(executor, "__file__", str(executing / "app/builderops/issue_delivery_effect_executor.py"))
    path = (root if drift == "trusted" else executing) / "app/builderops/verification_request.py"
    assert executor._verify_executing_authority_code(approval, root)["app/builderops/verification_request.py"] == path.read_bytes()
    path.write_text("# different request contract")
    with pytest.raises(ValueError, match="differs from approved immutable source"):
        executor._verify_executing_authority_code(approval, root)


def test_authority_code_is_verified_with_one_git_process(workflow, monkeypatch):
    root, approval = workflow
    spawned = []
    real = subprocess.Popen

    def counting(*args, **kwargs):
        spawned.append(args[0])
        return real(*args, **kwargs)

    monkeypatch.setattr(executor.subprocess, "Popen", counting)
    result = executor._verify_executing_authority_code(approval, root)
    assert set(result) == executor.FRESH_EXECUTION_DEPENDENCIES
    assert result[ARTIFACT] == (REPO_ROOT / ARTIFACT).read_bytes()
    assert len(spawned) == 1


@pytest.mark.parametrize("damage", ["missing", "forged", "unreadable", "unknown-revision", "wrong-type"])
def test_authority_code_refuses_unauthenticated_object(workflow, damage):
    root, approval = workflow
    oid = _git(root, "rev-parse", f"HEAD:{ARTIFACT}")
    path = root / ".git/objects" / oid[:2] / oid[2:]
    if damage == "unknown-revision":
        approval["source"] = {"revision": "0" * 40}
    elif damage == "wrong-type":
        approval["source"] = {"revision": oid}
    else:
        path.chmod(0o644)
        if damage == "missing":
            path.unlink()
        elif damage == "forged":
            path.write_bytes(zlib.compress(b"blob 6\0forged"))
        else:
            path.write_bytes(b"not a git object")
    with pytest.raises(ValueError, match="authority code object"):
        executor._verify_executing_authority_code(approval, root)
