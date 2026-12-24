#!/usr/bin/env python3
"""
Reconcile GitHub Project v2 Status for repository issues and pull requests.

The migration mode copies repository-backed Issue and PullRequest cards from a
legacy Project into the governed Project, then derives destination Status from
live Issue/PR truth. It never removes source cards and is dry-run by default.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.dispatcher.github_call_logger import is_kill_switch_active
from app.dispatcher.sync_github import classify_github_api_failure
from scripts.validate_issue_readiness import classify_issue_body


GOVERNANCE_PATH = Path(".github/github-governance.yml")
DEFAULT_PROJECT_NAME = "Agent Delivery Control Plane"
PROJECT_STATUS_VALUES = (
    "Backlog",
    "Epic / Parent",
    "Blocked",
    "Needs Human",
    "Ready",
    "In Progress",
    "Review",
    "Done",
)
SCAN_WATERMARK_PATH = (
    REPO_ROOT / "runtime" / "dispatcher" / "project_status_reconcile_scan_watermark.json"
)
PROJECT_ITEM_LIST_INITIAL_LIMIT = 200
PROJECT_ITEM_SCAN_PAGE_SIZE = 100
GH_RETRY_ATTEMPTS = 5
GH_RETRY_BASE_DELAY_SECONDS = 0.4
_PROJECT_ITEMS_FRAGMENT = """
fragment ProjectItems on ProjectV2 {
  items(first: 100, after: $after) {
    totalCount
    pageInfo {
      hasNextPage
      endCursor
    }
    nodes {
      id
      content {
        __typename
        ... on Issue {
          number
          url
          updatedAt
        }
        ... on PullRequest {
          number
          url
          updatedAt
        }
      }
      fieldValues(first: 20) {
        nodes {
          ... on ProjectV2ItemFieldSingleSelectValue {
            name
            field {
              ... on ProjectV2SingleSelectField {
                name
              }
            }
          }
        }
      }
    }
  }
}
"""


def _project_items_query(owner_type: str) -> str:
    """Build an owner-typed query so GraphQL never resolves both owner kinds."""
    return f"""
{_PROJECT_ITEMS_FRAGMENT}
query($owner: String!, $number: Int!, $after: String) {{
  {owner_type}(login: $owner) {{
    projectV2(number: $number) {{ ...ProjectItems }}
  }}
}}
"""


PROJECT_ITEMS_WITH_UPDATED_AT_QUERY = _project_items_query("organization")
PROJECT_ITEMS_FOR_USER_WITH_UPDATED_AT_QUERY = _project_items_query("user")

ISSUE_WITH_PARENT_EVIDENCE_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      number
      state
      url
      title
      body
      labels(first: 100) {
        nodes { name }
      }
      subIssues(first: 1) {
        totalCount
      }
    }
  }
}
"""

# GitHub's shared GraphQL pool (~5000 points/hr, shared across every tool/agent
# on this identity) exhausts long before REST core. Below these remaining-budget
# floors we shed the most expensive GraphQL work instead of pushing an already
# strained pool into hard exhaustion. Env-overridable for incident tuning.
# See issues #2681 (daily, budget-gated reconcile) and #2684 (GitHub-API
# observability) for the rationale and thresholds.
GRAPHQL_SCAN_MIN_BUDGET = int(os.environ.get("RECONCILE_GRAPHQL_SCAN_MIN_BUDGET", "500"))
GRAPHQL_OPTIONAL_MIN_BUDGET = int(os.environ.get("RECONCILE_GRAPHQL_OPTIONAL_MIN_BUDGET", "250"))
# Never block a CI runner waiting on a far-off reset; above this many seconds we
# stop retrying and defer to the next (daily / event-driven) reconcile.
GH_MAX_RATE_LIMIT_WAIT_SECONDS = int(os.environ.get("RECONCILE_MAX_RATE_LIMIT_WAIT_SECONDS", "120"))


class ProjectItemListDeferred(RuntimeError):
    """Raised when the project item list cannot be safely materialized."""


def _api_class(args: tuple[str, ...]) -> str:
    """Best-effort classification of which GitHub quota pool a `gh` call spends."""
    if not args:
        return "unknown"
    head = args[0]
    if head == "project":
        return "graphql"  # every `gh project` subcommand is GraphQL-only
    if head in {"issue", "pr"}:
        return "rest"
    if head == "api" and len(args) > 1 and args[1] == "graphql":
        return "graphql"
    if head == "api":
        # `gh api rate_limit` is REST core and does not count against any quota.
        return "rest-core"
    return "unknown"


def _rw_class(args: tuple[str, ...]) -> str:
    return "write" if any(a in {"item-edit", "item-add"} for a in args) else "read"


