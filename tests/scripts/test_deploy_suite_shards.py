from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from app.ops.heavy_acceptance import ACTIONS_DEPLOY_SUITE
from scripts import postmerge_deploy_suite as suite

ROOT = Path(__file__).resolve().parents[2]
SCRIPT, CONTROLLER, *OTHERS = ACTIONS_DEPLOY_SUITE


def _nodes(count=20):
    nodes = list(suite.SHARED_CHECKOUT_NODES)
    nodes += [f"{SCRIPT}::test_case[{index}]" for index in range(count)]
    nodes += [f"{CONTROLLER}::test_controller_{index}" for index in range(count // 2)]
    nodes += [f"{path}::test_other" for path in OTHERS]
    return tuple(nodes)


def _plan(nodes):
    shards = suite.plan_shards(nodes)
    return {"schema": suite.SCHEMA, "nodes": list(nodes), "shards": [list(s) for s in shards]}


def _result(planned, *, failed=(), docker_skipped=0, exit_status=None, drop=0):
    nodes = list(planned)[: len(planned) - drop]
    status = 1 if failed else 0
    return {
        "schema": suite.SCHEMA,
        "summary": {"exit_status": status if exit_status is None else exit_status,
                    "docker_skipped": docker_skipped},
        "nodes": nodes,
        "passed_nodes": [node for node in nodes if node not in failed],
        "failed_nodes": list(failed),
        "skipped_nodes": [],
        "docker_skipped": docker_skipped,
        "terminal_results": [f"{node} {'ERROR' if node in failed else 'PASSED'}" for node in nodes],
    }


def test_plan_covers_every_node_once_and_keeps_shared_checkout_together():
    nodes = _nodes()
    shards = suite.plan_shards(nodes)
    assert len(shards) == suite.SHARDS
    flat = [node for shard in shards for node in shard]
    assert sorted(flat) == sorted(nodes) and len(set(flat)) == len(flat)
    assert all(node in shards[0] for node in suite.SHARED_CHECKOUT_NODES)
    assert suite.plan_shards(nodes) == shards


@pytest.mark.parametrize("output,reason", [
    ("", "empty"),
    (f"{SCRIPT}::a\n{SCRIPT}::a\n{CONTROLLER}::b\n", "duplicates"),
    (f"{SCRIPT}::a\ntests/deploy/test_other.py::b\n{CONTROLLER}::c\n", "escaped"),
    (f"{SCRIPT}::a\n", "collected no nodes"),
])
def test_collection_refuses_empty_duplicate_foreign_or_partial_inventory(output, reason):
    with pytest.raises(suite.SuiteRefused, match=reason):
        suite.parse_collected(output)


def test_verdict_passes_only_complete_green_coverage():
    plan = _plan(_nodes())
    outcome = suite.verdict(plan, [_result(shard) for shard in plan["shards"]])
    assert outcome["result"] == "passed" and outcome["selected"] == len(plan["nodes"])
    assert outcome["failed"] == 0 and outcome["test_timeout"] == 120


def test_verdict_refuses_incomplete_or_failed_shards():
    plan = _plan(_nodes())
    shards = plan["shards"]
    good = [_result(shard) for shard in shards]
    # A failed node fails the suite and is named.
    failed = list(good)
    failed[1] = _result(shards[1], failed=(shards[1][0],))
    outcome = suite.verdict(plan, failed)
    assert outcome["result"] == "failed" and outcome["failures"] == [shards[1][0]]
    # A nonzero exit without named failures still fails.
    crashed = list(good)
    crashed[2] = _result(shards[2], exit_status=2)
    assert suite.verdict(plan, crashed)["result"] == "failed"
    # A missing shard, a missing node, a docker skip and a foreign plan refuse.
    for broken, reason in (
        ([*good[:-1], None], "result missing"),
        ([_result(shards[0], drop=1), *good[1:]], "coverage mismatch"),
        ([_result(shards[0], docker_skipped=1), *good[1:]], "docker"),
        ([*good[:-1], _result(shards[0])], "coverage mismatch"),
    ):
        with pytest.raises(suite.SuiteRefused, match=reason):
            suite.verdict(plan, broken)
    with pytest.raises(suite.SuiteRefused, match="plan refused"):
        suite.verdict({**plan, "schema": "other"}, good)


def test_verdict_cli_fails_closed_without_results(tmp_path):
    collected = tmp_path / "collected.txt"
    collected.write_text("\n".join(_nodes()) + "\n")
    plan_dir = tmp_path / "plan"
    assert suite.main(["plan", "--collected", str(collected), "--output", str(plan_dir)]) == 0
    assert len(list(plan_dir.glob("shard-*.targets"))) == suite.SHARDS
    results = tmp_path / "results"
    results.mkdir()
    assert suite.main(["verdict", "--plan", str(plan_dir), "--results", str(results)]) == 1


def test_shard_runner_records_exact_node_results(tmp_path):
    tests = tmp_path / "tests" / "deploy"
    tests.mkdir(parents=True)
    (tmp_path / "tox.ini").write_text("[pytest]\nmarkers =\n    pg: pg\n")
    (tests / "test_sample.py").write_text("def test_ok(): pass\ndef test_bad(): assert False\n")
    targets = tmp_path / "shard.targets"
    targets.write_text("tests/deploy/test_sample.py::test_ok\ntests/deploy/test_sample.py::test_bad\n")
    result = tmp_path / "result.json"
    process = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "postmerge_deploy_suite.py"), "run", "--marker", "not pg",
         "--targets", str(targets), "--result", str(result)],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT), "HOME": str(tmp_path)},
    )
    assert process.returncode == 1, process.stdout + process.stderr
    payload = json.loads(result.read_text())
    assert payload["nodes"] == sorted(targets.read_text().split())
    assert payload["passed_nodes"] == ["tests/deploy/test_sample.py::test_ok"]
    assert payload["failed_nodes"] == ["tests/deploy/test_sample.py::test_bad"]
