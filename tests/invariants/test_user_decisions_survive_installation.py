"""An installation must not delete what the user has decided (#7210).

An installation replaces the containers. Named volumes are kept; every other file
is gone. These tests read the real ``docker-compose.yaml`` and
``config/runtime.defaults.env`` and give each new container an empty file system,
apart from the volumes it mounts there.
"""

from __future__ import annotations

import gc
import time
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

import pytest
import yaml

from app.agent_memory.candidate import MemoryCandidate, MemoryType
from app.agent_memory.materialization import (
    default_materialization_receipts_path,
    materialize_promoted_memory,
)
from app.agent_memory.provisional_memory import ProvisionalSensitivity
from app.agent_memory.provisional_recall import retrieve_relevant_provisional
from app.agent_memory.provisional_write import ProvisionalWriteRequest, write_provisional_memory
from app.agent_memory.recall_retrieval import retrieve_relevant_promoted
from app.agent_memory.review_decision_store import ReviewDecisionStore
from app.agent_memory.review_queue import MemoryCandidateReviewQueue, ReviewDecision
from app.events.panel import NoteRef, PanelInfo, PanelIntentAction, PanelIntentEvent, PanelIntentPayload
from app.panel.confirmation import (
    ConfirmIdempotencyStore,
    ConfirmResponse,
    ProposalStore,
    StagedProposal,
)
from app.proposals.declined_ledger import default_declined_ledger
from app.vault.manager import VaultContext
from app.write_guard import WriteGuard

pytestmark = pytest.mark.not_pg

REPO_ROOT = Path(__file__).resolve().parents[2]
STORES = (
    "AGENT_MEMORY_STATE_DIR",
    "PROVISIONAL_MEMORY_RECEIPTS_PATH",
    "PANEL_STAGING_DB_PATH",
    "DECLINED_LEDGER_PATH",
)
CHANNEL = "test"
SCOPE = "scope:work/project-alpha"
WRITES_ALLOWED = WriteGuard(lambda: {"state": "healthy"})


class _ComposeLoader(yaml.SafeLoader):
    pass


def _untagged(loader: yaml.SafeLoader, _suffix: str, node: yaml.Node) -> object:
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _untagged)


def _services(name: str) -> dict[str, dict]:
    document = yaml.load((REPO_ROOT / name).read_text(encoding="utf-8"), Loader=_ComposeLoader)
    return document.get("services") or {}


def _defaults() -> dict[str, str]:
    lines = (REPO_ROOT / "config" / "runtime.defaults.env").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))


def _volumes(service: dict) -> dict[str, tuple[str, bool]]:
    """Mount target -> (volume name, writable), for named volumes only."""
    mounts = {}
    for entry in service.get("volumes") or []:
        if isinstance(entry, str) and not entry.startswith((".", "/", "$")):
            source, target, *mode = entry.split(":")
            mounts[target] = (source, "ro" not in mode)
    return mounts


def _environment_names(service: dict) -> set[str]:
    environment = service.get("environment") or {}
    return {str(item).split("=", 1)[0] for item in environment}


def _volume_for(service: dict, path: str) -> tuple[str, str, bool] | None:
    for target, (name, writable) in _volumes(service).items():
        if PurePosixPath(path).is_relative_to(target):
            return name, str(PurePosixPath(path).relative_to(target)), writable
    return None


