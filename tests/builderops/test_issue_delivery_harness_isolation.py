"""The shared base repository must never let one test see another test's state."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.builderops.control_plane.store import PostgresBuilderOpsStore


def _git(repository: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repository), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _schema(store: PostgresBuilderOpsStore) -> str:
    with store._connect() as conn:
        return conn.execute("SELECT current_schema() AS name").fetchone()["name"]


def _has_marker(store: PostgresBuilderOpsStore) -> bool:
    with store._connect() as conn:
        return conn.execute("SELECT to_regclass('isolation_marker') IS NOT NULL AS found").fetchone()["found"]


# Filled by the first case and compared by the second: two separate tests.
_SEEN: list[dict[str, object]] = []


@pytest.fixture(scope="module", autouse=True)
def _forget_earlier_module_runs():
    _SEEN.clear()
    yield
    _SEEN.clear()


@pytest.mark.pg
@pytest.mark.parametrize("order", ["first", "second"])
def test_shared_base_gives_each_test_an_independent_checkout_and_store(
    issue_delivery_production_harness, order
):
    harness = issue_delivery_production_harness()
    checkout = harness.checkout
    base_sha = harness.approval["destination"]["base_sha"]

    # Whatever an earlier test wrote, this test starts from the clean base.
    assert _git(checkout, "rev-parse", "main") == base_sha
    assert _git(checkout, "status", "--porcelain") == ""
    assert (checkout / "tracked.txt").read_text(encoding="utf-8") == "base\n"
    assert _git(checkout, "cat-file", "-t", base_sha) == "commit"
    # No borrowed objects: the copy stays valid without the template.
    assert not (checkout / ".git/objects/info/alternates").exists()
    assert not (checkout / "leak.txt").exists()
    assert not _has_marker(harness.store)

    seen = {
        "checkout": checkout,
        "worktree": harness.worktree,
        "schema": _schema(harness.store),
        "schema_version": harness.store.readiness()["schema_version"],
        "base_sha": base_sha,
        "tree": _git(checkout, "rev-parse", f"{base_sha}^{{tree}}"),
        "tracked_inode": (checkout / "tracked.txt").stat().st_ino,
    }
    for other in _SEEN:
        assert seen["base_sha"] == other["base_sha"]
        assert seen["tree"] == other["tree"]
        assert seen["schema_version"] == other["schema_version"]
        for private in ("checkout", "worktree", "schema", "tracked_inode"):
            assert seen[private] != other[private]
    _SEEN.append(seen)

    # Dirty everything the next test would notice if it were shared.
    (checkout / "tracked.txt").write_text(f"changed by {order}\n", encoding="utf-8")
    (checkout / "leak.txt").write_text(order, encoding="utf-8")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-m", f"changed by {order}")
    with harness.store._connect() as conn:
        conn.execute("CREATE TABLE isolation_marker (id integer)")


def test_base_repository_copies_share_content_but_no_state(
    issue_delivery_base_repositories, tmp_path
):
    """The same guarantee for the Git half, provable without PostgreSQL."""

    source = {"origin": "https://github.com/example/base.git", "artifacts": frozenset()}
    first, second = tmp_path / "first", tmp_path / "second"
    base_sha = issue_delivery_base_repositories.copy_to(first, **source)
    (first / "tracked.txt").write_text("changed\n", encoding="utf-8")
    _git(first, "commit", "-am", "changed")
    _git(first, "branch", "leak")

    assert issue_delivery_base_repositories.copy_to(second, **source) == base_sha
    assert _git(first, "rev-parse", "main") != base_sha
    assert _git(second, "rev-parse", "main") == base_sha
    assert _git(second, "status", "--porcelain") == ""
    assert _git(second, "branch", "--list", "leak") == ""
    assert _git(second, "remote", "get-url", "origin") == source["origin"]

    other = issue_delivery_base_repositories.copy_to(
        tmp_path / "other", origin=source["origin"], artifacts=frozenset({"pyproject.toml"})
    )
    assert other != base_sha
    assert (tmp_path / "other/pyproject.toml").is_file()
