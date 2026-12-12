#!/usr/bin/env python3
"""Sharded Actions deploy suite for one exact main SHA (#6815).

The host heavy gate (`app.ops.heavy_acceptance`) runs `tests/deploy` except
`ACTIONS_DEPLOY_SUITE`. Those host-independent script and controller suites
run here, in fixed shards, with the same marker and the same 120 s per-test
watchdog. The postmerge controller admits a candidate to TEST only when this
workflow's verdict job passed for the candidate's exact SHA.

    plan     collected --collect-only output -> fixed shard node lists
    run      one shard's node list -> exact per-node result JSON
    verdict  every shard result -> pass only with exact, complete, green coverage
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Sequence

if __package__ in {None, ''}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ops.heavy_acceptance import (  # noqa: E402
    ACTIONS_DEPLOY_SUITE, MAX_FAILURES, MAX_NODEID, TEST_TIMEOUT, HeavyResults, pytest_arguments,
)

SCHEMA = 'postmerge-deploy-suite.v1'
SHARDS = 6
# Two script tests share one checkout and must run in one process.
SHARED_CHECKOUT_NODES = (
    'tests/deploy/test_deploy_channel_script.py::test_rollback_dry_run_without_sha_parses_flag_and_skips_writes',
    'tests/deploy/test_deploy_channel_script.py::test_rollback_with_explicit_sha_still_allows_flags',
)


class SuiteRefused(RuntimeError):
    pass


def parse_collected(output: str) -> tuple[str, ...]:
    nodes = tuple(line.strip() for line in output.splitlines()
                  if line.strip().startswith('tests/') and '::' in line.strip())
    if not nodes:
        raise SuiteRefused('collection is empty')
    if len(set(nodes)) != len(nodes):
        raise SuiteRefused('collection contains duplicates')
    escaped = [node for node in nodes if node.split('::', 1)[0] not in ACTIONS_DEPLOY_SUITE]
    if escaped:
        raise SuiteRefused('collection escaped the deploy suite: ' + escaped[0])
    missing = [path for path in ACTIONS_DEPLOY_SUITE if not any(n.startswith(path + '::') for n in nodes)]
    if missing:
        raise SuiteRefused('deploy suite file collected no nodes: ' + missing[0])
    return nodes


def plan_shards(nodes: Sequence[str], shards: int = SHARDS) -> tuple[tuple[str, ...], ...]:
    """Deterministic shards: the shared-checkout pair stays in one process."""
    if shards < 2 or len(set(nodes)) != len(nodes):
        raise SuiteRefused('invalid shard plan input')
    shared = tuple(node for node in nodes if node in SHARED_CHECKOUT_NODES)
    if len(shared) != len(SHARED_CHECKOUT_NODES):
        raise SuiteRefused('shared-checkout nodes are incomplete')
    rest = [node for node in nodes if node not in SHARED_CHECKOUT_NODES]
    buckets: list[list[str]] = [list(shared)] + [[] for _ in range(shards - 1)]
    # Round-robin keeps adjacent slow parametrizations apart.
    for index, node in enumerate(rest):
        buckets[(index + 1) % shards].append(node)
    plan = tuple(tuple(bucket) for bucket in buckets)
    flat = [node for bucket in plan for node in bucket]
    if sorted(flat) != sorted(nodes) or any(not bucket for bucket in plan):
        raise SuiteRefused('shard plan does not cover the collection exactly once')
    return plan


def write_plan(collected: Path, output: Path) -> None:
    nodes = parse_collected(collected.read_text(encoding='utf-8'))
    plan = plan_shards(nodes)
    output.mkdir(parents=True, exist_ok=False)
    (output / 'plan.json').write_text(json.dumps(
        {'schema': SCHEMA, 'nodes': list(nodes), 'shards': [list(bucket) for bucket in plan]},
        sort_keys=True), encoding='utf-8')
    for index, bucket in enumerate(plan):
        (output / f'shard-{index}.targets').write_text('\n'.join(bucket) + '\n', encoding='utf-8')


def run_shard(marker: str, targets: Path, result: Path) -> int:
    import pytest

    nodes = [line for line in targets.read_text(encoding='utf-8').splitlines() if line]
    plugin = HeavyResults()
    exit_status = int(pytest.main(pytest_arguments(marker, nodes, cache_dir='/tmp/deploy-suite-cache'),
                                  plugins=[plugin]))
    summary = plugin.summary(exit_status)
    result.write_text(json.dumps({
        'schema': SCHEMA,
        'summary': summary,
        'nodes': sorted(plugin.nodes),
        'passed_nodes': sorted(plugin.passed),
        'failed_nodes': list(plugin.failed),
        'skipped_nodes': sorted(plugin.skipped_nodes),
        'docker_skipped': plugin.docker_skipped,
        'terminal_results': list(plugin.terminal_results),
    }, sort_keys=True), encoding='utf-8')
    return exit_status


def verdict(plan: dict[str, Any], results: Sequence[dict[str, Any] | None]) -> dict[str, Any]:
    """Pass only when every planned node ran once, in its shard, and none failed."""
    if plan.get('schema') != SCHEMA or not isinstance(plan.get('shards'), list):
        raise SuiteRefused('plan refused')
    shards = plan['shards']
    if len(results) != len(shards):
        raise SuiteRefused('shard result count mismatch')
    failures: list[str] = []
    selected = passed = skipped = 0
    seen: list[str] = []
    for index, (planned, result) in enumerate(zip(shards, results, strict=True)):
        if not isinstance(result, dict) or result.get('schema') != SCHEMA:
            raise SuiteRefused(f'shard {index} result missing')
        nodes = result.get('nodes')
        terminal = result.get('terminal_results')
        if (not isinstance(nodes, list) or sorted(nodes) != sorted(planned)
                or not isinstance(terminal, list) or len(terminal) != len(planned)):
            raise SuiteRefused(f'shard {index} coverage mismatch')
        completed = {line.rsplit(' ', 1)[0] for line in terminal if isinstance(line, str)}
        if completed != set(planned):
            raise SuiteRefused(f'shard {index} did not complete every node')
        summary = result.get('summary') or {}
        if result.get('docker_skipped') != 0 or summary.get('docker_skipped') != 0:
            raise SuiteRefused(f'shard {index} skipped docker-gated tests')
        failed = result.get('failed_nodes')
        if not isinstance(failed, list):
            raise SuiteRefused(f'shard {index} result refused')
        failures.extend(failed)
        if summary.get('exit_status') != 0 and not failed:
            failures.append(f'shard-{index}-exit-{summary.get("exit_status")}')
        seen.extend(nodes)
        selected += len(nodes)
        passed += len(result.get('passed_nodes') or [])
        skipped += len(result.get('skipped_nodes') or [])
    if sorted(seen) != sorted(plan.get('nodes', [])) or len(set(seen)) != len(seen):
        raise SuiteRefused('suite coverage mismatch')
    ok = not failures and passed > 0
    return {'schema': SCHEMA, 'result': 'passed' if ok else 'failed', 'selected': selected,
            'passed': passed, 'failed': len(failures), 'skipped': skipped,
            'failures': [node[:MAX_NODEID] for node in failures[:MAX_FAILURES]],
            'test_timeout': TEST_TIMEOUT}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('plan')
    p.add_argument('--collected', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    r = sub.add_parser('run')
    r.add_argument('--marker', required=True)
    r.add_argument('--targets', type=Path, required=True)
    r.add_argument('--result', type=Path, required=True)
    v = sub.add_parser('verdict')
    v.add_argument('--plan', type=Path, required=True)
    v.add_argument('--results', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'plan':
            write_plan(args.collected, args.output)
            return 0
        if args.command == 'run':
            return run_shard(args.marker, args.targets, args.result)
        plan = json.loads((args.plan / 'plan.json').read_text(encoding='utf-8'))
        results: list[dict[str, Any] | None] = []
        for index in range(len(plan.get('shards', []))):
            path = args.results / f'shard-{index}' / 'result.json'
            results.append(json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None)
        outcome = verdict(plan, results)
    except (SuiteRefused, OSError, ValueError) as exc:
        print(json.dumps({'schema': SCHEMA, 'result': 'refused', 'reason': str(exc)[:300]}))
        return 1
    print(json.dumps(outcome, sort_keys=True))
    return 0 if outcome['result'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
