from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

from app.index.readiness_port import IndexReadinessPort
from app.retrieval.hybrid import (
    _BOUND_SOURCE_READER_MARKER,
    ScopeDenial,
    _clamp_in_context,
    _intrinsic_evidence_role,
    scoped_hybrid_search,
    scoped_artifact_lookup,
)
from app.retrieval.evidence_reader import EvidenceReader
from app.retrieval.context_cache import runtime_context_cache_identity
from app.vault.active_context_v1 import ActiveContextSetV1
from app.settings.models import RetrievalTuning

ViewFreshnessState = Literal["fresh", "stale", "partial", "unknown"]
IndexReadinessState = Literal["ready", "empty", "unavailable", "partial", "stale", "wrong_scope"]


@dataclass(frozen=True)
class RetrievalIndexReadiness:
    """Typed readiness reported by the retrieval owner.

    Counts are always binding-scoped when an active context is supplied.  A
    consumer can therefore distinguish a legitimate empty result from an
    unavailable, partial, stale, or foreign-context index without touching the
    local cache-through implementation.
    """

    state: IndexReadinessState
    indexed_documents_for_context: int = 0
    indexed_documents_total: int = 0
    reason: str | None = None
    source: str = "retrieval.durable_index"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "state": self.state,
            "indexed_documents_for_context": self.indexed_documents_for_context,
            "indexed_documents_total": self.indexed_documents_total,
            "source": self.source,
        }
        if self.reason:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True)
class RetrievalViewFreshness:
    state: ViewFreshnessState = "unknown"
    reason: str | None = None
    source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"state": self.state}
        if self.reason:
            payload["reason"] = self.reason
        if self.source:
            payload["source"] = self.source
        return payload


@dataclass(frozen=True)
class RetrievalSignalPayload:
    salience: dict[str, Any] = field(default_factory=dict)
    staleness: dict[str, Any] = field(default_factory=dict)
    source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.salience:
            payload["salience"] = dict(self.salience)
        if self.staleness:
            payload["staleness"] = dict(self.staleness)
        if self.source:
            payload["source"] = self.source
        return payload


@dataclass(frozen=True)
class RetrievalRequest:
    query: str
    k: int = 8
    language: str | None = None
    query_vector: list[float] | None = None
    scope: str | None = None
    domain: str | None = None
    trace_id: str | None = None
    relation_metadata: dict[str, Any] = field(default_factory=dict)
    provenance_metadata: dict[str, Any] = field(default_factory=dict)
    view_freshness: RetrievalViewFreshness | None = None
    include_signal_payload: bool = False
    signal_payload: RetrievalSignalPayload | None = None
    #: The immutable server-resolved context for a scoped production read.
    #: Legacy callers deliberately omit it while their compatibility route is
    #: retained; it is never reconstructed from a global vault selection.
    active_context: ActiveContextSetV1 | None = None
    #: Effective per-binding settings provenance for scoped retrieval.
    settings_bundle_digest: str | None = None
    retrieval_tuning: RetrievalTuning | None = None
    # Explicit membership retrieval: no ranking may replace a bound source.
    artifact_ids: tuple[str, ...] | None = None
    artifact_binding_ids: tuple[str, ...] | None = None
    evidence_reader: EvidenceReader | None = None