def _log_event(event: dict[str, Any]) -> None:
    """Emit one structured JSON record to stderr (stdout stays human-readable)."""
    try:
        sys.stderr.write(json.dumps({"component": "reconcile_project_status", **event}) + "\n")
    except Exception:
        pass


def _github_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_github_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _scan_started_at() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def load_scan_watermark() -> datetime | None:
    try:
        payload = json.loads(SCAN_WATERMARK_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if isinstance(payload, str):
        return _github_timestamp(payload)
    if not isinstance(payload, dict):
        return None
    return _github_timestamp(payload.get("last_scan_started_at"))


def persist_scan_watermark(scan_started_at: datetime) -> None:
    SCAN_WATERMARK_PATH.parent.mkdir(parents=True, exist_ok=True)
    SCAN_WATERMARK_PATH.write_text(
        json.dumps(
            {"last_scan_started_at": _format_github_timestamp(scan_started_at)},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _should_retry_gh_error(exc: subprocess.CalledProcessError) -> bool:
    classification = classify_github_api_failure(exc)
    return classification.kind in {"primary_quota", "secondary_quota", "network"}


def graphql_rate_limit() -> tuple[int | None, int | None]:
    """Return ``(remaining, reset_epoch)`` for the GraphQL pool via the REST
    ``rate_limit`` endpoint, which itself does not count against any quota.

    Returns ``(None, None)`` when the budget cannot be determined (fail-open:
    an unreadable meta-probe must not permanently disable reconciliation).
    """
    try:
        out = run_gh(
            "api",
            "rate_limit",
            "--jq",
            ".resources.graphql.remaining,.resources.graphql.reset",
        )
        remaining_str, reset_str = out.split()
        remaining, reset = int(remaining_str), int(reset_str)
        _log_event(
            {
                "event": "github.budget",
                "api": "graphql",
                "remaining": remaining,
                "reset": reset,
            }
        )
        return remaining, reset
    except Exception:
        return None, None


def graphql_budget_remaining() -> int | None:
    return graphql_rate_limit()[0]


def _rate_limit_wait_seconds(exc: subprocess.CalledProcessError) -> int | None:
    """Seconds to wait before retrying a rate-limited call.

    Honors an explicit ``Retry-After`` in stderr; otherwise waits until the
    GraphQL reset (read from the REST ``rate_limit`` endpoint, since the `gh`
    subcommands do not surface response headers). Returns ``None`` when this is
    not a rate-limit error, so the caller falls back to plain jittered backoff.
    """
    classification = classify_github_api_failure(exc)
    if classification.kind not in {"primary_quota", "secondary_quota"}:
        return None
    if classification.retry_after_seconds is not None:
        return classification.retry_after_seconds
    if classification.reset_epoch is not None:
        return max(0, classification.reset_epoch - int(time.time()))
    _remaining, reset = graphql_rate_limit()
    if reset is not None:
        return max(0, reset - int(time.time()))
    return None


def run_gh(*args: str, use_repo_token: bool = False) -> str:
    op = " ".join(args[:2])
    api = _api_class(args)
    rw = _rw_class(args)
    for attempt in range(1, GH_RETRY_ATTEMPTS + 1):
        started = time.monotonic()
        try:
            env = None
            if (use_repo_token or (args and args[0] in {"issue", "pr"})) and os.environ.get(
                "REPO_GH_TOKEN"
            ):
                env = os.environ.copy()
                env["GH_TOKEN"] = os.environ["REPO_GH_TOKEN"]
            result = subprocess.run(
                ["gh", *args],
                check=True,
                capture_output=True,
                text=True,
                env=env,
            )
            _log_event(
                {
                    "event": "github.call",
                    "op": op,
                    "api": api,
                    "rw": rw,
                    "attempt": attempt,
                    "status": "ok",
                    "latency_ms": round((time.monotonic() - started) * 1000),
                }
            )
            return result.stdout.strip()
        except subprocess.CalledProcessError as exc:
            _log_event(
                {
                    "event": "github.call",
                    "op": op,
                    "api": api,
                    "rw": rw,
                    "attempt": attempt,
                    "status": "error",
                    "latency_ms": round((time.monotonic() - started) * 1000),
                    "error": (exc.stderr or exc.stdout or "")[:200].strip(),
                }
            )
            if attempt == GH_RETRY_ATTEMPTS or not _should_retry_gh_error(exc):
                raise
            wait = _rate_limit_wait_seconds(exc)
            if wait is not None:
                # Rate-limited: wait until reset / Retry-After, but never burn the
                # runner on a far-off reset, and never re-issue the same expensive
                # GraphQL query into a fully exhausted pool.
                if wait > GH_MAX_RATE_LIMIT_WAIT_SECONDS:
                    _log_event(
                        {
                            "event": "github.retry.abort",
                            "op": op,
                            "reason": "reset_beyond_cap",
                            "wait_s": wait,
                        }
                    )
                    raise
                sleep_seconds = float(wait) + 1.0
            else:
                # Transient (non-rate-limit) error: bounded jittered backoff.
                sleep_seconds = GH_RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1)) + random.uniform(
                    0.0, 0.25
                )
            time.sleep(sleep_seconds)
    raise RuntimeError("unreachable")


def run_gh_project(owner: str, *args: str) -> str:
    # gh project item-edit does not accept --owner on some gh versions.
    if args and args[0] == "item-edit":
        return run_gh("project", *args)
    return run_gh("project", *args, "--owner", owner)


def project_owner_type(owner: str) -> str:
    """Return the GitHub owner kind before selecting its GraphQL root field."""
    payload = json.loads(run_gh("api", f"users/{owner}"))
    owner_type = payload.get("type")
    if owner_type == "Organization":
        return "organization"
    if owner_type == "User":
        return "user"
    raise RuntimeError(f'Could not determine GitHub owner type for "{owner}"')


def load_governance_project_name() -> str:
    if not GOVERNANCE_PATH.exists():
        return os.environ.get("GOVERNANCE_PROJECT_NAME", DEFAULT_PROJECT_NAME)
    content = GOVERNANCE_PATH.read_text(encoding="utf-8")
    match = re.search(r"(?m)^\s*name:\s*(.+?)\s*$", content)
    if not match:
        raise RuntimeError(f"Could not find project name in {GOVERNANCE_PATH}")
    return match.group(1).strip()


def discover_project(owner: str, title: str) -> dict[str, Any]:
    payload = json.loads(run_gh_project(owner, "list", "--format", "json"))
    for project in payload.get("projects", []):
        if project.get("title") == title:
            return project
    raise RuntimeError(f'Project "{title}" not found for owner "{owner}"')


def warn_and_exit_if_project_unavailable(args: argparse.Namespace, exc: Exception) -> int:
    target = (
        f"issue #{args.issue}" if args.issue else f"pr #{args.pr}" if args.pr else "project scan"
    )
    print(
        "skip project reconciliation for"
        f" {target}: project board is unavailable to current credentials; "
        "issue/PR truth remains authoritative"
    )
    print(f"detail: {exc}")
    return 0


def get_status_field(owner: str, project_number: int) -> tuple[str, dict[str, str]]:
    payload = json.loads(
        run_gh_project(owner, "field-list", str(project_number), "--format", "json")
    )
    for field in payload.get("fields", []):
        if field.get("name") != "Status":
            continue
        options = {option["name"]: option["id"] for option in field.get("options", [])}
        return field["id"], options
    raise RuntimeError('Project is missing required "Status" field')


def list_project_items(owner: str, project_number: int) -> list[dict[str, Any]]:
    limit = PROJECT_ITEM_LIST_INITIAL_LIMIT
    try:
        payload = json.loads(
            run_gh_project(
                owner,
                "item-list",
                str(project_number),
                "--limit",
                str(limit),
                "--format",
                "json",
            )
        )
    except subprocess.CalledProcessError as exc:
        classification = classify_github_api_failure(exc)
        if classification.kind == "resource_limit":
            raise ProjectItemListDeferred(
                "project item-list deferred after resource-limit failure; cannot safely "
                "materialize the full board without pagination"
            ) from exc
        raise
    items = payload.get("items", [])
    total_count = payload.get("totalCount")
    if not isinstance(total_count, int):
        return items
    if len(items) >= total_count:
        return items
    raise ProjectItemListDeferred(
        "project item-list returned a partial board snapshot; cannot safely "
        "materialize the full board without pagination"
    )


def _status_from_field_values(item: dict[str, Any]) -> str | None:
    field_values = item.get("fieldValues") or {}
    for field_value in field_values.get("nodes", []):
        field = field_value.get("field") or {}
        if field.get("name") == "Status":
            return field_value.get("name")
    return None


def _scan_item_from_graphql_node(node: dict[str, Any]) -> dict[str, Any] | None:
    content = node.get("content") or {}
    typename = content.get("__typename")
    if typename not in {"Issue", "PullRequest"}:
        return None
    updated_at = content.get("updatedAt")
    if not updated_at:
        raise RuntimeError(
            "project scan item is missing Issue/PullRequest updatedAt; cannot "
            "safely run incremental scan"
        )
    return {
        "id": node.get("id"),
        "content": {
            "type": typename,
            "number": content.get("number"),
            "url": content.get("url"),
            "updatedAt": updated_at,
        },
        "status": _status_from_field_values(node),
    }


def list_project_items_for_scan(owner: str, project_number: int) -> list[dict[str, Any]]:
    # A single GraphQL operation that includes both `organization` and `user`
    # fields fails for either owner kind before the selected project can be
    # read. Resolve the public owner kind first, then issue exactly one typed
    # query; this keeps legacy personal-owner projects supported as well.
    owner_type = project_owner_type(owner)
    query = (
        PROJECT_ITEMS_WITH_UPDATED_AT_QUERY
        if owner_type == "organization"
        else PROJECT_ITEMS_FOR_USER_WITH_UPDATED_AT_QUERY
    )
    items: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        cmd = [
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-F",
            f"owner={owner}",
            "-F",
            f"number={project_number}",
        ]
        if after:
            cmd.extend(["-F", f"after={after}"])
        payload = json.loads(run_gh(*cmd))
        data = payload.get("data") or {}
        project = (data.get(owner_type) or {}).get("projectV2")
        if not project:
            raise RuntimeError(f'Project #{project_number} not found for owner "{owner}"')
        page = project.get("items") or {}
        for node in page.get("nodes", []):
            item = _scan_item_from_graphql_node(node)
            if item is not None:
                items.append(item)
        page_info = page.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return items
        after = page_info.get("endCursor")
        if not after:
            raise ProjectItemListDeferred("project scan pagination did not return an end cursor")


_CARD_URL_PATHS = {"Issue": "issues", "PullRequest": "pull"}


def card_belongs_to_repo(item: dict[str, Any], repo: str) -> bool:
    """True unless the card's content URL names another repository, kind or number.

    A shared Project board can hold cards from several repositories with the same kind and
    number (#6727). GitHub always returns the content URL for Issue and PR cards; a card without
    one keeps the previous number-only identity.
    """
    content = item.get("content") or {}
    url = content.get("url")
    if not url:
        return True
    path = _CARD_URL_PATHS.get(content.get("type") or "")
    if path is None:
        return False
    expected = f"https://github.com/{repo}/{path}/{content.get('number')}"
    return str(url).rstrip("/").lower() == expected.lower()


def find_item_by_number(
    items: list[dict[str, Any]], kind: str, number: int, repo: str
) -> dict[str, Any] | None:
    """The card for ``repo``'s Issue or PR ``number``; a foreign card with the same number never matches."""
    for item in items:
        content = item.get("content") or {}
        if (
            content.get("type") == kind
            and content.get("number") == number
            and card_belongs_to_repo(item, repo)
        ):
            return item
    return None


def project_item_repo_key(item: dict[str, Any], repo: str) -> str | None:
    """Return a stable repository content key, excluding drafts and other repos."""
    content = item.get("content") or {}
    kind = content.get("type")
    number = content.get("number")
    url = content.get("url")
    if kind == "Issue":
        expected = f"https://github.com/{repo}/issues/{number}"
    elif kind == "PullRequest":
        expected = f"https://github.com/{repo}/pull/{number}"
    else:
        return None
    return expected if url == expected else None


def get_issue(repo: str, number: int) -> dict[str, Any]:
    owner, name = repo.split("/", 1)
    payload = json.loads(
        run_gh(
            "api",
            "graphql",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-F",
            f"number={number}",
            "-f",
            f"query={ISSUE_WITH_PARENT_EVIDENCE_QUERY}",
            use_repo_token=True,
        )
    )
    issue = ((payload.get("data") or {}).get("repository") or {}).get("issue")
    if not issue:
        raise RuntimeError(f"issue #{number} not found in {repo}")
    issue["labels"] = (issue.get("labels") or {}).get("nodes", [])
    return issue


def get_pr(repo: str, number: int) -> dict[str, Any]:
    return json.loads(
        run_gh(
            "pr",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "number,state,isDraft,mergedAt,url,title",
        )
    )


def desired_migration_status(
    repo: str,
    source_item: dict[str, Any],
    destination_item: dict[str, Any] | None,
) -> tuple[str, str | None]:
    """Derive migration Status from live content truth.

    Review is the sole Project-only override: preserve it when already present
    on either Project so retries converge after an interrupted add. Other stale
    Project columns never override repository lifecycle state.
    """
    content = source_item["content"]
    kind = content["type"]
    number = content["number"]
    if kind == "Issue":
        issue = get_issue(repo, number)
        failure = None
        label_names = _issue_label_names(issue)
        if issue.get("state") != "CLOSED" and "agent:ready" in label_names:
            failure = issue_ready_validation_failure(issue)
        destination_status = destination_item.get("status") if destination_item else None
        preserve_review = destination_status == "Review" or source_item.get("status") == "Review"
        desired = desired_issue_status(issue, "Review" if preserve_review else None) or "Backlog"
        return desired, failure

    pr = get_pr(repo, number)
    pr_desired = desired_pr_status(pr, None)
    if pr_desired is None:
        raise RuntimeError(f"no derived status for pr #{number}")
    return pr_desired, None


def _issue_label_names(issue: dict[str, Any]) -> set[str]:
    return {
        str(label.get("name") or label) if isinstance(label, dict) else str(label)
        for label in issue.get("labels", [])
    }


def issue_ready_validation_failure(issue: dict[str, Any]) -> str | None:
    label_names = _issue_label_names(issue)
    report = classify_issue_body(
        issue.get("body") or "",
        issue_number=issue.get("number"),
        labels=sorted(label_names),
    )
    if report.readiness_classification == "ready_candidate":
        return None
    return (
        f"strict readiness validation failed with "
        f"{report.readiness_classification!r}; not setting Project Ready"
    )


def _has_epic_or_parent_evidence(issue: dict[str, Any]) -> bool:
    if {"type:epic", "type:feature"} & _issue_label_names(issue):
        return True
    return bool((issue.get("subIssues") or {}).get("totalCount"))


def desired_issue_status(issue: dict[str, Any], current_status: str | None = None) -> str | None:
    if issue.get("state") == "CLOSED":
        return "Done"
    if current_status == "Review":
        # Existing Issue Review cards are explicit operator projections, not
        # inferred PR links that reconciliation may overwrite.
        return "Review"
    label_names = _issue_label_names(issue)
    if "state:known-defect" in label_names:
        return "Backlog"
    if _has_epic_or_parent_evidence(issue):
        return "Epic / Parent"
    if "agent:needs-human" in label_names:
        return "Needs Human"
    if "agent:blocked" in label_names:
        return "Blocked"
    if "agent:ready" in label_names:
        if issue_ready_validation_failure(issue) is not None:
            return "Backlog"
        return "Ready"
    if "agent:in-progress" in label_names:
        return "In Progress"
    return None


def desired_pr_status(pr: dict[str, Any], explicit_status: str | None) -> str | None:
    if pr.get("mergedAt"):
        return "Done"
    if pr.get("state") == "CLOSED":
        # Terminal PR truth outranks a caller's stale targeted-status request.
        return "Done"
    if explicit_status:
        return explicit_status
    if pr.get("state") == "OPEN":
        return "In Progress" if pr.get("isDraft") else "Review"
    return None


def add_item_to_project(owner: str, project_number: int, url: str) -> None:
    run_gh_project(owner, "item-add", str(project_number), "--url", url)


def soft_fail_project_add(
    kind: str,
    number: int,
    project_title: str,
    exc: Exception | None = None,
) -> int:
    print(
        f"soft-fail {kind} #{number}: failed to add to project "
        f'"{project_title}" after bounded retry; content truth remains authoritative'
    )
    if exc is not None:
        print(f"detail: {exc}")
    return 0


def set_project_status(
    owner: str,
    project_id: str,
    item_id: str,
    field_id: str,
    option_id: str,
    dry_run: bool,
) -> None:
    cmd = [
        "item-edit",
        "--id",
        item_id,
        "--project-id",
        project_id,
        "--field-id",
        field_id,
        "--single-select-option-id",
        option_id,
    ]
    if dry_run:
        print("DRY RUN:", "gh", "project", *cmd, "--owner", owner)
        return
    run_gh_project(owner, *cmd)


def reconcile_issue(
    args: argparse.Namespace,
    owner: str,
    project: dict[str, Any],
    status_field_id: str,
    status_options: dict[str, str],
) -> int:
    issue = get_issue(args.repo, args.issue)
    label_names = _issue_label_names(issue)
    invalid_ready_failure = (
        issue_ready_validation_failure(issue)
        if issue.get("state") != "CLOSED" and "agent:ready" in label_names
        else None
    )
    if args.status == "Ready" and invalid_ready_failure is not None:
        print(f"invalid issue #{args.issue}: {invalid_ready_failure}")
        return 1
    if args.status is None and invalid_ready_failure is not None:
        print(f"invalid issue #{args.issue}: {invalid_ready_failure}")
    try:
        items = list_project_items(owner, project["number"])
    except ProjectItemListDeferred as exc:
        print(f"skip issue #{args.issue}: {exc}")
        return 0
    item = find_item_by_number(items, "Issue", args.issue, args.repo)
    current_status = item.get("status") if item is not None else None
    desired = (
        desired_issue_status(issue, current_status)
        if issue.get("state") == "CLOSED"
        else args.status or desired_issue_status(issue, current_status)
    )
    if not desired:
        print(f"skip issue #{args.issue}: no derived status")
        return 0
    if item is None:
        print(f'add issue #{args.issue} to project "{project["title"]}"')
        if not args.dry_run:
            try:
                add_item_to_project(owner, project["number"], issue["url"])
            except subprocess.CalledProcessError as exc:
                if _should_retry_gh_error(exc):
                    return soft_fail_project_add("issue", args.issue, project["title"], exc)
                raise
            items = list_project_items(owner, project["number"])
            item = find_item_by_number(items, "Issue", args.issue, args.repo)
        if item is None and args.dry_run:
            return 0
        if item is None:
            return soft_fail_project_add("issue", args.issue, project["title"])

    current = item.get("status")
    if current == desired:
        print(f"issue #{args.issue}: already {desired}")
        return 1 if invalid_ready_failure is not None else 0
    print(f"issue #{args.issue}: {current or '<none>'} -> {desired}")
    set_project_status(
        owner,
        project["id"],
        item["id"],
        status_field_id,
        status_options[desired],
        args.dry_run,
    )
    return 1 if invalid_ready_failure is not None else 0


def reconcile_pr(
    args: argparse.Namespace,
    owner: str,
    project: dict[str, Any],
    status_field_id: str,
    status_options: dict[str, str],
) -> int:
    pr = get_pr(args.repo, args.pr)
    desired = desired_pr_status(pr, args.status)
    if not desired:
        print(f"skip pr #{args.pr}: no derived status")
        return 0
    try:
        items = list_project_items(owner, project["number"])
    except ProjectItemListDeferred as exc:
        print(f"skip pr #{args.pr}: {exc}")
        return 0
    item = find_item_by_number(items, "PullRequest", args.pr, args.repo)
    if item is None:
        print(f'add pr #{args.pr} to project "{project["title"]}"')
        if not args.dry_run:
            try:
                add_item_to_project(owner, project["number"], pr["url"])
            except subprocess.CalledProcessError as exc:
                if _should_retry_gh_error(exc):
                    return soft_fail_project_add("pr", args.pr, project["title"], exc)
                raise
            items = list_project_items(owner, project["number"])
            item = find_item_by_number(items, "PullRequest", args.pr, args.repo)
        if item is None and args.dry_run:
            return 0
        if item is None:
            return soft_fail_project_add("pr", args.pr, project["title"])

    current = item.get("status")
    if current == desired:
        print(f"pr #{args.pr}: already {desired}")
        return 0
    print(f"pr #{args.pr}: {current or '<none>'} -> {desired}")
    set_project_status(
        owner,
        project["id"],
        item["id"],
        status_field_id,
        status_options[desired],
        args.dry_run,
    )
    return 0


def reconcile_scan(
    args: argparse.Namespace,
    owner: str,
    project: dict[str, Any],
    status_field_id: str,
    status_options: dict[str, str],
) -> int:
    scan_started_at = _scan_started_at()
    watermark = load_scan_watermark()
    try:
        items = list_project_items_for_scan(owner, project["number"])
    except ProjectItemListDeferred as exc:
        print(f"skip project scan: {exc}")
        return 0
    repo = args.repo
    changes = 0
    invalid_ready_count = 0
    foreign_cards = 0
    for item in items:
        content = item.get("content") or {}
        kind = content.get("type")
        number = content.get("number")
        if kind not in {"Issue", "PullRequest"} or not number:
            continue
        if not card_belongs_to_repo(item, repo):
            # Another repository's card on a shared board: its own reconciliation owns it.
            foreign_cards += 1
            continue
        content_updated_at = _github_timestamp(content.get("updatedAt"))
        if (
            watermark is not None
            and content_updated_at is not None
            and content_updated_at < watermark
        ):
            continue
        current = item.get("status")
        desired = None
        url = content.get("url")
        if kind == "Issue":
            issue = get_issue(repo, number)
            label_names = _issue_label_names(issue)
            desired = desired_issue_status(issue, current)
            if "agent:ready" in label_names:
                failure = issue_ready_validation_failure(issue)
                if failure is not None:
                    print(f"invalid issue #{number}: {failure}")
                    invalid_ready_count += 1
            url = issue["url"]
        elif kind == "PullRequest":
            pr = get_pr(repo, number)
            desired = desired_pr_status(pr, None)
            url = pr["url"]
        if not desired:
            continue
        if current == desired:
            continue
        print(f"{kind.lower()} #{number}: {current or '<none>'} -> {desired}")
        set_project_status(
            owner,
            project["id"],
            item["id"],
            status_field_id,
            status_options[desired],
            args.dry_run,
        )
        changes += 1
        if item.get("id") is None and not args.dry_run and url:
            add_item_to_project(owner, project["number"], url)
    if invalid_ready_count:
        print(f"scan failed: {invalid_ready_count} invalid agent:ready issue(s)")
        return 1
    if not args.dry_run:
        persist_scan_watermark(scan_started_at)
    if foreign_cards:
        print(f"scan skipped {foreign_cards} card(s) from other repositories")
    print(f"scan complete: {changes} change(s)")
    return 0


def reconcile_migration(
    args: argparse.Namespace,
    destination_owner: str,
    destination_project: dict[str, Any],
    status_field_id: str,
    status_options: dict[str, str],
    source_owner: str,
    source_project: dict[str, Any],
) -> int:
    """Copy source Project cards into the destination and reconcile Status.

    Source membership is intentionally preserved. The operation is idempotent:
    existing destination cards are reused and every apply ends with a fresh
    coverage and Status verification read.
    """
    if source_project.get("id") == destination_project.get("id"):
        print("migration failed: source and destination resolve to the same project")
        return 1

    try:
        source_items = list_project_items_for_scan(source_owner, source_project["number"])
        destination_items = list_project_items_for_scan(
            destination_owner, destination_project["number"]
        )
    except ProjectItemListDeferred as exc:
        print(f"migration failed: {exc}")
        return 1

    source_repo_items: dict[str, dict[str, Any]] = {}
    unsupported = 0
    for item in source_items:
        key = project_item_repo_key(item, args.repo)
        if key is None:
            unsupported += 1
            continue
        source_repo_items[key] = item

    destination_by_key = {
        key: item
        for item in destination_items
        if (key := project_item_repo_key(item, args.repo)) is not None
    }

    plan: list[tuple[str, dict[str, Any], str]] = []
    invalid_ready_keys: set[str] = set()
    already_present = 0
    planned_adds = 0
    planned_status_updates = 0

    for key, source_item in sorted(source_repo_items.items()):
        content = source_item["content"]
        kind = content["type"]
        number = content["number"]
        destination_item = destination_by_key.get(key)
        if destination_item is None:
            planned_adds += 1
        else:
            already_present += 1

        current_status = destination_item.get("status") if destination_item else None
        try:
            desired, ready_failure = desired_migration_status(
                args.repo, source_item, destination_item
            )
        except RuntimeError as exc:
            print(f"migration failed: {exc}")
            return 1
        if ready_failure is not None:
            print(f"invalid issue #{number}: {ready_failure}")
            invalid_ready_keys.add(key)

        if destination_item is None or current_status != desired:
            planned_status_updates += 1
        action = "add" if destination_item is None else "keep"
        status_action = f"set {desired}" if current_status != desired else f"already {desired}"
        print(f"plan {kind.lower()} #{number}: {action}; {status_action}")
        plan.append((key, source_item, desired))

    print(
        "migration plan: "
        f"source={len(source_repo_items)} already_present={already_present} "
        f"add={planned_adds} status_update={planned_status_updates} "
        f"unsupported={unsupported} invalid_ready={len(invalid_ready_keys)}"
    )
    if args.dry_run:
        print("migration dry-run complete: no Project items were changed")
        return 1 if invalid_ready_keys else 0

    for key, source_item, _desired in plan:
        if key in destination_by_key:
            continue
        content = source_item["content"]
        print(f"add {content['type'].lower()} #{content['number']} to destination")
        add_item_to_project(destination_owner, destination_project["number"], content["url"])

    # Refresh once after the add phase so status writes bind to destination item IDs.
    destination_items = list_project_items_for_scan(
        destination_owner, destination_project["number"]
    )
    destination_by_key = {
        key: item
        for item in destination_items
        if (key := project_item_repo_key(item, args.repo)) is not None
    }

    for key, source_item, desired in plan:
        destination_item = destination_by_key.get(key)
        content = source_item["content"]
        if destination_item is None:
            print(
                f"migration failed: {content['type'].lower()} #{content['number']} "
                "was not visible in the destination after add"
            )
            return 1
        if destination_item.get("status") == desired:
            continue
        print(
            f"{content['type'].lower()} #{content['number']}: "
            f"{destination_item.get('status') or '<none>'} -> {desired}"
        )
        set_project_status(
            destination_owner,
            destination_project["id"],
            destination_item["id"],
            status_field_id,
            status_options[desired],
            False,
        )

    verified_source_items = list_project_items_for_scan(source_owner, source_project["number"])
    verified_source_by_key = {
        key: item
        for item in verified_source_items
        if (key := project_item_repo_key(item, args.repo)) is not None
    }
    verified_items = list_project_items_for_scan(destination_owner, destination_project["number"])
    verified_by_key = {
        key: item
        for item in verified_items
        if (key := project_item_repo_key(item, args.repo)) is not None
    }
    missing_after = sorted(set(verified_source_by_key) - set(verified_by_key))
    status_drift_after: list[str] = []
    for key, source_item in sorted(verified_source_by_key.items()):
        destination_item = verified_by_key.get(key)
        if destination_item is None:
            continue
        try:
            fresh_desired, ready_failure = desired_migration_status(
                args.repo, source_item, destination_item
            )
        except RuntimeError as exc:
            print(f"migration failed during final verification: {exc}")
            return 1
        if ready_failure is not None:
            invalid_ready_keys.add(key)
        if destination_item.get("status") != fresh_desired:
            status_drift_after.append(key)
    print(
        "migration receipt: "
        f"source={len(verified_source_by_key)} added={planned_adds} "
        f"already_present={already_present} missing_after={len(missing_after)} "
        f"status_drift_after={len(status_drift_after)} "
        f"invalid_ready={len(invalid_ready_keys)}"
    )
    if missing_after:
        for key in missing_after:
            print(f"missing after migration: {key}")
    if status_drift_after:
        for key in status_drift_after:
            print(f"status drift after migration: {key}")
    return 1 if missing_after or status_drift_after or invalid_ready_keys else 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True, help="owner/repo")
    parser.add_argument("--owner", help="Project owner; defaults to repo owner")
    parser.add_argument("--issue", type=int, help="Issue number to reconcile")
    parser.add_argument("--pr", type=int, help="Pull request number to reconcile")
    parser.add_argument("--scan", action="store_true", help="Reconcile all existing project items")
    parser.add_argument(
        "--migrate-from-owner",
        help="Copy this owner's same-named legacy Project into --owner",
    )
    parser.add_argument("--status", choices=PROJECT_STATUS_VALUES)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply migration writes; migration is dry-run by default",
    )
    args = parser.parse_args()

    mode_count = sum(
        bool(value) for value in (args.issue, args.pr, args.scan, args.migrate_from_owner)
    )
    if mode_count != 1:
        parser.error("pass exactly one of --issue, --pr, --scan, or --migrate-from-owner")
    if args.apply and not args.migrate_from_owner:
        parser.error("--apply is only valid with --migrate-from-owner")
    if args.apply and args.dry_run:
        parser.error("pass only one of --apply or --dry-run")
    if args.migrate_from_owner and args.status:
        parser.error("--status is not valid with --migrate-from-owner")
    if args.migrate_from_owner:
        args.dry_run = not args.apply

    owner = args.owner or args.repo.split("/", 1)[0]
    project_name = load_governance_project_name()

    # Budget pre-gate — runs BEFORE any `gh project` GraphQL. `discover_project`
    # and `get_status_field` below each spend a GraphQL call, so the budget must
    # be checked here, not inside the per-mode reconcilers, or a burst of
    # low-budget events still drains the pool on discovery before skipping. The
    # probe itself is the free REST rate_limit endpoint. Scan uses the higher
    # floor; event reconciles use the optional floor.
    budget = graphql_budget_remaining()
    budget_floor = (
        GRAPHQL_SCAN_MIN_BUDGET
        if args.scan or args.migrate_from_owner
        else GRAPHQL_OPTIONAL_MIN_BUDGET
    )
    # The block decision also consults the SHARED GitHub-API kill switch
    # (app/dispatcher/github_call_logger.py::is_kill_switch_active — the single
    # enforcement point for #2746/GHAPI-C2). The kill-switch threshold lives
    # only in that module; never duplicate its threshold/env parsing here.
    kill_switch = is_kill_switch_active(budget)
    budget_low = budget is not None and budget < budget_floor
    if kill_switch or budget_low:
        target = (
            f"project migration from {args.migrate_from_owner}"
            if args.migrate_from_owner
            else "project scan"
            if args.scan
            else f"issue #{args.issue}"
            if args.issue
            else f"pr #{args.pr}"
        )
        if budget_low:
            reason = f"GraphQL budget low (remaining={budget} < {budget_floor})"
            if kill_switch:
                reason += "; GitHub API kill switch active"
        else:
            reason = f"GitHub API kill switch active (remaining={budget})"
        print(
            f"skip {target}: {reason} "
            "before project discovery; deferring to the next daily or manual reconcile"
        )
        event: dict[str, Any] = {
            "event": "github.budget.skip",
            "target": target,
            "stage": "pre-discovery",
            "remaining": budget,
        }
        if kill_switch:
            event["kill_switch_active"] = True
        _log_event(event)
        return 1 if args.migrate_from_owner else 0

    try:
        project = discover_project(owner, project_name)
        status_field_id, status_options = get_status_field(owner, project["number"])
        source_project = (
            discover_project(args.migrate_from_owner, project_name)
            if args.migrate_from_owner
            else None
        )
    except (RuntimeError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        result = warn_and_exit_if_project_unavailable(args, exc)
        return 1 if args.migrate_from_owner else result

    if args.migrate_from_owner:
        assert source_project is not None
        return reconcile_migration(
            args,
            owner,
            project,
            status_field_id,
            status_options,
            args.migrate_from_owner,
            source_project,
        )
    if args.scan:
        return reconcile_scan(args, owner, project, status_field_id, status_options)
    if args.issue:
        return reconcile_issue(args, owner, project, status_field_id, status_options)
    return reconcile_pr(args, owner, project, status_field_id, status_options)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as exc:
        if exc.stderr:
            sys.stderr.write(exc.stderr)
        raise
