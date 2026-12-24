"""/readyz serves slow corpus diagnostics from a bounded cache (#6737).

The product-store verifier and index doctor take seconds on a grown vault, which
pushed /readyz past the container healthcheck budget and aborted DEV recreation
(#6170). They are cached with stale-while-revalidate; the DB ping stays live.
"""

from __future__ import annotations

import threading

import pytest

from app import health_contract
from app.health_contract import HealthContract, HealthStateMachine, _DiagnosticCache


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_diagnostic_cache_serves_fresh_value_without_recompute() -> None:
    clock = _Clock()
    cache = _DiagnosticCache(30.0, monotonic_fn=clock)
    calls: list[int] = []

    def compute() -> int:
        calls.append(1)
        return len(calls)

    assert cache.get("k", compute) == 1
    clock.now += 29.0
    assert cache.get("k", compute) == 1
    assert len(calls) == 1


def test_diagnostic_cache_serves_stale_value_while_refreshing_in_background() -> None:
    clock = _Clock()
    cache = _DiagnosticCache(30.0, monotonic_fn=clock)
    release = threading.Event()
    refreshed = threading.Event()
    values = iter(["first", "second"])

    def compute() -> str:
        value = next(values)
        if value == "second":
            # The background refresh blocks; the caller must not wait for it.
            assert release.wait(5)
            refreshed.set()
        return value

    assert cache.get("k", compute) == "first"
    clock.now += 31.0
    assert cache.get("k", compute) == "first"
    # A second stale read does not start another refresh (single flight).
    assert cache.get("k", lambda: pytest.fail("duplicate refresh")) == "first"
    release.set()
    assert refreshed.wait(5)
    for _ in range(100):
        if cache.get("k", lambda: pytest.fail("fresh entry recomputed")) == "second":
            break
        threading.Event().wait(0.01)
    assert cache.get("k", lambda: pytest.fail("fresh entry recomputed")) == "second"


def test_diagnostic_cache_recomputes_inline_beyond_max_stale() -> None:
    clock = _Clock()
    cache = _DiagnosticCache(30.0, monotonic_fn=clock)
    assert cache.get("k", lambda: "old") == "old"
    clock.now += 30.0 * 4
    assert cache.get("k", lambda: "new") == "new"


def test_diagnostic_cache_keeps_stale_value_when_background_refresh_fails() -> None:
    clock = _Clock()
    cache = _DiagnosticCache(30.0, monotonic_fn=clock)
    assert cache.get("k", lambda: "good") == "good"
    clock.now += 31.0
    failed = threading.Event()

    def boom() -> str:
        failed.set()
        raise RuntimeError("diagnostic failed")

    assert cache.get("k", boom) == "good"
    assert failed.wait(5)
    for _ in range(100):
        with cache._lock:
            if not cache._entries["k"].refreshing:
                break
        threading.Event().wait(0.01)
    assert cache.get("k", lambda: "retried") == "good"


def test_diagnostic_cache_disabled_with_zero_ttl() -> None:
    cache = _DiagnosticCache(0.0)
    calls: list[int] = []
    cache.get("k", lambda: calls.append(1))
    cache.get("k", lambda: calls.append(1))
    assert len(calls) == 2


def test_evaluate_reuses_cached_index_diagnosis_while_db_ping_stays_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STORE_BACKEND", "pg")
    index_calls: list[int] = []

    def counting_index_doctor() -> dict[str, object]:
        index_calls.append(1)
        return {"backend": "mock", "expected_identity": None, "stored_identity": None,
                "issues": [], "warnings": []}

    monkeypatch.setattr("app.health_contract.diagnose_index", counting_index_doctor)
    ping_results = [(True, "postgres reachable"), (True, "postgres reachable"),
                    (False, "postgres unreachable")]
    ping_calls: list[int] = []

    def fake_ping(*, timeout: float = 1.0, conninfo: object | None = None) -> tuple[bool, str]:
        ping_calls.append(1)
        return ping_results[len(ping_calls) - 1]

    clock = _Clock()
    contract = HealthContract(
        state_machine=HealthStateMachine(), vault_root_fn=lambda: None, db_ping_fn=fake_ping,
        diagnostic_cache_seconds=30.0, monotonic_fn=clock,
    )

    first = contract.evaluate()
    second = contract.evaluate()
    assert first["state"] != "unhealthy" and second["state"] != "unhealthy"
    assert len(index_calls) == 1
    # A DB outage is never hidden by the cache.
    third = contract.evaluate()
    assert len(ping_calls) == 3
    assert third["state"] == "unhealthy"


def test_default_contract_caches_slow_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    # Undo the suite-wide autouse override to read the production configuration.
    monkeypatch.undo()
    assert 0 < health_contract.DIAGNOSTIC_CACHE_SECONDS <= 60
    assert health_contract.DEFAULT_CONTRACT.diagnostic_cache.ttl_seconds == (
        health_contract.DIAGNOSTIC_CACHE_SECONDS
    )
    assert HealthContract().diagnostic_cache.ttl_seconds == 0.0