@dataclass(frozen=True)
class RetrievalHit:
    object_id: str
    doc_id: str
    text: str
    score: float
    snippet: str | None
    source_ref: str | None
    payload: dict[str, Any]
    # ERE-06 (#3181): the closure-derived decay signal for THIS hit, computed fresh at retrieve()
    # time -- never persisted, never written back into `payload` (which stays whatever the durable
    # store actually holds; see app/episodes/closure_decay.py). Empty (default) when the hit
    # carries no episode binding or an open one.
    signal_payload: "RetrievalSignalPayload" = field(default_factory=lambda: RetrievalSignalPayload())
    # #2921: the per-hit in-context evidence role computed by the prefilter. This used to be
    # dropped here, so the production ASK path handed the envelope `None` and the clamp always
    # fell back to the intrinsic default -- only DOWNGRADES were lost, so the drop failed safe,
    # but the clamp-through was inert end-to-end. Declared last so existing positional
    # construction of this frozen dataclass keeps working.
    evidence_role_in_context: str | None = None

    @classmethod
    def from_hybrid(cls, hit: dict[str, Any]) -> "RetrievalHit":
        payload = dict(hit.get("payload") or {})
        doc_id = str(hit.get("doc_id") or hit.get("id") or payload.get("uuid") or "")
        return cls(
            object_id=str(hit.get("id") or doc_id),
            doc_id=doc_id,
            text=str(hit.get("text") or ""),
            score=float(hit.get("score") or 0.0),
            snippet=hit.get("snippet"),
            source_ref=hit.get("source_ref"),
            payload=payload,
            # Re-clamp at the seam rather than trusting the incoming dict: the role may be lowered
            # for this context, never raised above the item's intrinsic role. The envelope clamps
            # again downstream; both are non-upgrading, so carrying the value can only preserve a
            # downgrade, never manufacture an upgrade.
            evidence_role_in_context=_clamp_in_context(
                _intrinsic_evidence_role(payload), hit.get("evidence_role_in_context")
            ),
        )

    def to_hybrid_dict(self) -> dict[str, Any]:
        return {
            "id": self.object_id,
            "doc_id": self.doc_id,
            "text": self.text,
            "score": self.score,
            "snippet": self.snippet,
            "source_ref": self.source_ref,
            "payload": dict(self.payload),
            "evidence_role_in_context": self.evidence_role_in_context,
        }


@dataclass(frozen=True)
class RetrievalResponse:
    query: str
    hits: list[RetrievalHit]
    trace_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    # Content-free scope denials from the prefilter (KERNEL-10): relevant-but-excluded material is
    # recorded, never silently dropped. Empty when no scope is active or nothing relevant was
    # excluded. Carried alongside hits so consumers (the ASK envelope seam) can surface them —
    # denials are scope-level, not per-hit, so downstream hit truncation must never drop them.
    denials: tuple[ScopeDenial, ...] = ()
    index_readiness: RetrievalIndexReadiness | None = None


def index_readiness(
    *,
    active_context: ActiveContextSetV1 | None = None,
    binding_ids: tuple[str, ...] | None = None,
    index_port: IndexReadinessPort | None = None,
) -> RetrievalIndexReadiness:
    """Read scoped index readiness through the durable index owner port."""

    if active_context is not None and binding_ids is not None:
        raise ValueError("readiness accepts either an active context or explicit binding ids")
    scoped_binding_ids = (
        tuple(active_context.binding_ids)
        if active_context is not None
        else tuple(binding_ids) if binding_ids is not None else None
    )
    has_binding_scope = active_context is not None or binding_ids is not None
    try:
        if index_port is not None:
            index = index_port
        else:
            # The existing indexer service already owns this durable-index
            # composition seam. It exposes the count-only readiness operation
            # directly, without adding another caller of deprecated stores.
            from app.services import indexer as indexer_service

            index = cast(IndexReadinessPort, indexer_service)
        total = index.count_vectors_for_bindings()
        scoped = (
            index.count_vectors_for_bindings(scoped_binding_ids)
            if scoped_binding_ids is not None
            else total
        )
    except Exception as exc:
        return RetrievalIndexReadiness(
            "unavailable",
            reason=f"index owner unavailable: {type(exc).__name__}",
        )

    if has_binding_scope and total > 0 and scoped == 0:
        state: IndexReadinessState = "wrong_scope"
    elif scoped == 0:
        state = "empty"
    else:
        state = "ready"
    # A bound consumer may learn only its own count. Keep the unscoped total as
    # an internal readiness signal for wrong-scope classification, never as a
    # cross-vault projection in the returned contract.
    visible_total = scoped if has_binding_scope else total
    return RetrievalIndexReadiness(
        state,
        indexed_documents_for_context=scoped,
        indexed_documents_total=visible_total,
    )


def warm_retrieval_cache() -> RetrievalIndexReadiness:
    """Warm retrieval through its owner and return the resulting readiness."""

    from app.retrieval.hybrid import rebuild_from_durable_index

    try:
        rebuild_from_durable_index()
    except Exception as exc:
        return RetrievalIndexReadiness(
            "unavailable",
            reason=f"retrieval warm-up failed: {type(exc).__name__}",
        )
    return index_readiness()


