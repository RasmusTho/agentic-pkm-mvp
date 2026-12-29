"""GitHub pull-sync adapter for the local Agent Issue Dispatcher.

Design constraints (from #625):
- Pull-only: no write-back to GitHub in this implementation.
- Tests must be fully offline; no live GitHub API access is required.
- GitHub Projects is not used in the sync hot path.
- Sync failures are observable and must not corrupt the local queue state.
- The adapter is intentionally narrow and mockable.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import re
import uuid
from typing import Any, Protocol

from app.builderops.blocker_actions import receipt_for_context
from app.dispatcher.models import EventRecord, SyncState, TaskRecord
from app.dispatcher.store import DispatcherStore
from app.dispatcher.github_call_logger import (
    is_kill_switch_active,
    log_github_call,
    get_last_known_remaining,
)
from scripts.validate_issue_readiness import classify_issue_body

PROVIDER_IDENTITY = "github"

# GHAPI-M3 (#2746): the all-open-issues snapshot is fetched in bounded pages
# instead of one `gh issue list --limit 1000` burst. 10 pages of 100
# preserved the previous 1000-issue ceiling under GraphQL, whose `issues`
# connection only ever returns issues (no pull requests).
#
# #3313: the snapshot is fetched via bounded REST pages (`gh api
# repos/{owner}/{name}/issues`) rather than a paginated GraphQL query, the
# same transport `list_issues` (the ready-issues path) already used. This
# removes GraphQL pool consumption from this hot dispatcher path. It does not
# change `get_rate_limit`'s kill-switch signal: other dispatcher and scripts
# GraphQL callers audited in #3313 still spend GraphQL independently, so the
# shared "is GitHub API healthy enough to do expensive work" probe here
# continues to reflect the more-exhausted of REST core/GraphQL rather than
# narrowing to what this class itself now spends.
#
# The raw REST `/issues` endpoint mixes pull requests into the same
# per_page/page budget as issues (they are filtered out only after fetch),
# unlike the old GraphQL `issues` connection. A PR-heavy page still counts
# fully against OPEN_ISSUES_MAX_PAGES even though none of its items become
# open issues, so the raw-page budget must have real headroom above the
# target real-issue ceiling to avoid failing loud on PR noise alone. 30
# pages of 100 (3000 raw items) keeps at least the previous ~1000-issue
# ceiling intact even if roughly two-thirds of raw items are pull requests,
# and stays above READY_ISSUES_MAX_PAGES (the narrower, label-filtered
# query) rather than below it.
OPEN_ISSUES_PAGE_SIZE = 100
OPEN_ISSUES_MAX_PAGES = 30
READY_ISSUES_PAGE_SIZE = 100
READY_ISSUES_MAX_PAGES = 25

_GITHUB_FAILURE_NETWORK_MARKERS = (
    "connection reset",
    "connection refused",
    "dns",
    "eof",
    "internal server error",
    "gateway timeout",
    "server error",
    "service unavailable",
    "network is unreachable",
    "temporarily unavailable",
    "tls handshake timeout",
    "timed out",
    "bad gateway",
)

_GITHUB_FAILURE_PRIMARY_QUOTA_MARKERS = (
    "api rate limit exceeded",
    "primary rate limit",
    "x-ratelimit-remaining: 0",
)

_GITHUB_FAILURE_SECONDARY_QUOTA_MARKERS = (
    "secondary rate limit",
    "retry-after",
)

_GITHUB_FAILURE_RESOURCE_LIMIT_MARKERS = (
    "resource_limits_exceeded",
    "resource limits exceeded",
    "node limit",
    "node-limit",
    "query timeout",
    "graphql timeout",
    "timeout exceeded",
)

_GITHUB_FAILURE_WRITE_LIMIT_MARKERS = (
    "abuse detection",
    "content creation limit",
    "write limit",
    "mutation limit",
)


@dataclass(frozen=True)
class GitHubFailureClassification:
    """Best-effort GitHub API failure bucket."""

    kind: str
    http_status: int | None = None
    graphql_error_type: str | None = None
    retry_after_seconds: int | None = None
    reset_epoch: int | None = None
    retryable: bool = False
    reduce_page_size: bool = False

    def to_extra(self) -> dict[str, Any]:
        extra: dict[str, Any] = {"failure_class": self.kind}
        if self.http_status is not None:
            extra["failure_http_status"] = self.http_status
        if self.graphql_error_type is not None:
            extra["failure_graphql_error_type"] = self.graphql_error_type
        if self.retry_after_seconds is not None:
            extra["failure_retry_after_seconds"] = self.retry_after_seconds
        if self.reset_epoch is not None:
            extra["failure_reset_epoch"] = self.reset_epoch
        return extra


def _failure_text(error: Exception | str) -> str:
    if isinstance(error, str):
        return error
    parts = [str(error)]
    for attr in ("stderr", "stdout"):
        value = getattr(error, attr, None)
        if value:
            parts.append(str(value))
    return "\n".join(part for part in parts if part)


def _header_value(headers: Mapping[str, Any] | None, name: str) -> str | None:
    if headers is None:
        return None
    needle = name.lower()
    for key, value in headers.items():
        if str(key).lower() == needle:
            return str(value)
    return None


def _parse_retry_after(
    text: str,
    headers: Mapping[str, Any] | None,
) -> int | None:
    header_value = _header_value(headers, "retry-after")
    if header_value is not None:
        try:
            return max(0, int(float(header_value)))
        except (TypeError, ValueError):
            pass
    match = re.search(r"retry[- ]after[:\s]+(\d+)", text, re.IGNORECASE)
    if match:
        return int(match.group(1))
    return None


def _parse_reset_epoch(headers: Mapping[str, Any] | None) -> int | None:
    reset_value = _header_value(headers, "x-ratelimit-reset")
    if reset_value is None:
        return None
    try:
        return int(float(reset_value))
    except (TypeError, ValueError):
        return None


def classify_github_api_failure(
    error: Exception | str,
    *,
    http_status: int | None = None,
    graphql_error_type: str | None = None,
    headers: Mapping[str, Any] | None = None,
) -> GitHubFailureClassification:
    """Bucket GitHub API failures for retry / backoff decisions."""

    text = _failure_text(error).lower()
    normalized_error_type = (graphql_error_type or "").upper()
    retry_after_seconds = _parse_retry_after(text, headers)
    reset_epoch = _parse_reset_epoch(headers)

    if (
        normalized_error_type in {"RESOURCE_LIMITS_EXCEEDED", "NODE_LIMIT_EXCEEDED", "TIMEOUT"}
        or any(marker in text for marker in _GITHUB_FAILURE_RESOURCE_LIMIT_MARKERS)
    ):
        return GitHubFailureClassification(
            kind="resource_limit",
            http_status=http_status,
            graphql_error_type=normalized_error_type or None,
            retry_after_seconds=retry_after_seconds,
            reset_epoch=reset_epoch,
            retryable=False,
            reduce_page_size=True,
        )

    if any(marker in text for marker in _GITHUB_FAILURE_WRITE_LIMIT_MARKERS):
        return GitHubFailureClassification(
            kind="write_content_limit",
            http_status=http_status,
            graphql_error_type=normalized_error_type or None,
            retry_after_seconds=retry_after_seconds,
            reset_epoch=reset_epoch,
            retryable=False,
            reduce_page_size=False,
        )

    if any(marker in text for marker in _GITHUB_FAILURE_SECONDARY_QUOTA_MARKERS) or (
        http_status in {403, 429} and retry_after_seconds is not None
    ):
        return GitHubFailureClassification(
            kind="secondary_quota",
            http_status=http_status,
            graphql_error_type=normalized_error_type or None,
            retry_after_seconds=retry_after_seconds,
            reset_epoch=reset_epoch,
            retryable=True,
            reduce_page_size=False,
        )

    if any(marker in text for marker in _GITHUB_FAILURE_PRIMARY_QUOTA_MARKERS) or (
        http_status in {403, 429} and ("rate limit" in text or "remaining" in text)
    ):
        return GitHubFailureClassification(
            kind="primary_quota",
            http_status=http_status,
            graphql_error_type=normalized_error_type or None,
            retry_after_seconds=retry_after_seconds,
            reset_epoch=reset_epoch,
            retryable=True,
            reduce_page_size=False,
        )

    if any(marker in text for marker in _GITHUB_FAILURE_NETWORK_MARKERS) or http_status in {
        500,
        502,
        503,
        504,
    }:
        return GitHubFailureClassification(
            kind="network",
            http_status=http_status,
            graphql_error_type=normalized_error_type or None,
            retry_after_seconds=retry_after_seconds,
            reset_epoch=reset_epoch,
            retryable=True,
            reduce_page_size=False,
        )

    return GitHubFailureClassification(
        kind="unknown",
        http_status=http_status,
        graphql_error_type=normalized_error_type or None,
        retry_after_seconds=retry_after_seconds,
        reset_epoch=reset_epoch,
        retryable=False,
        reduce_page_size=False,
    )


# ---------------------------------------------------------------------------
# Label → priority mapping
# ---------------------------------------------------------------------------

_LABEL_PRIORITY: dict[str, str] = {
    "prio:high": "high",
    "prio:med": "med",
    "prio:low": "low",
    "priority:high": "high",
    "priority:medium": "med",
    "priority:low": "low",
}

_LABEL_STATUS: dict[str, str] = {
    "agent:ready": "ready",
    "agent:blocked": "blocked",
    "agent:needs-human": "blocked",
    "agent:in-progress": "in_progress",
}


def _label_names(payload: dict[str, Any]) -> list[str]:
    raw_labels = payload.get("labels", [])
    if not isinstance(raw_labels, list):
        return []
    return [
        str(lbl.get("name") or lbl) if isinstance(lbl, dict) else str(lbl)
        for lbl in raw_labels
    ]


def _ready_validation_failure(
    payload: dict[str, Any], *, repo_root: str | None = None
) -> str | None:
    number = payload.get("number")
    if (
        isinstance(number, bool)
        or not isinstance(number, int)
        or number <= 0
    ):
        return "agent:ready result has no valid exact issue number"

    raw_labels = payload.get("labels")
    if not isinstance(raw_labels, list):
        return "agent:ready result has no valid labels list"
    labels: list[str] = []
    for label in raw_labels:
        if isinstance(label, str) and label:
            labels.append(label)
        elif isinstance(label, dict):
            name = label.get("name")
            if not isinstance(name, str) or not name:
                return "agent:ready result contains an invalid label entry"
            labels.append(name)
        else:
            return "agent:ready result contains an invalid label entry"
    if "agent:ready" not in labels:
        return "agent:ready result is missing the required label"
    report = classify_issue_body(
        payload.get("body") or "",
        issue_number=number,
        labels=labels,
        repo_root=repo_root,
    )
    if report.readiness_classification == "ready_candidate":
        return None
    return (
        "agent:ready skipped by strict readiness validation: "
        f"{report.readiness_classification}"
    )


def github_issue_task_id(repo: str, issue_number: int) -> str:
    """Single source for the repo-qualified dispatcher task id.

    Every consumer that needs the ``github-<owner>--<repo>-issue-<N>`` id —
    including ``scripts/issue_pickup_claim.sh`` — must derive it through this
    function; a second spelling silently splits the dispatcher join key
    (INV-DG-2). The owner/name separator is doubled (``--``) so repo names
    that themselves contain ``-`` cannot collapse two repos onto one id.
    """
    return f"github-{repo.replace('/', '--')}-issue-{issue_number}"


def normalize_github_issue(
    payload: dict[str, Any], repo: str, now: str | None = None
) -> TaskRecord:
    """Normalize a GitHub issue API payload into a local :class:`TaskRecord`.

    The function is deterministic and requires no network access; callers pass
    raw GitHub issue dicts (real or mocked) plus the ``owner/name`` *repo* the
    issue came from.

    ``task_id`` is repo-qualified via :func:`github_issue_task_id` so that
    issue numbers colliding across repos (both repos can have an issue #21)
    map to distinct rows instead of silently clobbering each other.

    Priority defaults to ``med`` when no recognised priority label is present.
    Status defaults to ``ready`` when no recognised status label is present.
    """
    if now is None:
        now = datetime.now(timezone.utc).isoformat()

    number = payload["number"]
    task_id = github_issue_task_id(repo, number)

    labels = _label_names(payload)

    priority = "med"
    for lbl in labels:
        if lbl in _LABEL_PRIORITY:
            priority = _LABEL_PRIORITY[lbl]
            break

    status = "ready"
    for lbl in labels:
        if lbl in _LABEL_STATUS:
            status = _LABEL_STATUS[lbl]
            break

    updated_at = payload.get("updatedAt") or payload.get("updated_at") or now

    # REST payloads carry both the API ``url`` and the browser ``html_url``;
    # prefer the browser URL so Signboard cards link to the issue page.
    # GraphQL-shaped payloads carry the browser URL as ``url``.
    html_url = payload.get("html_url") or payload.get("url") or None

    comments: list[object] = []
    comments_payload = payload.get("comments")
    if isinstance(comments_payload, list):
        comments.extend(comments_payload)
    blocker_verdict, _ = receipt_for_context(
        labels, comments, open_issue=str(payload.get("state", "open")).lower() == "open"
    )
    sync_state = SyncState(
        last_pull_at=now,
        source_version=payload.get("updatedAt") or payload.get("updated_at"),
        sync_result="ok",
        sync_note=None,
        extra={
            "labels": labels,
            "state": payload.get("state", "open"),
            "url": str(html_url) if html_url is not None else None,
            # A caller that obtained the bounded REST comment projection may
            # pass it through unchanged. The normal ready-only dispatcher does
            # not fetch blocker comments and remains a strict pickup path.
            "comments": comments,
            "blocker_action_drift": list(blocker_verdict.errors),
        },
    )

    return TaskRecord(
        task_id=task_id,
        issue_number=number,
        title=payload.get("title", ""),
        status=status,
        priority=priority,
        repo=repo,
        source_anchor_refs=[f"github:issue:{number}"],
        created_at=payload.get("createdAt") or payload.get("created_at") or now,
        updated_at=updated_at,
        sync_state=sync_state.to_dict(),
    )


# ---------------------------------------------------------------------------
# Sync-state persistence helpers
# ---------------------------------------------------------------------------

def _meta_task_id(provider: str) -> str:
    return f"_sync_meta_{provider}"


def record_sync_success(
    store: DispatcherStore,
    provider: str,
    pull_at: str,
    rate_limit_remaining: int | None = None,
    rate_limit_reset: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist a successful pull-sync metadata record for *provider*."""
    merged: dict[str, Any] = dict(extra or {})
    if rate_limit_remaining is not None:
        merged["rate_limit_remaining"] = rate_limit_remaining
    if rate_limit_reset is not None:
        merged["rate_limit_reset"] = rate_limit_reset

    sync_state = SyncState(
        last_pull_at=pull_at,
        sync_result="ok",
        sync_note=None,
        extra=merged,
    )
    return _write_sync_meta(store, provider, sync_state, pull_at)


def record_sync_partial(
    store: DispatcherStore,
    provider: str,
    pull_at: str,
    note: str,
    rate_limit_remaining: int | None = None,
    rate_limit_reset: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist a degraded/partial pull-sync metadata record for *provider*.

    Used when the essential ready read succeeded but a non-essential scan was
    suppressed (e.g. the rate-limit kill switch), so the queue projection is
    honestly partial rather than falsely complete (#4606). Not a hard source
    failure: task upserts from the essential read are preserved.
    """
    merged: dict[str, Any] = dict(extra or {})
    if rate_limit_remaining is not None:
        merged["rate_limit_remaining"] = rate_limit_remaining
    if rate_limit_reset is not None:
        merged["rate_limit_reset"] = rate_limit_reset

    sync_state = SyncState(
        last_pull_at=pull_at,
        sync_result="partial",
        sync_note=note,
        extra=merged,
    )
    return _write_sync_meta(store, provider, sync_state, pull_at)


def record_sync_failure(
    store: DispatcherStore,
    provider: str,
    pull_at: str,
    error: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist a sync failure metadata record without touching task rows."""
    merged: dict[str, Any] = dict(extra or {})
    sync_state = SyncState(
        last_pull_at=pull_at,
        sync_result="error",
        sync_note=error,
        extra=merged,
    )
    return _write_sync_meta(store, provider, sync_state, pull_at)


def record_sync_batch_summary(
    store: DispatcherStore,
    provider: str,
    pull_at: str,
    *,
    sync_result: str,
    sync_note: str | None,
    extra: dict[str, Any],
) -> dict[str, Any]:
    """Persist the per-repository result of one bounded multi-repo pull."""
    sync_state = SyncState(
        last_pull_at=pull_at,
        sync_result=sync_result,
        sync_note=sync_note,
        extra=dict(extra),
    )
    return _write_sync_meta(store, provider, sync_state, pull_at)


def _write_sync_meta(
    store: DispatcherStore,
    provider: str,
    sync_state: SyncState,
    pull_at: str,
) -> dict[str, Any]:
    task_id = _meta_task_id(provider)
    existing = store.get_task(task_id)
    if existing is None:
        record = TaskRecord(
            task_id=task_id,
            issue_number=0,
            title=f"_sync_meta:{provider}",
            status="_meta",
            priority="low",
            source_anchor_refs=[],
            created_at=pull_at,
            updated_at=pull_at,
            sync_state=sync_state.to_dict(),
        )
    else:
        existing.sync_state = sync_state.to_dict()
        existing.updated_at = pull_at
        record = existing
    store.upsert_task(record)
    return record.sync_state or {}


def get_sync_meta(store: DispatcherStore, provider: str) -> dict[str, Any] | None:
    """Return the last recorded sync metadata for *provider*, or None."""
    task_id = _meta_task_id(provider)
    record = store.get_task(task_id)
    if record is None:
        return None
    return record.sync_state


def get_sync_meta_readonly(db_path: Any, provider: str) -> dict[str, Any] | None:
    """Read the last recorded sync metadata without touching the database.

    Observation commands (``dispatcher status``) must not open the store's
    normal connection path, which self-heals the schema and mutates the file.
    SQLite's ``mode=ro`` URI guarantees a pure read; any open/shape error
    yields ``None`` rather than an initialized or migrated database (#4606).
    """
    import json as _json
    import sqlite3 as _sqlite3
    from pathlib import Path as _Path

    uri = f"{_Path(db_path).resolve().as_uri()}?mode=ro"
    try:
        with _sqlite3.connect(uri, uri=True) as conn:
            conn.execute("PRAGMA query_only = ON")
            row = conn.execute(
                "SELECT sync_state FROM dispatcher_tasks WHERE task_id = ?",
                (_meta_task_id(provider),),
            ).fetchone()
    except _sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    try:
        payload = _json.loads(row[0])
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------------------
# Pull-sync adapter protocol and implementation
# ---------------------------------------------------------------------------

class GitHubIssueSource(Protocol):
    """Minimal interface for a GitHub issue data source.

    Implementations may call ``gh`` CLI, the REST API, or return mock data.
    The sync adapter never imports or calls GitHub directly; it only uses this
    protocol, keeping unit tests fully offline.
    """

    def list_issues(self, repo: str, **kwargs: Any) -> list[dict[str, Any]]: ...
    def list_open_issues(self, repo: str, **kwargs: Any) -> list[dict[str, Any]]: ...

    def get_rate_limit(self) -> dict[str, Any] | None: ...


class GhCliIssueSource:
    """GitHub issue source using the ``gh`` CLI to list open issues.

    Queries issues with ``agent:ready`` label; requires ``gh`` authentication.
    Completely offline-testable via mocking; no live API imports at module level.
    """

    def __init__(self) -> None:
        pass

    def list_issues(self, repo: str, **kwargs: Any) -> list[dict[str, Any]]:
        """List open issues with agent:ready label from the repo."""
        import json
        import subprocess

        owner, _, name = repo.partition("/")
        if not name:
            raise RuntimeError(f"repo must be 'owner/name', got: {repo!r}")

        issues: list[dict[str, Any]] = []
        for page in range(1, READY_ISSUES_MAX_PAGES + 1):
            try:
                result = subprocess.run(
                    [
                        "gh",
                        "api",
                        f"repos/{owner}/{name}/issues",
                        "--method",
                        "GET",
                        "-f",
                        "state=open",
                        "-f",
                        "labels=agent:ready",
                        "-F",
                        f"per_page={READY_ISSUES_PAGE_SIZE}",
                        "-F",
                        f"page={page}",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except FileNotFoundError:
                raise RuntimeError("gh CLI not found; ensure gh is installed and in PATH")
            if result.returncode != 0:
                raise RuntimeError(f"gh api ready issues failed: {result.stderr}")
            payload = json.loads(result.stdout)
            if not isinstance(payload, list):
                raise RuntimeError("gh api ready issues returned a non-list payload")
            for node in payload:
                if node.get("pull_request"):
                    continue
                labels = node.get("labels") or []
                issues.append(
                    {
                        "number": node.get("number"),
                        "title": node.get("title"),
                        "state": node.get("state"),
                        "labels": [{"name": label.get("name")} for label in labels],
                        "createdAt": node.get("created_at"),
                        "updatedAt": node.get("updated_at"),
                        "body": node.get("body"),
                    }
                )
            if len(payload) < READY_ISSUES_PAGE_SIZE:
                break
        else:
            raise RuntimeError(
                f"gh api ready issues exceeded {READY_ISSUES_MAX_PAGES} pages "
                "with more results remaining; refusing a truncated ready snapshot"
            )
        return issues

    def list_open_issues(self, repo: str, **kwargs: Any) -> list[dict[str, Any]]:
        """List all open issues with labels from the repo.

        #3313: fetches bounded REST pages (the same transport ``list_issues``
        already used for the ready-issues path) instead of a paginated
        GraphQL query, and filters pull requests returned by the shared
        issues endpoint. Result semantics are unchanged: the same dict shape
        (``number``/``title``/``state``/``labels``/``createdAt``/``updatedAt``)
        the previous GraphQL path produced.
        """
        owner, _, name = repo.partition("/")
        if not name:
            raise RuntimeError(f"repo must be 'owner/name', got: {repo!r}")

        issues: list[dict[str, Any]] = []
        page = 1
        while page <= OPEN_ISSUES_MAX_PAGES:
            raw_page = self._fetch_open_issues_raw_page(owner, name, page)
            for node in raw_page:
                if node.get("pull_request"):
                    continue
                issue = self._normalize_open_issue_node(node)
                issues.append(issue)
            if len(raw_page) < OPEN_ISSUES_PAGE_SIZE:
                return issues
            page += 1

        # Page cap hit with the last raw page still exactly OPEN_ISSUES_PAGE_SIZE
        # items. Unlike the old GraphQL query's `hasNextPage` cursor, a full REST
        # page alone does not prove more results remain — a repo with precisely
        # OPEN_ISSUES_PAGE_SIZE * OPEN_ISSUES_MAX_PAGES open issues would end
        # exactly on a full page with nothing left. The raw `/issues` endpoint
        # also mixes pull requests into the same per_page budget as issues (they
        # are filtered out only after fetch), so a PR-heavy page can look "full"
        # without OPEN_ISSUES_MAX_PAGES real issues actually existing. Fetch one
        # bounded confirmation page beyond the cap to disambiguate: an empty
        # confirmation page proves the previous full page was genuinely the
        # last one (not a truncation); only fail loud if it still has data,
        # which proves the snapshot really was cut short. A silently truncated
        # snapshot would let the stale reconcile treat still-open issues as
        # closed and mark their live tasks completed.
        confirmation = self._fetch_open_issues_raw_page(owner, name, OPEN_ISSUES_MAX_PAGES + 1)
        if not confirmation:
            return issues
        raise RuntimeError(
            f"gh api open issues exceeded {OPEN_ISSUES_MAX_PAGES} pages "
            "with more results remaining; refusing a truncated snapshot"
        )

    @staticmethod
    def _fetch_open_issues_raw_page(owner: str, name: str, page: int) -> list[dict[str, Any]]:
        """Fetch one raw (unfiltered, may include pull requests) REST page."""
        import json
        import subprocess

        try:
            result = subprocess.run(
                [
                    "gh",
                    "api",
                    f"repos/{owner}/{name}/issues",
                    "--method",
                    "GET",
                    "-f",
                    "state=open",
                    "-F",
                    f"per_page={OPEN_ISSUES_PAGE_SIZE}",
                    "-F",
                    f"page={page}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError:
            raise RuntimeError("gh CLI not found; ensure gh is installed and in PATH")
        if result.returncode != 0:
            raise RuntimeError(f"gh api open issues failed: {result.stderr}")
        payload = json.loads(result.stdout)
        if not isinstance(payload, list):
            raise RuntimeError("gh api open issues returned a non-list payload")
        return payload

    def fetch_blocker_comments(self, repo: str, issue_number: int) -> list[dict[str, Any]]:
        """Fetch bounded REST comments only for non-active action projection."""
        import json
        import subprocess
        owner, _, name = repo.partition("/")
        result = subprocess.run(["gh", "api", f"repos/{owner}/{name}/issues/{issue_number}/comments", "--method", "GET", "-F", "per_page=100"], capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"gh api blocker comments failed: {result.stderr}")
        comments = json.loads(result.stdout)
        if not isinstance(comments, list):
            raise RuntimeError("gh api blocker comments returned a non-list payload")
        return comments

    @staticmethod
    def _normalize_open_issue_node(node: dict[str, Any]) -> dict[str, Any]:
        labels = node.get("labels") or []
        return {
            "number": node.get("number"),
            "title": node.get("title"),
            "state": node.get("state"),
            "labels": [{"name": label.get("name")} for label in labels],
            "createdAt": node.get("created_at"),
            "updatedAt": node.get("updated_at"),
        }

    def get_rate_limit(self) -> dict[str, Any] | None:
        """Current GitHub API budget signal for the kill switch.

        Returns the more exhausted of the REST core and GraphQL pools. As of
        #3313, neither ``list_issues`` nor ``list_open_issues`` spends
        GraphQL any more — both use REST — but this probe intentionally keeps
        checking both pools rather than narrowing to REST core only: other
        dispatcher/scripts hot paths audited in #3313 still spend GraphQL
        independently (CI polling, Project-status reconciliation), and the
        audited exhaustion mode (GHAPI, 2026-06-29) is GraphQL-at-zero with
        REST core healthy — a core-only probe would never fire exactly when
        the guard matters. Shape matches the old ``.rate`` payload
        (``remaining``/``reset``).
        """
        import json
        import subprocess

        try:
            result = subprocess.run(
                ["gh", "api", "rate_limit", "--jq", ".resources"],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode == 0:
                resources = json.loads(result.stdout)
                pools = [
                    pool
                    for pool in (resources.get("core"), resources.get("graphql"))
                    if isinstance(pool, dict) and pool.get("remaining") is not None
                ]
                if pools:
                    return min(pools, key=lambda pool: pool["remaining"])
        except Exception:
            pass
        return None


class PullSyncAdapter:
    """Pull issues from *source* and upsert them as local dispatcher tasks.

    Only reads from GitHub; does not write back labels, comments, or status.
    GitHub Projects is not queried or mutated.
    Sync failures record an error state and leave existing task rows untouched.
    """

    def __init__(
        self,
        store: DispatcherStore,
        source: GitHubIssueSource,
        provider: str = PROVIDER_IDENTITY,
        readiness_repo: str | None = None,
        readiness_repo_root: str | None = None,
    ) -> None:
        self._store = store
        self._source = source
        self._provider = provider
        self._readiness_repo = readiness_repo
        self._readiness_repo_root = readiness_repo_root
        self.last_reconciled_count = 0

    def pull(self, repo: str, **kwargs: Any) -> list[TaskRecord]:
        """Pull open issues from *repo* and upsert normalised task records.

        Returns the list of upserted :class:`TaskRecord` objects.
        Raises nothing; on error, records failure metadata and returns ``[]``.

        Kill switch: when the last captured ``rate_limit_remaining`` is below
        threshold, the expensive open-issues scan and stale reconcile are
        skipped. Essential read (agent:ready list) is always attempted.
        """
        self.last_reconciled_count = 0
        # What this pull recorded. The stored row is shared with concurrent pulls.
        self.last_sync_state: dict[str, Any] = {}
        import time as _time
        pull_at = datetime.now(timezone.utc).isoformat()
        rate_limit: dict[str, Any] | None = None
        try:
            t0 = _time.monotonic()
            rate_limit = self._source.get_rate_limit()
            log_github_call(
                operation="gh api rate_limit",
                direction="read",
                latency_ms=round((_time.monotonic() - t0) * 1000, 2),
            )
        except Exception as exc:
            log_github_call(operation="gh api rate_limit", direction="read", error=str(exc))

        # Determine last known remaining from current rate_limit response or
        # previously stored sync-meta, then check kill switch.
        rl_remaining: int | None = None
        rl_reset: str | None = None
        if rate_limit:
            rl_remaining = rate_limit.get("remaining")
            rl_reset = rate_limit.get("reset")
        if rl_remaining is None:
            last_meta = get_sync_meta(self._store, self._provider)
            rl_remaining = get_last_known_remaining(last_meta)

        kill_switch = is_kill_switch_active(rl_remaining)

        try:
            t0 = _time.monotonic()
            ready_issues = self._source.list_issues(repo, **kwargs)
            log_github_call(
                operation="gh issue list --label agent:ready",
                direction="read",
                remaining=rl_remaining,
                reset=rl_reset,
                latency_ms=round((_time.monotonic() - t0) * 1000, 2),
            )
        except Exception as exc:
            log_github_call(
                operation="gh issue list --label agent:ready",
                direction="read",
                remaining=rl_remaining,
                error=str(exc),
            )
            failure = classify_github_api_failure(exc)
            self.last_sync_state = record_sync_failure(
                self._store,
                self._provider,
                pull_at,
                f"{failure.kind}: {exc}",
                extra=failure.to_extra(),
            )
            return []

        open_issues_available = True
        if kill_switch:
            # Non-essential scan disabled to protect remaining quota.
            open_issues: list[dict[str, Any]] = []
            open_issues_available = False
        else:
            try:
                t0 = _time.monotonic()
                open_issues = self._source.list_open_issues(repo, **kwargs)
                log_github_call(
                    operation="gh issue list --all-open",
                    direction="read",
                    remaining=rl_remaining,
                    reset=rl_reset,
                    latency_ms=round((_time.monotonic() - t0) * 1000, 2),
                )
            except Exception as exc:
                log_github_call(
                    operation="gh issue list --all-open",
                    direction="read",
                    remaining=rl_remaining,
                    error=str(exc),
                )
                # If open-issues lookup fails, still preserve current upsert behavior.
                open_issues = []
                open_issues_available = False

        upserted: list[TaskRecord] = []
        skipped: list[str] = []
        invalid_ready_issue_numbers: set[int] = set()
        ready_issue_numbers: set[int] = set()
        for issue in ready_issues:
            try:
                readiness_repo_root = (
                    self._readiness_repo_root
                    if repo == self._readiness_repo
                    else None
                )
                validation_failure = _ready_validation_failure(
                    issue, repo_root=readiness_repo_root
                )
                number = issue.get("number")
                if validation_failure is not None:
                    if (
                        isinstance(number, int)
                        and not isinstance(number, bool)
                        and number > 0
                    ):
                        invalid_ready_issue_numbers.add(number)
                    skipped.append(f"issue={number or '?'}: {validation_failure}")
                    continue
                task = normalize_github_issue(issue, repo, now=pull_at)
                write_result = self._store.upsert_synced_task(
                    task, ready_issue_observed=True
                )
                upserted.append(write_result.task)
                if isinstance(number, int):
                    ready_issue_numbers.add(number)
            except Exception as exc:
                skipped.append(f"issue={issue.get('number', '?')}: {exc}")

        # Non-active action records feed Cockpit and read-only maintenance
        # projection only. They never enter ready_issue_numbers or pickup.
        if open_issues_available:
            comment_reader = getattr(self._source, "fetch_blocker_comments", None)
            for issue in open_issues:
                labels = set(_label_names(issue))
                if not labels & {"agent:blocked", "agent:needs-human"}:
                    continue
                try:
                    if callable(comment_reader):
                        comments = comment_reader(repo, int(issue["number"]))
                        if isinstance(comments, list):
                            issue = {**issue, "comments": comments}
                    task = normalize_github_issue(issue, repo, now=pull_at)
                    existing = self._store.get_task(task.task_id)
                    if existing is not None and existing.status in {"claimed", "in_progress"}:
                        continue
                    self._store.upsert_synced_task(task)
                except Exception as exc:
                    skipped.append(f"blocker issue={issue.get('number', '?')}: {exc}")

        reconciled = self._reconcile_stale_ready(
            repo=repo,
            pull_at=pull_at,
            ready_issue_numbers=ready_issue_numbers,
            invalid_ready_issue_numbers=invalid_ready_issue_numbers,
            open_issues=open_issues,
            open_issues_available=open_issues_available,
        )
        self.last_reconciled_count = reconciled

        extra: dict[str, Any] = {}
        if skipped:
            extra["skipped_count"] = len(skipped)
            extra["skipped_notes"] = skipped[:10]
        extra["reconciled_count"] = reconciled
        extra["kill_switch_active"] = kill_switch

        if kill_switch:
            # The essential ready read succeeded, but the suppressed
            # open-issues scan makes the queue projection partial. Record a
            # machine-readable degraded outcome instead of a false-green ok
            # (#4606, lrn_20260730235456_f70f8ccc).
            self.last_sync_state = record_sync_partial(
                self._store,
                self._provider,
                pull_at,
                note=(
                    "kill switch active: non-essential open-issues scan "
                    "skipped; queue projection is partial"
                ),
                rate_limit_remaining=rl_remaining,
                rate_limit_reset=rl_reset,
                extra=extra,
            )
        else:
            self.last_sync_state = record_sync_success(
                self._store,
                self._provider,
                pull_at,
                rate_limit_remaining=rl_remaining,
                rate_limit_reset=rl_reset,
                extra=extra,
            )
        return upserted

    def _reconcile_stale_ready(
        self,
        repo: str,
        pull_at: str,
        ready_issue_numbers: set[int],
        invalid_ready_issue_numbers: set[int],
        open_issues: list[dict[str, Any]],
        open_issues_available: bool = True,
    ) -> int:
        open_issue_labels: dict[int, set[str]] = {}
        for issue in open_issues:
            number = issue.get("number")
            if not isinstance(number, int):
                continue
            labels = {
                str(lbl.get("name") or lbl) if isinstance(lbl, dict) else str(lbl)
                for lbl in issue.get("labels", [])
            }
            open_issue_labels[number] = labels

        reconciled = 0
        reconciled_task_ids: set[str] = set()
        for status in ("ready", "blocked"):
            for task in self._store.list_tasks(status=status, repo=repo):
                if task.task_id in reconciled_task_ids:
                    continue
                if task.issue_number in invalid_ready_issue_numbers:
                    reconciled_task_ids.add(task.task_id)
                    from_status = task.status
                    from_blocked_reason = task.blocked_reason
                    task.status = "blocked"
                    task.blocked_reason = "agent:ready strict readiness validation failed"
                    task.updated_at = pull_at
                    write_result = self._store.upsert_synced_task(
                        task,
                        expected_state=(from_status, from_blocked_reason),
                    )
                    if not write_result.state_transition_applied:
                        continue
                    self._store.append_event(
                        EventRecord(
                            event_id=str(uuid.uuid4()),
                            timestamp=pull_at,
                            task_id=task.task_id,
                            event_type="sync.reconciled",
                            actor=f"sync:{self._provider}",
                            payload={
                                "from": from_status,
                                "to": "blocked",
                                "reason": "agent-ready-readiness-invalid",
                            },
                        )
                    )
                    reconciled += 1
                    continue
                if task.issue_number in ready_issue_numbers:
                    if task.status == "blocked":
                        from_status = task.status
                        from_blocked_reason = task.blocked_reason
                        task.status = "ready"
                        task.blocked_reason = None
                        task.updated_at = pull_at
                        write_result = self._store.upsert_synced_task(
                            task,
                            expected_state=(from_status, from_blocked_reason),
                        )
                        if not write_result.state_transition_applied:
                            continue
                        self._store.append_event(
                            EventRecord(
                                event_id=str(uuid.uuid4()),
                                timestamp=pull_at,
                                task_id=task.task_id,
                                event_type="sync.reconciled",
                                actor=f"sync:{self._provider}",
                                payload={"from": "blocked", "to": "ready", "reason": "agent-ready-label-present"},
                            )
                        )
                        reconciled += 1
                    continue

                task_labels = open_issue_labels.get(task.issue_number)
                if (
                    task_labels is None
                    and task.status in ("blocked", "ready")
                    and not open_issues_available
                ):
                    # Keep blocked/ready tasks stable when the open-issue snapshot
                    # is unavailable: without it we cannot distinguish "issue
                    # closed" (completed is correct) from "issue open but
                    # agent:ready label removed" (should stay/demote, not
                    # complete). See #2760.
                    continue
                if task_labels is None:
                    next_status = "completed"
                    reason = "closed-or-missing-from-open-issues"
                elif "agent:ready" in task_labels:
                    next_status = "blocked"
                    reason = "agent-ready-readiness-unvalidated"
                else:
                    next_status = "blocked"
                    reason = "agent-ready-label-removed"

                from_status = task.status
                from_blocked_reason = task.blocked_reason
                task.status = next_status
                reconciled_task_ids.add(task.task_id)
                if reason == "agent-ready-readiness-unvalidated":
                    task.blocked_reason = (
                        "agent:ready label present but strict readiness validation was not run"
                    )
                elif next_status != "blocked":
                    task.blocked_reason = None
                task.updated_at = pull_at
                write_result = self._store.upsert_synced_task(
                    task,
                    expected_state=(from_status, from_blocked_reason),
                )
                if not write_result.state_transition_applied:
                    continue
                self._store.append_event(
                    EventRecord(
                        event_id=str(uuid.uuid4()),
                        timestamp=pull_at,
                        task_id=task.task_id,
                        event_type="sync.reconciled",
                        actor=f"sync:{self._provider}",
                        payload={"from": from_status, "to": next_status, "reason": reason},
                    )
                )
                reconciled += 1
        return reconciled
