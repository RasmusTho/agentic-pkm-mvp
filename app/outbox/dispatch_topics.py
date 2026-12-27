"""Queue topic contracts shared by outbox admission and worker execution."""

from __future__ import annotations


# These are the topics the worker recognizes. Admission is narrower than handling:
# only the store-atomic subset can run through the MVR-06D claim protocol.
HANDLED_DISPATCH_TOPICS = frozenset(
    {
        "ingest.object.created",
        "ingest.vault.changed",
        "ingest.object.deleted",
        "panel.scan.requested",
        "promote.intent.created",
        "debrief.trigger.created",
        "note.move.workbench",
        "index.embedding.requested",
        "knowledge_acquisition.stage.completed",
        "knowledge_acquisition.stage.dead_lettered",
    }
)

STORE_ATOMIC_DISPATCH_TOPICS = frozenset(
    {
        "knowledge_acquisition.stage.completed",
        "knowledge_acquisition.stage.dead_lettered",
    }
)


def unadmitted_topics() -> tuple[str, ...]:
    """Handled topics without a reconcilable MVR-06D effect contract."""

    return tuple(sorted(HANDLED_DISPATCH_TOPICS - STORE_ATOMIC_DISPATCH_TOPICS))


# These legacy singleton handlers can write outside the outbox transaction.
# The canonical writer stamps new rows and the singleton admits one attempt.
SINGLETON_EFFECT_TOPICS = frozenset({
    "panel.scan.requested", "promote.intent.created", "debrief.trigger.created",
    "index.embedding.requested",
})
SINGLETON_GUARD_META = "legacy_singleton_effect_guard"
SINGLETON_GUARD_VERSION = "attempt-v1"
INDEX_SINGLETON_EFFECT_TOPIC = "index.embedding.requested"
INDEX_PREFLIGHT_FAILED = "preflight-failed-v1"
INDEX_EFFECT_STARTED = "effect-started-v1"