def _readiness_from_scoped(
    request: RetrievalRequest,
    scoped: Any,
    owner_readiness: RetrievalIndexReadiness | None = None,
) -> RetrievalIndexReadiness:
    freshness_state = (
        request.view_freshness.state if request.view_freshness is not None else "unknown"
    )
    total = int(getattr(scoped, "indexed_documents_total", 0) or 0)
    scoped_count = int(getattr(scoped, "indexed_documents_for_context", 0) or 0)
    has_bound_scope = (
        request.active_context is not None
        or request.artifact_binding_ids is not None
        or bool(getattr(scoped, "active_scope", None))
    )
    exact_source_admitted = (
        request.artifact_ids is not None
        and request.evidence_reader is not None
        and owner_readiness is None
        and any(
            raw.get(_BOUND_SOURCE_READER_MARKER) is True
            for raw in getattr(scoped, "results", ())
        )
    )
    if owner_readiness is not None and owner_readiness.state == "unavailable":
        return owner_readiness
    if freshness_state == "partial":
        state: IndexReadinessState = "partial"
    elif freshness_state == "stale":
        state = "stale"
    elif (
        owner_readiness is not None
        and owner_readiness.state == "wrong_scope"
        and not exact_source_admitted
    ):
        return owner_readiness
    elif total > 0 and scoped_count == 0 and (
        request.active_context is not None
        or request.artifact_binding_ids is not None
        or getattr(scoped, "active_scope", None)
    ) and not exact_source_admitted:
        state = "wrong_scope"
    elif scoped_count == 0 and total == 0 and not exact_source_admitted:
        state = "empty"
    else:
        state = "ready"
    # ``total`` is useful above to distinguish foreign-context material from a
    # genuinely empty index, but it must not cross a bound read boundary.
    visible_total = scoped_count if has_bound_scope else total
    return RetrievalIndexReadiness(
        state,
        indexed_documents_for_context=scoped_count,
        indexed_documents_total=visible_total,
    )


