"""Advisory per-node duration reports for the native PG and heavy acceptance runs (#6808).

Inside the candidate container a pytest plugin streams one bounded line per finished node
(setup, call and teardown seconds) to a dedicated copy of the container's stdout, plus a
start and an end sample of the CPU count and load average. Streaming instead of one final
line keeps the evidence after an attach deadline. The trusted runner assembles those lines
into one bounded JSON report and keeps it next to the operation's acceptance directory.

The report is advisory. It is not part of the receipt, the envelope or a selection hash,
it carries only node IDs, numbers and fixed codes, and writing it never changes a verdict.
"""
from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
import re
from typing import Any

SCHEMA = 'acceptance-durations.v1'
PHASES = ('setup', 'call', 'teardown')
OUTCOMES = ('passed', 'failed', 'deadline')
MAX_NODES = 5000
MAX_NODEID = 300
MAX_LINE = 4096  # One write of at most PIPE_BUF bytes keeps a streamed line whole.
MAX_PHASE_SECONDS = 86400.0
MAX_REPORT_BYTES = 4 * 1024 * 1024
_NODEID = re.compile(r'[^\x00-\x1f\x7f]{1,%d}' % MAX_NODEID)


def _cpu_count() -> int:
    affinity = getattr(os, 'sched_getaffinity', None)  # Linux; the container's usable CPUs
    try:
        return len(affinity(0)) if affinity is not None else (os.cpu_count() or 0)
    except OSError:
        return os.cpu_count() or 0


def _load() -> list[float] | None:
    try:
        return [round(value, 2) for value in os.getloadavg()]
    except OSError:
        return None


def _write(fd: int, prefix: str, payload: dict[str, Any]) -> None:
    # The leading newline starts a fresh line even if pytest left one open.
    line = ('\n' + prefix + json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n').encode()
    if len(line) > MAX_LINE:
        return
    try:
        os.write(fd, line)
    except OSError:
        pass


def emit_sample(fd: int, prefix: str, kind: str) -> None:
    """Stream the CPU count and host load average at the start or end of a run."""
    if kind in ('start', 'end'):
        _write(fd, prefix, {'kind': kind, 'cpu_count': _cpu_count(), 'load': _load()})


class DurationRecorder:
    """Pytest plugin: one streamed line per node once its teardown has finished."""

    def __init__(self, fd: int, prefix: str) -> None:
        self.fd = fd
        self.prefix = prefix
        self._phases: dict[str, dict[str, float]] = {}

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.when in PHASES:
            self._phases.setdefault(report.nodeid, {})[report.when] = float(report.duration)

    def pytest_runtest_logfinish(self, nodeid: str, location: Any) -> None:
        phases = self._phases.pop(nodeid, {})
        _write(self.fd, self.prefix, {
            'kind': 'node', 'node': nodeid,
            **{phase: (round(phases[phase], 3) if phase in phases else None) for phase in PHASES},
        })


def _seconds(value: Any) -> bool:
    return value is None or (
        type(value) in (int, float) and math.isfinite(value) and 0 <= value <= MAX_PHASE_SECONDS
    )


def _sample(row: dict[str, Any]) -> dict[str, Any] | None:
    load = row.get('load')
    if (set(row) != {'kind', 'cpu_count', 'load'} or type(row['cpu_count']) is not int
            or not 0 <= row['cpu_count'] <= 4096
            or not (load is None or (isinstance(load, list) and len(load) == 3
                                     and all(type(v) in (int, float) and math.isfinite(v) and 0 <= v < 1e6
                                             for v in load)))):
        return None
    return {'cpu_count': row['cpu_count'], 'load': load}


def assemble(output: bytes | str, prefix: str, *, identity: dict[str, str], outcome: str) -> dict[str, Any]:
    """Build one bounded report from streamed lines; anything else in the output is ignored."""
    if outcome not in OUTCOMES:
        raise ValueError('unknown duration outcome')
    text = output.decode(errors='replace') if isinstance(output, bytes) else output
    nodes: dict[str, list[float | None]] = {}
    samples: dict[str, dict[str, Any]] = {}
    rejected = 0
    for line in text.splitlines():
        if not line.startswith(prefix):
            continue
        try:
            row = json.loads(line[len(prefix):])
        except ValueError:
            rejected += 1
            continue
        kind = row.get('kind') if isinstance(row, dict) else None
        if (kind == 'node' and set(row) == {'kind', 'node', *PHASES}
                and isinstance(row['node'], str) and _NODEID.fullmatch(row['node'])
                and all(_seconds(row[phase]) for phase in PHASES)
                and (row['node'] in nodes or len(nodes) < MAX_NODES)):
            nodes[row['node']] = [row[phase] for phase in PHASES]
        elif kind in ('start', 'end') and kind not in samples and (sample := _sample(row)) is not None:
            samples[kind] = sample
        else:
            rejected += 1
    start, end = samples.get('start'), samples.get('end')
    return {
        'schema': SCHEMA,
        **{key: identity[key] for key in ('profile_version', 'source_sha', 'channel', 'operation_id')},
        'outcome': outcome,
        'complete': start is not None and end is not None,
        'cpu_count': (start or end or {}).get('cpu_count'),
        'load_start': start['load'] if start else None,
        'load_end': end['load'] if end else None,
        'node_count': len(nodes),
        'phase_totals': {phase: round(sum(times[i] or 0 for times in nodes.values()), 3)
                         for i, phase in enumerate(PHASES)},
        'nodes': [{'node': node, **dict(zip(PHASES, times))} for node, times in sorted(nodes.items())],
        'rejected_lines': rejected,
    }


def retain(path: Path, report: dict[str, Any]) -> bool:
    """Write the report atomically (mode 0600); a failure is logged and never raised."""
    temporary = path.with_name(path.name + '.tmp')
    try:
        data = json.dumps(report, sort_keys=True).encode()
        if len(data) > MAX_REPORT_BYTES:
            raise ValueError('duration report too large')
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        return True
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        logging.getLogger(__name__).warning('acceptance_duration_report_not_retained')
        return False


def assemble_and_retain(path: Path, output: bytes | str, prefix: str, *,
                        identity: dict[str, str], outcome: str) -> bool:
    """The runner's single call: never raises, so it cannot change a verdict."""
    try:
        report = assemble(output, prefix, identity=identity, outcome=outcome)
    except Exception:
        logging.getLogger(__name__).warning('acceptance_duration_report_not_retained')
        return False
    return retain(path, report)
