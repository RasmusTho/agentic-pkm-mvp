"""The native web fixture must satisfy the Product's own rules, offline."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.ops import native_web_fixture as fixture
from tests.companion_ui import live_deep_review as deep

GENERATION = '93ad3e48-b0a6-4476-8dfd-54fedb1b1fdc'


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    from app.agent_memory.review_queue import MemoryCandidateReviewQueue
    vault = tmp_path / 'vault'
    for name, value in {
        'PKM_ENVIRONMENT': 'test', 'STORE_BACKEND': 'memory', 'WATCHER_ENABLE': '0', 'HOME': str(tmp_path / 'home'),
        'VAULT_ROOT': str(vault), 'VAULT_ROOT_TEST': str(vault), 'INDEX_OUTBOX_PATH': str(tmp_path / 'events.jsonl'),
    }.items():
        monkeypatch.setenv(name, value)
    queue = MemoryCandidateReviewQueue()
    return vault, fixture.bootstrap_fixture(vault, GENERATION, review_queue=queue), queue


def test_fixture_prose_and_titles_carry_no_internal_identifier(seeded) -> None:
    vault, seed, queue = seeded
    for path in (seed['note_path'], seed['review_note_path'], seed['capture_note_path']):
        body = (vault / path).read_text().split('---\n', 2)[2]
        assert deep.FORBIDDEN_COPY.search(body) is None
    titles = [entry.candidate.title for entry in queue.pending()]
    assert len(set(titles)) == 4
    assert not any(candidate_id in title for title in titles for candidate_id in fixture.CANDIDATE_IDS)


def test_accept_candidate_meets_the_products_evidence_rule(seeded) -> None:
    from app.agent_memory.promotion import _require_asserted_promote_fields
    entry, = (entry for entry in seeded[2].pending() if entry.candidate_id == 'native-web-promote')
    _require_asserted_promote_fields(entry)


def test_registered_vault_gives_a_served_page_write_permission(seeded, tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    import app.api.app as api
    from app.ops.native_web_fixture import instance_environment
    from tests.companion_ui.native_web_instance import register_instance
    vault, seed, _ = seeded

    def inventory() -> dict[str, str]:
        return {str(p.relative_to(vault)): hashlib.sha256(p.read_bytes()).hexdigest() for p in vault.rglob('*') if p.is_file()}

    def proof() -> str | None:
        with_client = TestClient(api._create_app(), client=('127.0.0.1', 40000))
        response = with_client.get('/api/companion/workspace', params={'note_path': seed['note_path']})
        assert response.status_code == 200
        return response.headers.get('x-compatibility-write-precondition')

    before = inventory()
    assert not proof()  # An unregistered vault is exactly the fault this prevents.
    registered = register_instance(vault, tmp_path / 'instance', channel='test')
    # The worker is another process and must be able to find the same registration.
    assert registered == instance_environment(tmp_path / 'instance')
    for name, value in registered.items():
        monkeypatch.setenv(name, value)
    assert proof()
    assert inventory() == before


def test_closed_drawers_are_inert_so_the_pilot_can_tell_them_apart() -> None:
    root = Path(deep.__file__).resolve().parents[2] / 'companion-ui/companion-app/companion_ui/workspace'
    for name in ('settings_drawer.py', 'memory_review_drawer.py'):
        assert "setAttribute('inert', '')" in (root / name).read_text()

    class Page:
        def locator(self, selector: str) -> str:
            return selector

    flow = object.__new__(deep.DeepReview)
    flow.page = Page()
    assert flow._overlay_root('settings').endswith(':not([inert])')