class _Channel:
    """One channel: its volumes stay, and each started container begins empty."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._root = root
        self._monkeypatch = monkeypatch
        self._services = _services("docker-compose.yaml")
        self._started = 0
        self.vault = root / "vault"
        self.vault.mkdir()

    def new_container(self, service: str) -> None:
        self._started += 1
        container = self._root / f"container-{self._started}-{service}"
        container.mkdir()
        self._monkeypatch.chdir(container)
        for name in STORES:
            self._monkeypatch.delenv(name, raising=False)
        for name, value in _defaults().items():
            if not value.startswith("/app/"):
                continue
            kept = _volume_for(self._services[service], value)
            path = (
                self._root / "volumes" / kept[0] / kept[1]
                if kept is not None
                else container / PurePosixPath(value).relative_to("/app")
            )
            self._monkeypatch.setenv(name, str(path))

    @property
    def vault_context(self) -> VaultContext:
        return VaultContext(
            status="selected",
            active_vault_id="vault-a",
            active_vault_name="Vault A",
            active_vault_path=str(self.vault),
        )


@pytest.fixture(autouse=True)
def _close_store_connections() -> Iterator[None]:
    """The stores leave closing their SQLite files to garbage collection.

    Without this, the files close during a later test that counts open files.
    """
    yield
    gc.collect()


@pytest.fixture
def channel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Channel:
    return _Channel(tmp_path, monkeypatch)


def _candidate(candidate_id: str, *, title: str, content: str) -> MemoryCandidate:
    return MemoryCandidate(
        candidate_id=candidate_id,
        title=title,
        memory_type=MemoryType.SEMANTIC_MEMORY,
        inferred=False,
        content=content,
        source_refs=[f"note:{candidate_id}.md", "session:2026-06-13T09:00:00Z"],
        derived_from=f"vault:{candidate_id}.md",
        generated_by="companion_agent",
        scope_id=SCOPE,
    )


def _decide(channel: _Channel, candidate: MemoryCandidate, decision: ReviewDecision):
    store = ReviewDecisionStore()
    queue = MemoryCandidateReviewQueue()
    queue.enqueue(candidate)
    entry = queue.decide(candidate.candidate_id, decision, decided_by="companion-ui:reviewer")
    store.record_decision(entry, vault_context=channel.vault_context, channel=CHANNEL)
    return store, entry


def _approve(channel: _Channel, candidate: MemoryCandidate) -> None:
    store, entry = _decide(channel, candidate, ReviewDecision.PROMOTE)
    result = materialize_promoted_memory(
        entry,
        vault_context=channel.vault_context,
        channel=CHANNEL,
        decision_store=store,
        write_guard=WRITES_ALLOWED,
    )
    assert result.terminal


def _recalled(channel: _Channel, query: str) -> list[str]:
    return [
        found.promoted.candidate.candidate_id
        for found in retrieve_relevant_promoted(
            query, vault_root=channel.vault, active_scope_id=SCOPE, active_vault_id="vault-a"
        )
    ]


def test_an_approved_memory_is_still_recalled(channel: _Channel) -> None:
    channel.new_container("api")
    _approve(channel, _candidate("tea", title="Tea preference", content="The user prefers oolong tea."))
    assert _recalled(channel, "oolong tea") == ["tea"]

    channel.new_container("api")
    assert _recalled(channel, "oolong tea") == ["tea"]

    # Decisions kept without their receipts would make this approval fail.
    _approve(channel, _candidate("desk", title="Desk setup", content="The user works at a standing desk."))
    assert _recalled(channel, "standing desk") == ["desk"]


def test_a_rejected_memory_is_not_offered_again(channel: _Channel) -> None:
    candidate = _candidate("rejected", title="Wrong memory", content="The user dislikes tea.")
    channel.new_container("api")
    _decide(channel, candidate, ReviewDecision.REJECT)

    channel.new_container("api")
    queue = MemoryCandidateReviewQueue(
        decision_store=ReviewDecisionStore(), vault_context=channel.vault_context, channel=CHANNEL
    )
    queue.enqueue(candidate)
    assert queue.pending() == []


def test_a_provisional_memory_is_still_recalled(channel: _Channel) -> None:
    channel.new_container("api")
    write_provisional_memory(
        ProvisionalWriteRequest(
            scope_id="scope-personal",
            principal_id="principal-a",
            memory_type=MemoryType.PREFERENCE_MEMORY,
            sensitivity=ProvisionalSensitivity.PRIVATE,
            content="The user prefers short answers.",
            provenance_event_ids=("event-a",),
        ),
        vault_root=channel.vault,
        write_guard=WRITES_ALLOWED,
    )

    channel.new_container("api")
    search = retrieve_relevant_provisional(
        "short answers", vault_root=channel.vault, active_scope_id="scope-personal"
    )
    assert [found.record.content for found in search.candidates] == ["The user prefers short answers."]


def test_a_waiting_proposal_and_an_approval_key_survive(channel: _Channel) -> None:
    channel.new_container("api")
    proposal = StagedProposal(
        artifact_id="note-a",
        intent_event=PanelIntentEvent(
            trace_id="trace-a",
            payload=PanelIntentPayload(
                note=NoteRef(uuid="note-a", path="notes/a.md"),
                panel=PanelInfo(panel_id="proposal-a", instruction="queue this for review"),
                actions=[PanelIntentAction(id="queue_review", label="queue review", checked=True)],
            ),
        ),
        proposed_at=time.time() - 60,
        trace_id="trace-a",
        proposal_origin="test",
    )
    ProposalStore.durable_default().stage("proposal-a", proposal)
    ConfirmIdempotencyStore.durable_default().set(
        "approval-a",
        ConfirmResponse(
            artifact_id="note-b",
            proposal_id="proposal-b",
            status="executed",
            outcome="executed",
            idempotency_key="approval-a",
        ),
    )

    channel.new_container("api")
    waiting = ProposalStore.durable_default().get("proposal-a")
    assert waiting is not None and waiting.artifact_id == "note-a"
    answered = ConfirmIdempotencyStore.durable_default().get("approval-a")
    assert answered is not None and answered.proposal_id == "proposal-b"


def test_a_dismissal_in_the_watcher_is_known_to_the_api(channel: _Channel) -> None:
    channel.new_container("watcher")
    default_declined_ledger().record_decline(
        "finding-a", finding_class="journal.candidate", write_guard=WRITES_ALLOWED
    )

    channel.new_container("api")
    assert default_declined_ledger().is_declined("finding-a")
    channel.new_container("watcher")
    assert default_declined_ledger().is_declined("finding-a")


def test_every_service_uses_the_same_kept_files() -> None:
    defaults = _defaults()
    services = {
        name: service
        for name, service in _services("docker-compose.yaml").items()
        if "build" in service
        and service.get("restart") != "no"
        and "./config/runtime.defaults.env" in (service.get("env_file") or [])
    }
    assert {"api", "worker", "watcher"} <= set(services)
    for name, service in services.items():
        for store in STORES:
            kept = _volume_for(service, defaults[store])
            assert kept is not None, f"{store} is not on a volume in {name}"
            # runtime-tmp is scratch space, and the TEST recovery removes it.
            assert kept[0] == "instance-state" and kept[2], f"{store} in {name}: {kept}"

    for path in REPO_ROOT.glob("docker-compose*.y*ml"):
        if path.name == "docker-compose.scalar-rollback.yml":
            continue
        for name, service in _services(path.name).items():
            assert not _environment_names(service) & set(STORES), f"{path.name}: {name}"
            volume, writable = _volumes(service).get("/app/instance-state", ("instance-state", True))
            assert volume == "instance-state" and writable, f"{path.name}: {name}"


def test_decisions_and_receipts_cannot_be_separated(channel: _Channel) -> None:
    """PROD keeps its installed settings when an older version is started again.

    An older version knows ``AGENT_MEMORY_REVIEW_DECISION_DB`` but has no setting for the
    receipts. It would keep the decisions and lose their receipts, and refuse every approval.
    """
    assert "AGENT_MEMORY_REVIEW_DECISION_DB" not in _defaults()

    channel.new_container("api")
    decisions, receipts = ReviewDecisionStore().db_path, default_materialization_receipts_path()
    assert decisions.parent == receipts.parent


def test_scalar_rollback_keeps_its_container_local_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its API mounts instance-state read-only, so the settings are emptied there."""
    api = _services("docker-compose.scalar-rollback.yml")["api"]
    assert _volumes(api)["/app/instance-state"] == ("instance-state", False)
    for store in STORES:
        assert api["environment"][store] == ""
        monkeypatch.setenv(store, api["environment"][store])

    monkeypatch.chdir(tmp_path)
    assert ReviewDecisionStore().db_path == Path("runtime/agent_memory/review_decisions.sqlite3")
    assert default_materialization_receipts_path() == Path(
        "runtime/agent_memory/materialization_receipts.jsonl"
    )
    assert ProposalStore.durable_default().db_path == Path("runtime/panel/panel_confirmation.sqlite3")
    assert default_declined_ledger().path == Path("runtime/proposals/declined.jsonl")