def _artifact_scope_of(payload: dict[str, Any]) -> str:
    """The artifact's scope from a retrieval hit payload, for the ERE-08 cross-scope decay gate.

    Mirrors the scope resolution in ``app.retrieval.envelope`` exactly: ``domain`` then ``scope_id``
    are the string-valued scope carriers on the retrieval payload. ``scope_binding`` is deliberately
    NOT consulted -- it is schema-typed as an OBJECT, never a plain scope string (Finding 4: the
    old ``scope_binding`` branch was dead under ``isinstance(value, str)``). Empty string when the
    payload carries no scope -- the decay gate then fails CLOSED for any confirmed-scope closed
    episode (:func:`app.episodes.closure_decay.admit_closed_ids_for_scope`, Finding 2)."""
    for key in ("domain", "scope_id"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _apply_closure_decay(hits: list["RetrievalHit"]) -> list["RetrievalHit"]:
    """ERE-06 (#3181): derive (never persist) the closure-based salience drop for every hit, then
    re-sort the RETURNED set by the dampened score (ranking-only, AC4 -- this never changes
    `evidence_role_in_context`, `authority_state`, or scope).

    Lazily imported (avoids a retrieval -> episodes import at module load for callers that never
    touch episode-bound content) and batched: every hit's episode ids are collected into ONE
    closed-episode-id read instead of one query per hit. A hit set with no episode bindings at all
    (the common case today) short-circuits to zero DB round-trips.
    """
    from app.episodes.closure_decay import (
        admit_closed_ids_for_scope,
        derive_closure_salience,
        is_exempt_note_class,
        read_closed_episode_ids,
        read_closed_episode_scopes,
        resolve_episode_ids,
    )

    # Precompute the ADR-0058 §2 exempt-class flag once per hit (a canonical knowledge artifact --
    # evergreen note / reviewed-or-protected decision -- never dampens, even when episode-bound).
    exempt = [is_exempt_note_class(hit.payload) for hit in hits]

    all_ids: set[str] = set()
    for hit, is_exempt in zip(hits, exempt):
        if is_exempt:
            continue  # exempt classes never dampen -> their bindings need not be queried at all
        all_ids.update(resolve_episode_ids(hit.payload.get("episode_ref")))
    if not all_ids:
        return hits

    closed_ids = read_closed_episode_ids(all_ids)
    if not closed_ids:
        return hits

    # ERE-08 (#3183) cross-scope decay gate: a closed episode in scope A must never dampen an
    # artifact in scope B without an explicit flow (deny-by-default; denial class
    # cross_scope_no_flow). Only engage when at least one hit carries a resolvable scope -- absent
    # scope falls back to the same-scope-by-construction assignment guarantee (fail-open, no extra
    # read), which also keeps this off the hot path for the common unscoped-payload case.
    hit_scopes = [_artifact_scope_of(hit.payload) for hit in hits]
    closed_scopes = read_closed_episode_scopes(closed_ids) if any(hit_scopes) else {}

    # Finding 6: memoize the admitted-closed-id set per DISTINCT artifact scope -- the gate result
    # depends only on the scope, so compute it once per unique scope instead of once per hit.
    admitted_by_scope: dict[str, set[str]] = {}

    dampened: list[RetrievalHit] = []
    for hit, is_exempt, artifact_scope in zip(hits, exempt, hit_scopes):
        admitted = admitted_by_scope.get(artifact_scope)
        if admitted is None:
            admitted = admit_closed_ids_for_scope(closed_ids, closed_scopes, artifact_scope)
            admitted_by_scope[artifact_scope] = admitted
        factor, salience = derive_closure_salience(
            hit.payload.get("episode_ref"), admitted, exempt_note_class=is_exempt
        )
        if salience:
            hit = replace(
                hit,
                score=hit.score * factor,
                signal_payload=RetrievalSignalPayload(salience=salience),
            )
        dampened.append(hit)
    # Stable, descending re-sort of the already-retrieved set only -- dampening can never pull in
    # a candidate excluded earlier by hybrid.py's own (undamped) top-k cut; it only reorders WITHIN
    # what was already returned (a documented v1 scope limit of enacting the decay at this call
    # site rather than inside hybrid.py's own fusion step).
    dampened.sort(key=lambda h: h.score, reverse=True)
    return dampened


def retrieve(
    request: RetrievalRequest,
    *,
    index_port: IndexReadinessPort | None = None,
) -> RetrievalResponse:
    if request.artifact_ids is not None:
        scoped = scoped_artifact_lookup(
            request.artifact_ids, scope=request.scope,
            allowed_binding_ids=set(request.artifact_binding_ids) if request.artifact_binding_ids is not None else None,
            evidence_reader=request.evidence_reader,
        )
    else:
        scoped = scoped_hybrid_search(
            request.query,
            k=request.k,
            language=request.language,
            query_vector=request.query_vector,
            # #2921: `request.scope` used to be diagnostic-only. It is now the load-bearing
            # per-request active-scope binding, so the prefilter partitions in production instead of
            # waiting on an ambient `ASK_DOMAIN_SCOPE` that no production code ever set.
            scope=request.scope,
            allowed_binding_ids=(
                set(request.active_context.binding_ids)
                if request.active_context is not None
                else None
            ),
            tuning=request.retrieval_tuning,
        )
    exact_source_reader = (
        request.artifact_ids is not None
        and request.evidence_reader is not None
        and bool(request.artifact_ids)
        and all(request.evidence_reader.owns(artifact_id) for artifact_id in request.artifact_ids)
    )
    owner_readiness = (
        None
        if exact_source_reader
        else index_readiness(
            active_context=request.active_context,
            binding_ids=(
                request.artifact_binding_ids
                if request.active_context is None
                else None
            ),
            index_port=index_port,
        )
    )
    readiness = _readiness_from_scoped(request, scoped, owner_readiness)
    raw_hits = scoped.results
    if owner_readiness is not None and owner_readiness.state in {"unavailable", "wrong_scope"}:
        # A cached projection cannot stand in for unavailable or out-of-scope
        # durable truth, even when it still contains a previously ranked hit.
        # Keep only records that the exact-source owner admitted itself.
        raw_hits = [
            raw for raw in raw_hits if raw.get(_BOUND_SOURCE_READER_MARKER) is True
        ]
    diagnostics: dict[str, Any] = {
        "query": request.query,
        "scope": request.scope,
        # The scope the prefilter ACTUALLY used: `request.scope` when bound, otherwise the ambient
        # process default. Recorded so a request-scope/effective-scope divergence is observable.
        "active_scope": scoped.active_scope,
        "domain": request.domain,
        "trace_id": request.trace_id,
    }
    if request.relation_metadata:
        diagnostics["relation_metadata"] = dict(request.relation_metadata)
    if request.provenance_metadata:
        diagnostics["provenance_metadata"] = dict(request.provenance_metadata)
    if request.view_freshness is not None:
        diagnostics["view_freshness"] = request.view_freshness.to_dict()
    if request.include_signal_payload and request.signal_payload is not None:
        diagnostics["signal_payload"] = request.signal_payload.to_dict()
    view_freshness_state = request.view_freshness.state if request.view_freshness is not None else "unknown"
    metadata: dict[str, Any] = {
        "provenance": {
            "capability": "retrieval",
            "adapter": "hybrid_search",
            "trace_id": request.trace_id,
            "request": {
                "scope": request.scope,
                "domain": request.domain,
            },
            "index_readiness": readiness.to_dict(),
        },
        "temporal_validity": {
            "state": view_freshness_state,
            "is_fresh": view_freshness_state == "fresh",
            "is_stale": view_freshness_state == "stale",
            "is_partial": view_freshness_state == "partial",
            "is_unknown": view_freshness_state == "unknown",
        },
    }
    if request.provenance_metadata:
        metadata["provenance"]["hints"] = dict(request.provenance_metadata)
    if request.active_context is not None:
        cache_identity = runtime_context_cache_identity(
            request.active_context,
            settings_bundle_digest=request.settings_bundle_digest,
        )
        metadata["provenance"]["active_context"] = {
            "context_id": request.active_context.context_id,
            "generation": request.active_context.generation,
            "registry_revision": request.active_context.registry_revision,
            "authorization_epoch": request.active_context.authorization_epoch,
            "binding_ids": list(request.active_context.binding_ids),
            "selection_capability_digest": request.active_context.selection_capability_digest,
            "cache_key": cache_identity.key,
            # The cache lookup is keyed by every participating binding at this
            # context generation (MVR-05B4a); each is recorded with its source vault.
            "bindings": [
                {
                    "vault_binding_id": binding.vault_binding_id,
                    "vault_id": binding.vault_id,
                    "binding_revision": binding.binding_revision,
                    "context_generation": request.active_context.generation,
                }
                for binding in request.active_context.source_bindings
            ],
        }
    if request.active_context is not None:
        allowed_bindings = set(request.active_context.binding_ids)
        source_vault_by_binding = {
            binding.vault_binding_id: binding.vault_id
            for binding in request.active_context.source_bindings
        }
        admitted: list[dict[str, Any]] = []
        # Binding eligibility runs in hybrid.py before scoring and top-k. The
        # retrieval owner carries the scoped count and rejection count forward;
        # consumers never inspect the cache-through row list.
        rejected = int(getattr(scoped, "rejected_unbound_hits", 0) or 0)
        for raw in raw_hits:
            payload = dict(raw.get("payload") or {})
            binding_id = payload.get("vault_binding_id")
            # Legacy un-namespaced index rows are not attributable to a scoped
            # request.  Excluding them is intentionally fail-closed; the
            # producer/migration must add provenance before the row can serve a
            # multi-vault session.
            if not isinstance(binding_id, str) or binding_id not in allowed_bindings:
                continue
            bound = dict(raw)
            payload["context_generation"] = request.active_context.generation
            payload["source_vault_id"] = source_vault_by_binding.get(binding_id)
            bound["payload"] = payload
            admitted.append(bound)
        raw_hits = admitted
        metadata["provenance"]["active_context"]["rejected_unbound_hits"] = rejected
    hits = _apply_closure_decay([RetrievalHit.from_hybrid(hit) for hit in raw_hits])
    return RetrievalResponse(
        query=request.query,
        hits=hits,
        trace_id=request.trace_id,
        metadata=metadata,
        diagnostics=diagnostics,
        denials=tuple(scoped.denials),
        index_readiness=readiness,
    )


__all__ = [
    "RetrievalHit",
    "RetrievalRequest",
    "RetrievalResponse",
    "RetrievalIndexReadiness",
    "IndexReadinessState",
    "RetrievalSignalPayload",
    "RetrievalViewFreshness",
    "ViewFreshnessState",
    "index_readiness",
    "retrieve",
    "warm_retrieval_cache",
]
