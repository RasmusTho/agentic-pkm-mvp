"""Advisory report of which tests failed in the native PG acceptance (#6829).

Inside the candidate container a pytest plugin streams one line when a test starts and
finishes, and one line per failure. The start line is needed because a per-test timeout ends
the whole process at once, so pytest never reports the test that caused it. The trusted
runner turns the lines into one bounded JSON report when the run did not pass.

The report holds only repository test node IDs, fixed codes and exception type names. It is
not part of the receipt, the envelope or a selection hash, and it never changes a verdict.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import re
from typing import Any

from app.ops.acceptance_durations import PHASES, _write, retain

SCHEMA = 'acceptance-failures.v1'
MAX_FAILURES = 20
MAX_NODE = 300
REPORTED_CLASSES = frozenset({'assertion', 'error', 'skipped', 'xfail', 'collection'})
# The classes of a test that started and never finished.
ENDED_CLASSES = frozenset({'timeout', 'process_killed', 'profile_deadline', 'process_ended'})
NOT_RECORDED = 'not_recorded'
_PHASES = frozenset({*PHASES, 'collect'})
_NODE = re.compile(
    r'tests/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.py(?:::[A-Za-z0-9_]+)*(?:\[[A-Za-z0-9_.,=+-]{1,80}\])?')
_EXCEPTION = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,79}')
_TIMEOUT_BANNER = re.compile(r'^\++ Timeout \++\r?$', re.MULTILINE)  # pytest-timeout, thread method


def safe_node(nodeid: object) -> str | None:
    """Return a plain repository node ID, or None. An unusual parameter is replaced."""
    if not isinstance(nodeid, str):
        return None
    base, bracket, _parameter = nodeid.partition('[')
    for candidate in (nodeid, base + '[param]' if bracket else base):
        if len(candidate) <= MAX_NODE and _NODE.fullmatch(candidate):
            return candidate
    return None


class FailureRecorder:
    """Pytest plugin: streams the running test and every result the PG gate refuses."""

    def __init__(self, fd: int, prefix: str) -> None:
        self.fd = fd
        self.prefix = prefix

    def _emit(self, kind: str, nodeid: str, **fields: Any) -> None:
        _write(self.fd, self.prefix, {'kind': kind, 'node': safe_node(nodeid), **fields})

    def pytest_runtest_logstart(self, nodeid: str, location: Any) -> None:
        self._emit('started', nodeid)

    def pytest_runtest_logfinish(self, nodeid: str, location: Any) -> None:
        self._emit('finished', nodeid)

    def pytest_exception_interact(self, node: Any, call: Any, report: Any) -> None:
        # Called once per failed phase or collection, with the original exception.
        import pytest
        collecting = isinstance(report, pytest.CollectReport)
        assertion = isinstance(call.excinfo.value, (AssertionError, pytest.fail.Exception))
        name = type(call.excinfo.value).__name__
        self._emit('failure', report.nodeid, phase='collect' if collecting else report.when, **{
            'class': 'collection' if collecting else 'assertion' if assertion else 'error',
            'exception': name if _EXCEPTION.fullmatch(name) else None,
        })

    def pytest_runtest_logreport(self, report: Any) -> None:
        # A strict xfail that passed is a failure without an exception.
        expected = hasattr(report, 'wasxfail') or (report.failed and isinstance(report.longrepr, str))
        if report.skipped or expected:
            self._emit('failure', report.nodeid, phase=report.when,
                       **{'class': 'xfail' if expected else 'skipped', 'exception': None})


def _ended_class(text: str, outcome: str, state: dict[str, Any] | None) -> str:
    if outcome == 'deadline':
        return 'profile_deadline'
    if _TIMEOUT_BANNER.search(text):
        return 'timeout'
    if state is not None and (state.get('OOMKilled') is True or state.get('ExitCode') == 137):
        return 'process_killed'
    return 'process_ended'


def _failure(row: dict[str, Any]) -> dict[str, Any] | None:
    if (set(row) != {'kind', 'node', 'phase', 'class', 'exception'} or row['phase'] not in _PHASES
            or row['class'] not in REPORTED_CLASSES
            or not (row['exception'] is None or (isinstance(row['exception'], str)
                                                 and _EXCEPTION.fullmatch(row['exception'])))):
        return None
    return {key: row[key] for key in ('node', 'phase', 'class', 'exception')}


def assemble(output: bytes | str, prefix: str, *, identity: dict[str, str], outcome: str,
             state: dict[str, Any] | None) -> dict[str, Any]:
    """Build one bounded report. The container is not trusted, so every field is checked again."""
    text = output.decode(errors='replace') if isinstance(output, bytes) else output
    failures: list[dict[str, Any]] = []
    running: list[str] = []  # one per shard at most
    started = finished = count = rejected = 0
    for line in text.splitlines():
        if not line.startswith(prefix):
            continue
        try:
            row = json.loads(line[len(prefix):])
        except ValueError:
            row = None
        if not isinstance(row, dict) or not (
                row.get('node') is None or safe_node(row.get('node')) == row.get('node')):
            rejected += 1
        elif row.get('kind') == 'started' and set(row) == {'kind', 'node'}:
            started += 1
            running.append(row['node'] or 'unnamed')
        elif row.get('kind') == 'finished' and set(row) == {'kind', 'node'}:
            finished += 1
            if (name := row['node'] or 'unnamed') in running:
                running.remove(name)
        elif row.get('kind') == 'failure' and isinstance(row.get('phase'), str) \
                and isinstance(row.get('class'), str) and (failure := _failure(row)) is not None:
            count += 1
            if len(failures) < MAX_FAILURES:
                failures.append(failure)
        else:
            rejected += 1
    if running:
        # First, because they are what ended the run or their shard.
        count += len(running)
        ended = _ended_class(text, outcome, state)
        failures = [*({'node': None if name == 'unnamed' else name, 'phase': None,
                       'class': ended, 'exception': None} for name in running),
                    *failures][:MAX_FAILURES]
    code = (state or {}).get('ExitCode')
    return {
        'schema': SCHEMA,
        **{key: identity[key] for key in ('profile_version', 'source_sha', 'channel', 'operation_id')},
        'outcome': outcome,
        'exit_code': code if type(code) is int and 0 <= code <= 255 else None,
        'started_nodes': started,
        'finished_nodes': finished,
        'failure_count': count,
        'failures': failures,
        'rejected_lines': rejected,
    }


def assemble_and_retain(path: Path, output: bytes | str, prefix: str, *, identity: dict[str, str],
                        outcome: str, state: dict[str, Any] | None) -> dict[str, Any] | None:
    """The runner's single call: never raises, so it cannot change a verdict."""
    try:
        report = assemble(output, prefix, identity=identity, outcome=outcome, state=state)
    except Exception:
        logging.getLogger(__name__).warning('acceptance_failure_report_not_retained')
        return None
    retain(path, report)
    return report


def journal_messages(report: dict[str, Any]) -> list[str]:
    """One fixed-form line per retained failure, or one line saying that none was recorded."""
    lines = [f"native PG acceptance failure: node={row['node'] or 'unnamed'} "
             f"phase={row['phase'] or 'running'} class={row['class']} exception={row['exception'] or 'none'}"
             for row in report['failures']]
    if not lines and report['outcome'] != 'deadline':
        lines = [f'native PG acceptance failure: class={NOT_RECORDED}']
    return lines
