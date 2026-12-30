"""Architecture tests for the hot-path PR governance contract.

These checks are intentionally cheap and text-based. They protect the direct-repair
and lightweight workflow invariants without pulling runtime smoke into docs or
skill-only changes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
from typing import NoReturn, Sequence

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]


def _read(rel_path: str) -> str:
    path = REPO_ROOT / rel_path
    assert path.exists(), f"Missing expected file: {rel_path}"
    return path.read_text(encoding="utf-8")


def test_devui_gateway_admission_owner_docs_preserve_security_and_topology() -> None:
    security = _read("docs/SECURITY.md")
    access = _read("companion-ui/docs/LOCAL_ACCESS_MODEL.md")
    runtime = _read("companion-ui/docs/UI_RUNTIME_BOUNDARIES.md")
    exposure = _read("companion-ui/docs/PRODUCTION_EXPOSURE_SECURITY_PROFILE.md")
    deployment = _read("docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md")
    devui = _read("docs/DEVUI.md")
    strategy = _read("docs/development/TEST_STRATEGY_HOT_PATH.md")
    stage = _read("docs/DEVUI_STAGE_A_READ_ONLY_OVERVIEW/README.md")
    parent = _read("docs/DEVUI_STAGE_A_READ_ONLY_OVERVIEW/PARENT_FEATURE_ISSUE.md")

    security_and_topology = "\n".join(
        (security, access, runtime, exposure, deployment, devui)
    )
    for fragment in (
        "COMPANION_UI_BIND_HOST=127.0.0.1",
        "127.0.0.1:8113:8113",
        "GET `/api/devui/overview`",
        "GET `/api/devui/focus`",
        "resolve_auth_subject(request, None)",
        "SUBJECT_TRUSTED_COMPANION_PROXY",
        "including `Via`",
        "no page/static route",
    ):
        assert fragment in security_and_topology, fragment

    assert "http://127.0.0.1:8113/devui/overview" in devui
    assert "port `18000` remains direct API health/version diagnostics" in devui
    assert "#4841 is transport only" in devui
    assert "#4836 must consume this transport unchanged" in devui
    assert "#4833 must verify its published candidate" in devui

    for fragment in (
        "tests/ops/test_prod_devui_gateway_config.py",
        "tests/companion_ui/test_devui_gateway_admission.py",
        "tests/builderops/test_devui_runtime.py",
        "exact-head CI",
    ):
        assert fragment in strategy, fragment

    for ledger in (stage, parent):
        assert "#4841" in ledger
        assert "#4836" in ledger
        assert "127.0.0.1:8113" in ledger
        assert "Port `18000` remains" in ledger

    # Transport is not presentation authority. The actual #4836 candidate
    # remains governed by the source-authorized Yggdrasil route.
    for ledger in (devui, stage, parent):
        assert "Yggdrasil" in ledger
        assert "#4836" in ledger


def test_devui_gateway_shell_owner_docs_preserve_topology_and_dependency_truth() -> None:
    devui = _read("docs/DEVUI.md")
    stage = _read("docs/DEVUI_STAGE_A_READ_ONLY_OVERVIEW/README.md")
    parent = _read("docs/DEVUI_STAGE_A_READ_ONLY_OVERVIEW/PARENT_FEATURE_ISSUE.md")
    runtime = _read("companion-ui/docs/UI_RUNTIME_BOUNDARIES.md")
    access = _read("companion-ui/docs/LOCAL_ACCESS_MODEL.md")
    exposure = _read("companion-ui/docs/PRODUCTION_EXPOSURE_SECURITY_PROFILE.md")
    deployment = _read("docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md")

    combined = "\n".join((devui, stage, parent, runtime, access, exposure, deployment))
    for fragment in (
        "/devui/overview",
        "/devui/focus?subject=...",
        "yggdrasil-constrained-reuse.v1",
        "#4746",
        "#4833/#4842",
        "exact two API GET",
        "FastAPI presentation route",
        "candidate",
        "not delivered",
    ):
        assert fragment in combined, fragment

    assert "companion-ui/companion-app/companion_ui/workspace/devui_candidate" in devui
    assert "port `18000` remains direct API health/version diagnostics" in devui
    assert "127.0.0.1:8113/devui/overview" in deployment


def test_hot_path_doc_defers_escalation_and_names_direct_repair_contract() -> None:
    text = _read("docs/development/PR_HOT_PATH.md")

    for fragment in (
        "PR_ESCALATION_PATHS.md",
        "## Direct Repair",
        "Type: docs | governance | code",
        "Validation: <checks run>",
        "## BuilderOps Routing",
        "Records/projections/receipts:",
        "Direct repair PRs are allowed without a governing issue when the change is bounded, immediate, and the PR body contains a complete Direct Repair block.",
        "The `Direct Repair` block is the contract for bounded direct repair PRs. The `BuilderOps Routing`",
        "If the `Direct Repair` block is present and complete, no separate lane checkbox is required.",
        "failing required tests or checks must be classified before merge",
        "delivery traceability must be preserved through either an issue-backed PR or a direct repair block",
    ):
        assert fragment in text, fragment


def test_pr_integration_skill_allows_all_approved_pr_lanes() -> None:
    text = _read(".codex/skills/pr-integration/SKILL.md")

    for fragment in (
        "an issue-backed PR exists with a bounded governing slice Issue",
        "a bounded direct repair PR exists whose body contains a complete `Direct Repair` block, or",
        "an issue-free docs-authoring or governance PR satisfies its approved lane contract.",
        "A governing issue is required for issue-backed implementation.",
        "do not invent an Issue or require a lane detour for routine integration.",
        "Do not require a separate governance/docs lane checkbox when the `Direct Repair` block already states `Type` and `Validation`.",
        "Missing issue traceability is an escalation trigger only when the PR is neither issue-backed nor an approved issue-free docs/governance or Direct Repair PR.",
    ):
        assert fragment in text, fragment


def test_pr_integration_skill_routes_review_repairs_by_severity() -> None:
    text = " ".join(_read(".codex/skills/pr-integration/SKILL.md").split())

    for fragment in (
        "Before any review-feedback repair, classify each finding by severity and required disposition",
        "Only P0/P1 findings enter repair and re-review.",
        "Do not route P2/P3 through the legacy `cheap fix` category",
        "explicitly reclassify it as P0/P1 and record the evidence before repair.",
    ):
        assert fragment in text, fragment


def test_verification_skill_distinguishes_issue_backed_and_direct_repair_modes() -> None:
    text = _read(".codex/skills/verification-and-closure/FULL_PATH.md")

    for fragment in (
        "For issue-backed PRs, close the exact closing issues and update the governing issue",
        "For direct repair PRs, verify the `Direct Repair` block instead of issue ACs.",
        "Do not create an Issue after the fact solely for a bounded direct repair.",
        "Direct repair merged: PR #<n>, type=<type>, validation=<checks>.",
    ):
        assert fragment in text, fragment


def test_verification_execution_checklist_uses_exact_closing_issue_set() -> None:
    text = _read(".codex/skills/verification-and-closure/FULL_PATH.md")

    for fragment in (
        "explicitly close every and only the authenticated `closing_issues`",
        "remove all agent labels from every closed issue",
        "never project an unclosed governing parent `Done`",
        "same PR-specific\n    result on every exact closed issue",
        "governing/closing identities equal the\n   durable receipt",
        "bounded monotonic supporting additions may be retained only as evidence",
    ):
        assert fragment in text


def test_verification_merge_uses_fixed_non_closing_commit_identity() -> None:
    text = _read(".codex/skills/verification-and-closure/FULL_PATH.md")
    normalized_text = " ".join(text.split())

    for fragment in (
        "reject any mismatch or title closing attempt",
        "exact-head REST endpoint using the verified SHA",
        "fixed non-closing commit title/message",
        "Never use GitHub-synthesized or caller-supplied free-form merge text",
        "prove its title/message contains no canonical or malformed closing attempt",
        "converts every authenticated closer to evidence-only `Refs`",
        "`closingIssuesReferences` is empty",
    ):
        assert fragment in normalized_text


def test_verified_merge_uses_authenticated_closing_projection_convergence() -> None:
    closure_skill = _read(
        ".codex/skills/verification-and-closure/FULL_PATH.md"
    )
    process_map = _read("docs/development/BUILDER_SYSTEM_PROCESS_MAP.md")
    phase_cli = _read("scripts/build_verified_issue_set_merge_phase.py")
    convergence_cli = _read(
        "scripts/await_verified_merge_projection_convergence.py"
    )
    verification_consumer = _read("app/dispatcher/verification_consumer.py")
    verification_github = _read("app/dispatcher/verification_github.py")

    for fragment in (
        "verified-merge-closing-projection-convergence.v1",
        "scripts/await_verified_merge_projection_convergence.py",
        "two empty admissible reads separated by bounded backoff",
        "one fresh final empty read",
        "reuse that receipt",
        "never post a duplicate authority receipt",
        "restore only the authority-authenticated canonical body",
        "no phase, merge, Issue, dispatcher, or lifecycle effect",
        "post-merge event enumeration and exact closure-attribution reconciliation",
    ):
        assert fragment in closure_skill or fragment in process_map, fragment

    for fragment in (
        "--projection-convergence-json",
        "--comments-json",
        "--final-projection-observation-json",
        "phase requires projection convergence",
        "one authenticated durable projection convergence",
        "prepared phase requires projection convergence and final observation",
    ):
        assert fragment in phase_cli, fragment

    for fragment in (
        "closingIssuesReferences(first: 11)",
        "userContentEdits(first: 1)",
        "rateLimit { cost remaining resetAt }",
        '"status": "failed_closed"',
        "return 2 if failure == \"timeout\" else 3",
    ):
        assert fragment in convergence_cli, fragment

    for reader in (verification_consumer, verification_github):
        assert "userContentEdits(first: 1)" in reader
        assert "userContentEdits(last: 1)" not in reader

    operating_model = _read("docs/architecture/SBS_OPERATING_MODEL.md")
    assert "verified-merge convergence rails" in operating_model
    assert "projection reads never replace post-merge closure attribution" in (
        operating_model
    )


def test_issue_to_code_skill_accepts_direct_repair_without_unconditional_issue_traceability() -> None:
    text = _read(".codex/skills/issue-to-code/SKILL.md")

    for fragment in (
        "Bounded direct repair PRs may proceed without a governing Issue when the PR body supplies the full contract via a complete Direct Repair block.",
        "For a bounded direct repair PR, treat the PR body as the contract and validate the Direct Repair block directly instead of requiring a governing Issue.",
        "Route only triggered cases to `docs/development/PR_ESCALATION_PATHS.md` or the heavier `pr-integration` path.",
    ):
        assert fragment in text, fragment


def test_issue_to_code_requires_canonical_issue_authority_at_publication() -> None:
    text = _read(".codex/skills/issue-to-code/SKILL.md")

    for fragment in (
        "exactly one `Governing-Issue: #<issue>` line",
        "closing-keyword line for fully delivered work",
        "approved multi-Issue PR",
        "PR_HOT_PATH.md :: Multi-Issue PR Scope",
    ):
        assert fragment in " ".join(text.split())


def test_issue_pr_governance_accepts_direct_repair_block_without_lane_checkbox() -> None:
    text = _read(".github/workflows/issue-pr-governance.yml")

    for fragment in (
        "const directRepairSectionMatch = body.match(/## Direct Repair",
        "const builderOpsRoutingMatch = candidateBody.match(/(?:^|\\n)## BuilderOps Routing",
        "const hasBuilderOpsRouting =",
        "const tier1LanePattern =",
        "const classifyIssueAuthority =",
        "const hasIssueAuthority =",
        "const builderOpsRouting = resolveBuilderOpsRouting(body, hasIssueAuthority);",
        "PR body must include `## BuilderOps Routing`",
        "const isDirectRepair =",
        "if (isDirectRepair) {",
        "includes a complete `Direct Repair` block",
        "Docs authoring lane",
        "Governance lane",
        "tests/architecture/test_pr_hot_path_governance.py",
    ):
        assert fragment in text, fragment

    assert text.index("const directRepairSectionMatch = body.match(/## Direct Repair") < text.index(
        "const docsAuthoringPattern ="
    )
    # resolveBuilderOpsRouting (issue #4272) is a pure function defined ahead of
    # classifyIssueAuthority; the ordering invariant that matters is unchanged:
    # the BuilderOps Routing section-matching logic is defined before the
    # authority classifier.
    assert text.index("const builderOpsRoutingMatch = candidateBody.match(/(?:^|\\n)## BuilderOps Routing") < text.index(
        "const classifyIssueAuthority ="
    )
    assert text.index("if (isDirectRepair) {") < text.index("const docsAuthoringPattern =")


def test_closed_issue_label_cleanup_is_idempotent() -> None:
    """The production cleanup path tolerates only the known absent-label race."""
    text = _read(".github/workflows/issue-pr-governance.yml")
    cleanup = text.split("  issue-agent-labels:", 1)[1].split(
        "  issue-shape:", 1
    )[0]

    assert "const removeIssueLabel = async (name) => {" in cleanup
    assert "if (error && error.status === 404) return;" in cleanup
    assert "throw error;" in cleanup
    assert "await github.rest.issues.removeLabel" in cleanup


def test_closed_issue_label_cleanup_removes_present_labels() -> None:
    """Both active-label collections use the production cleanup helper."""
    text = _read(".github/workflows/issue-pr-governance.yml")
    cleanup = text.split("  issue-agent-labels:", 1)[1].split(
        "  issue-shape:", 1
    )[0]

    assert cleanup.count("await removeIssueLabel(name);") == 2
    assert "for (const name of agentLabels)" in cleanup
    assert "for (const name of actionLabels)" in cleanup
    assert "issue.state === \"closed\" && agentLabels.length" in cleanup
    assert "issue.state === \"closed\" && actionLabels.length" in cleanup


def test_pr_template_includes_builderops_routing_receipt() -> None:
    text = _read(".github/pull_request_template.md")

    for fragment in (
        "## BuilderOps Routing",
        "Records/projections/receipts:",
        "Reason:",
    ):
        assert fragment in text, fragment


@pytest.mark.parametrize("lane", ["implementation", "docs-authoring", "governance"])
def test_publication_surfaces_require_governing_issue_identity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], lane: str
) -> None:
    from scripts.publication import main

    class ObservationReached(RuntimeError):
        pass

    class ReadOnlyProbe:
        def __init__(self) -> None:
            self.commands: list[tuple[str, ...]] = []

        def run(self, argv: Sequence[str], *, cwd: Path, input_text: str | None = None) -> NoReturn:
            self.commands.append(tuple(argv))
            # Stop at the first local observation. Existing publication tests
            # exercise the complete accepted lanes through exact PR readback.
            assert tuple(argv) == ("git", "rev-parse", "--show-toplevel")
            raise ObservationReached

    body_input = tmp_path / "body.json"
    body_input.write_text(json.dumps({"lane": lane, "issue_number": None}), encoding="utf-8")
    argv = ["plan", "--repository", "RasmusTho/agentic-pkm-mvp", "--worktree", str(tmp_path),
            "--branch", "codex/issue-free-contract", "--path", "docs/example.md", "--lane", lane,
            "--tier", "2", "--risk-assessment-complete", "--review-gate-complete",
            "--commit-message", "Bounded native publication", "--pr-title", "Bounded native publication",
            "--pr-body-input-json", str(body_input)]
    probe = ReadOnlyProbe()
    if lane == "implementation":
        assert main(argv, executor=probe) == 3
        assert "implementation requires a governing Issue" in capsys.readouterr().err
        assert probe.commands == []
    else:
        with pytest.raises(ObservationReached):
            main(argv, executor=probe)
        assert len(probe.commands) == 1
    publication_adapter = _read("app/builderops/publication.py")

    assert 'values.get("issue_number") != request.governing_issue' in publication_adapter
    assert 'argv.extend(["--issue-number", str(values["issue_number"])])' in publication_adapter


def test_pr_hot_path_names_canonical_full_path_publication_owner() -> None:
    hot_path = _read("docs/development/PR_HOT_PATH.md")
    publish_skill = _read(".codex/skills/publish-pr/SKILL.md")
    full_path = _read(".codex/skills/publish-pr/FULL_PATH.md")

    citation = ".codex/skills/publish-pr/FULL_PATH.md :: Procedure"
    assert citation in hot_path
    assert citation in publish_skill
    assert "## Procedure" in full_path
    assert "canonical full-path publication owner" in hot_path


def test_canonical_agent_rules_allow_open_multi_issue_governor() -> None:
    agents = _read("AGENTS.md")
    normalized_agents = " ".join(agents.split())

    for fragment in (
        "exactly one `Governing-Issue: #<id>` line",
        "the governing parent may remain open",
        "closing keywords name only the fully delivered issues",
        "PR_HOT_PATH.md :: Multi-Issue PR Scope",
    ):
        assert fragment in normalized_agents


def test_open_governing_parent_uses_issue_set_gate_not_unfinished_feature_acs() -> None:
    agents = " ".join(_read("AGENTS.md").split())
    hot_path = " ".join(_read("docs/development/PR_HOT_PATH.md").split())
    closure_skill = " ".join(
        _read(".codex/skills/verification-and-closure/FULL_PATH.md").split()
    )

    for text in (agents, hot_path, closure_skill):
        assert "exact closing" in text
        assert "issue-set contract" in text
        assert "unfinished feature" in text
        assert "do not block delivery" in text
    assert "all acceptance criteria from the governing Issue" not in closure_skill


def test_canonical_merge_policy_neutralizes_mutable_body_closers() -> None:
    agents = " ".join(_read("AGENTS.md").split())
    hot_path = " ".join(_read("docs/development/PR_HOT_PATH.md").split())
    closure_skill = " ".join(
        _read(".codex/skills/verification-and-closure/FULL_PATH.md").split()
    )

    for fragment in (
        "neutralize",
        "fixed non-closing",
        "explicitly close",
        "authenticated issue set",
        "race-added",
        "restoring the authenticated body",
        "durable receipt",
    ):
        assert (
            fragment in agents.lower()
            or fragment in hot_path.lower()
            or fragment in closure_skill.lower()
        )
    for fragment in (
        "scripts/prepare_verified_issue_set_merge.py",
        "scripts/build_verified_issue_set_merge_phase.py",
        "closingIssuesReferences` is empty",
        "latest `pr-contract` run triggered by that `edited` event",
        "Never reuse the pre-edit green `pr-contract` result",
        "explicitly close every and only",
        "plan_post_merge_reconciliation",
        "restore the authenticated original PR body",
        "prepared/merged/reconciled/restored",
        "merged-but-incomplete",
        "without resetting attempts or repair accounting",
        "every and only authenticated closing issue",
    ):
        assert fragment in closure_skill

    for fragment in (
        "prepared/merged/reconciled/restored phases",
        "every and only authenticated issue is closed",
        "resumes a crashed post-merge sequence idempotently",
        "without resetting attempts or repair accounting",
    ):
        assert fragment in hot_path

    verification_closer = " ".join(
        _read(".codex/agents/verification-closer.toml").split()
    )
    for fragment in (
        "prepared -> merged -> reconciled -> restored",
        "merged but incomplete",
        "without resetting attempts or repair accounting",
        "every and only the authenticated closing issues",
    ):
        assert fragment in verification_closer


def test_dispatcher_owner_doc_owns_schema_v6_merge_and_closure_invariants() -> None:
    owner_doc = " ".join(_read("docs/AGENT_ISSUE_DISPATCHER.md").split())

    for fragment in (
        "SCHEMA_VERSION = 6",
        "All v1 requests have unknown exact closure authority",
        "verification_legacy_recovery_audit.v2",
        "at most 10 closing issues",
        "prepared -> merged -> reconciled -> restored",
        "synthetic or malformed open-PR `merge_commit_sha`",
        "One bounded GraphQL `ClosedEvent.closer` batch",
        "a merge commit message can never become closer authority",
        "trusted-but-invalid receipt fails closed",
        "post-merge owner-doc check: PR #<PR>;",
    ):
        assert fragment in owner_doc


def test_owner_doc_policy_requires_pr_specific_child_and_open_parent_receipts() -> None:
    agents = " ".join(_read("AGENTS.md").split())
    hot_path = " ".join(_read("docs/development/PR_HOT_PATH.md").split())
    closure_skill = " ".join(
        _read(".codex/skills/verification-and-closure/FULL_PATH.md").split()
    )
    owner_doc_skill = " ".join(
        _read(".codex/skills/post-merge-owner-doc/SKILL.md").split()
    )

    assert "post-merge owner-doc result is PR-specific" in agents
    assert "every exact closed issue" in agents
    assert "distinct open governing parent" in agents
    assert "generic receipt or one for another PR" in agents
    assert "PR-specific receipt on every closed child" in hot_path
    assert "every exact closed issue" in closure_skill
    assert "post-merge owner-doc check: PR #<PR>;" in closure_skill
    assert "every exact authenticated closing issue" in owner_doc_skill
    assert "distinct open governing parent" in owner_doc_skill
    assert "generic receipt" in owner_doc_skill


import re as _re

from app.dispatcher.verification_contract import resolve_builderops_routing_status


_REQUIRED_FIELDS_PATTERNS = [
    _re.compile(r"(?:^|\n)Type:\s*(docs|governance|code)\s*(?:\n|$)", _re.IGNORECASE),
    _re.compile(r"(?:^|\n)Reason:\s*\S", _re.IGNORECASE),
    _re.compile(r"(?:^|\n)Validation:\s*\S", _re.IGNORECASE),
    _re.compile(r"(?:^|\n)Issue required:\s*no\b", _re.IGNORECASE),
]

_DIRECT_REPAIR_REGEX = _re.compile(
    r"## Direct Repair[\s\S]*?(?=\n##\s|\n---)|## Direct Repair[\s\S]*",
    _re.IGNORECASE,
)


def _is_direct_repair(body: str) -> bool:
    """Python port of the JavaScript `isDirectRepair` logic in issue-pr-governance.yml.

    No canonical `verification_contract` twin exists for this check yet (issue
    #4343 out-of-scope note); this remains the file's own port until one is
    added under a separate issue.
    """
    m = _DIRECT_REPAIR_REGEX.search(body)
    if not m:
        return False
    section = m.group(0)
    return all(p.search(section) for p in _REQUIRED_FIELDS_PATTERNS)


def _has_builderops_routing(body: str) -> bool:
    """Thin wrapper over the canonical `verification_contract` twin.

    `has_issue_authority` only affects `BuilderOpsRoutingStatus.satisfied`, not
    `.has_builderops_routing`, so any fixed value is safe here.
    """
    return resolve_builderops_routing_status(
        body, has_issue_authority=False
    ).has_builderops_routing


def _builderops_routing_satisfied(body: str) -> bool:
    """Thin wrapper over the canonical `verification_contract` twin.

    Tier 1 lane PRs (docs/development/GOVERNANCE_PROPORTIONALITY.md) may omit the
    BuilderOps Routing section entirely only when they are not issue-backed —
    absence means "none". A present but unfilled section is still rejected at
    every tier, and issue-backed PRs use the higher Tier 2+ requirement.

    `has_issue_authority` mirrors this file's own long-standing Fixes/Closes/
    Resolves detection (not the stricter `Governing-Issue:` line format that
    `resolve_issue_authority` requires) so every existing fixture's expected
    outcome is unchanged by this import swap.
    """
    has_issue_authority = bool(
        _re.search(r"(Fixes|Closes|Resolves)\s+#\d+", body, _re.IGNORECASE)
    )
    return resolve_builderops_routing_status(
        body, has_issue_authority=has_issue_authority
    ).satisfied


_VALID_DIRECT_REPAIR_FIELDS = (
    "Type: governance\nReason: bounded fix\nValidation: git diff --check\nIssue required: no"
)

_VALID_BUILDEROPS_ROUTING = (
    "## BuilderOps Routing\n"
    "- Records/projections/receipts: none\n"
    "- Reason: no operational BuilderOps material produced"
)


_CLOSING_LINE = _re.compile(
    r"^[ \t]*(?:fix(?:es|ed)?|close(?:s|d)?|resolve(?:s|d)?)[ \t]*:?[ \t]+#[1-9][0-9]*[ \t]*$",
    _re.IGNORECASE,
)
_CLOSING_MENTION = _re.compile(
    r"(?<![0-9A-Za-z_])(?:fix(?:es|ed)?|close(?:s|d)?|resolve(?:s|d)?)[ \t]*:?[ \t]+#([1-9][0-9]*)(?=$|[ \t.,;:)\]}])",
    _re.IGNORECASE,
)


def _undeclared_prose_closers(body: str) -> list[tuple[int, int, str]]:
    """Mirror the pr-contract rule: closers belong on dedicated declaration lines."""
    found: list[tuple[int, int, str]] = []
    for line_number, line in enumerate(body.splitlines(), start=1):
        if _CLOSING_LINE.fullmatch(line):
            continue
        for match in _CLOSING_MENTION.finditer(line):
            found.append((int(match.group(1)), line_number, line))
    return found


def test_prose_closing_keyword_is_rejected() -> None:
    """AC1: prose cannot grant GitHub closing authority."""
    body = (
        "## BuilderOps Routing\n"
        "Daily audit found PR #4141 closed #4140 while review comments remained."
    )
    assert _undeclared_prose_closers(body) == [
        (4140, 2, "Daily audit found PR #4141 closed #4140 while review comments remained.")
    ]

    workflow = _read(".github/workflows/issue-pr-governance.yml")
    assert "const undeclaredClosingMentions =" in workflow
    assert "PR body closing issue #${offending.issueNumber} on line ${offending.lineNumber}" in workflow
    assert "Reword narrative prose to avoid a closing keyword directly adjacent" in workflow


def test_declared_closing_lines_still_pass() -> None:
    """AC2: canonical single- and multi-issue declarations remain valid authority."""
    single_issue = "Governing-Issue: #4211\n\nFixes #4211"
    multi_issue = "Governing-Issue: #4200\n\nCloses #4201\nResolves #4202"

    assert _undeclared_prose_closers(single_issue) == []
    assert _undeclared_prose_closers(multi_issue) == []

    workflow = _read(".github/workflows/issue-pr-governance.yml")
    assert "const canonicalClosingLinePattern =" in workflow
    assert "const declaredClosingLines = canonicalBody.match(" in workflow


def test_direct_repair_accepted_when_block_is_first_section() -> None:
    """AC1: Direct Repair block followed by another section."""
    body = (
        f"## Direct Repair\n{_VALID_DIRECT_REPAIR_FIELDS}\n\n"
        f"{_VALID_BUILDEROPS_ROUTING}\n\n"
        "## Summary\nSome summary here."
    )
    assert _is_direct_repair(body), "Expected direct repair to be accepted when block is first"
    assert _has_builderops_routing(body), "Expected BuilderOps routing to be accepted"


def test_direct_repair_accepted_when_block_is_last_section_no_trailing_newline() -> None:
    """AC2: Direct Repair block at end with no trailing newline (GitHub strips trailing whitespace)."""
    body = (
        "## Summary\nSome summary here.\n\n"
        f"{_VALID_BUILDEROPS_ROUTING}\n\n"
        f"## Direct Repair\n{_VALID_DIRECT_REPAIR_FIELDS}"
    )
    # No trailing newline — this was the failing case before the regex fix
    assert not body.endswith("\n"), "Fixture must have no trailing newline to reproduce the bug"
    assert _is_direct_repair(body), "Expected direct repair to be accepted when block is last with no trailing newline"
    assert _has_builderops_routing(body), "Expected BuilderOps routing to be accepted"


def test_direct_repair_accepted_when_block_is_middle_section() -> None:
    """AC3: Direct Repair block surrounded by other sections."""
    body = (
        "## Summary\nSome summary.\n\n"
        f"## Direct Repair\n{_VALID_DIRECT_REPAIR_FIELDS}\n\n"
        f"{_VALID_BUILDEROPS_ROUTING}\n\n"
        "## Runtime behavior\nNo change."
    )
    assert _is_direct_repair(body), "Expected direct repair to be accepted when block is in the middle"
    assert _has_builderops_routing(body), "Expected BuilderOps routing to be accepted"


def test_builderops_routing_required_fields() -> None:
    """PR contract requires an explicit BuilderOps routing receipt."""
    valid_body = f"Fixes #123\n\n{_VALID_BUILDEROPS_ROUTING}"
    assert _has_builderops_routing(valid_body), "Expected BuilderOps routing section to be accepted"

    missing_records = "## BuilderOps Routing\n- Reason: no operational BuilderOps material produced"
    assert not _has_builderops_routing(missing_records), "Expected missing records line to be rejected"

    missing_reason = "## BuilderOps Routing\n- Records/projections/receipts: none"
    assert not _has_builderops_routing(missing_reason), "Expected missing reason line to be rejected"

    template_placeholders = (
        '## BuilderOps Routing\n'
        '- Records/projections/receipts: <ids or "none">\n'
        "- Reason: <why no BuilderOps material was created, or what was routed>"
    )
    assert not _has_builderops_routing(template_placeholders), "Expected unchanged template placeholders to be rejected"


def test_tier1_lane_pr_may_omit_builderops_routing() -> None:
    """Proportionality Tier 1: docs/governance lane PRs pass without the section (absence = none)."""
    governance_body = "- [x] Governance lane\n\n## Summary\nSkill text fix."
    assert _builderops_routing_satisfied(governance_body), "Expected governance-lane PR without section to pass"

    docs_body = "- [x] Docs authoring lane\n\n## Summary\nDocs clarification."
    assert _builderops_routing_satisfied(docs_body), "Expected docs-lane PR without section to pass"


def test_canonical_tier1_lane_import_detects_governance_removal(monkeypatch) -> None:
    """Proves the import swap closes the blind spot named in issue #4343.

    If "Governance" were dropped from the tier-1 lane rule in the canonical
    `verification_contract.TIER1_LANE_PATTERN` (mirroring a hypothetical
    matching regression in the workflow's own JS `tier1LanePattern`), this
    file's `_builderops_routing_satisfied` must observe that change, because
    it now calls the canonical twin instead of carrying its own untouched
    local copy of the regex.
    """
    import app.dispatcher.verification_contract as verification_contract

    narrowed_pattern = _re.compile(
        r"^\-\s+\[x\]\s+Docs authoring lane\b", _re.IGNORECASE | _re.MULTILINE
    )
    monkeypatch.setattr(verification_contract, "TIER1_LANE_PATTERN", narrowed_pattern)

    governance_body = "- [x] Governance lane\n\n## Summary\nSkill text fix."
    assert not _builderops_routing_satisfied(governance_body), (
        "Expected a canonical TIER1_LANE_PATTERN regression to be visible "
        "through the imported twin instead of masked by a local copy"
    )


def test_tier1_lane_pr_with_unfilled_section_still_rejected() -> None:
    """A present-but-placeholder BuilderOps Routing section fails even on Tier 1."""
    body = (
        "- [x] Governance lane\n\n"
        '## BuilderOps Routing\n'
        '- Records/projections/receipts: <ids or "none">\n'
        "- Reason: <why no BuilderOps material was created, or what was routed>"
    )
    assert not _builderops_routing_satisfied(body), "Expected unfilled section to be rejected on Tier 1"


def test_inline_section_name_mention_is_not_mistaken_for_the_section() -> None:
    """An inline prose mention of `## BuilderOps Routing` before the real section must not
    shadow it (regression: PR #1813 body described this very check and tripped the
    unanchored first-occurrence match)."""
    body = (
        "Fixes #123\n\n"
        "## Changes\n"
        "2. CI: `## BuilderOps Routing` remains required for Tier 2+.\n\n"
        f"{_VALID_BUILDEROPS_ROUTING}\n\n"
        "---"
    )
    assert _has_builderops_routing(body), "Expected the real section to be found despite inline mention"


def test_non_tier1_pr_still_requires_builderops_routing() -> None:
    """Tier 2+ (no lane checkbox) keeps the unconditional requirement."""
    body = "Fixes #123\n\n## Summary\nImplementation change."
    assert not _builderops_routing_satisfied(body), "Expected implementation PR without section to be rejected"

    valid_body = f"Fixes #123\n\n{_VALID_BUILDEROPS_ROUTING}"
    assert _builderops_routing_satisfied(valid_body), "Expected concrete section to satisfy at any tier"


def test_issue_backed_tier1_lane_pr_still_requires_builderops_routing() -> None:
    body = "Fixes #123\n\n- [x] Governance lane\n\n## Summary\nImplementation change."
    assert not _builderops_routing_satisfied(body), (
        "Expected issue-backed PR with stale Tier 1 checkbox to require BuilderOps routing"
    )


def test_direct_repair_rejected_when_fields_incomplete() -> None:
    """AC4: Body with Direct Repair block but missing required fields is rejected."""
    # Missing 'Issue required: no'
    body = "## Direct Repair\nType: governance\nReason: bounded fix\nValidation: git diff --check"
    assert not _is_direct_repair(body), "Expected direct repair to be rejected when fields are incomplete"

    # Missing 'Validation:'
    body2 = "## Direct Repair\nType: governance\nReason: bounded fix\nIssue required: no"
    assert not _is_direct_repair(body2), "Expected direct repair to be rejected when Validation is missing"

    # Missing 'Reason:'
    body3 = "## Direct Repair\nType: governance\nValidation: git diff\nIssue required: no"
    assert not _is_direct_repair(body3), "Expected direct repair to be rejected when Reason is missing"

    # Invalid Type value
    body4 = "## Direct Repair\nType: feature\nReason: fix\nValidation: git diff\nIssue required: no"
    assert not _is_direct_repair(body4), "Expected direct repair to be rejected when Type value is invalid"


def test_parent_issue_closure_keeps_delivery_scope_above_future_adoption() -> None:
    text = _read("docs/development/PARENT_ISSUE_CLOSURE.md")

    for fragment in (
        "Parent closure is not part of the default PR hot path unless this PR is the final child slice.",
        "Future adoption over N deliveries must not block closure of delivered, repo-verifiable scope.",
        "If the delivered scope is complete and the remaining work is only observation or follow-up learning, close the parent",
    ):
        assert fragment in text, fragment


def test_native_delivery_separates_review_from_executor_merge_protocol() -> None:
    router = _read(".codex/skills/verification-and-closure/SKILL.md")
    assert "Review depth is independent of merge mechanics" in router
    assert "approved bounded multi-Issue PRs" in router
    assert "--match-head-commit" in router
    assert "Never\n  switch an in-flight attempt to native delivery" in router
    assert "current-head CI cannot be replaced by local evidence" in router
    assert "closure attribution" in router
    assert "the PR base must be the repository's live default branch" in router
    assert "post-merge-owner-doc :: Reuse an existing assessment" in router


@pytest.mark.parametrize(
    "rounds,bad_closing_snapshot", [(0, False), (1, False), (2, False), (None, False), (2, True)]
)
def test_retired_routes_have_no_callers_and_active_routes_remain(
    tmp_path: Path, rounds: int | None, bad_closing_snapshot: bool
) -> None:
    """Exercise the workflow caller behind the retired review-only instruction route."""
    full_path = _read(".codex/skills/verification-and-closure/FULL_PATH.md")
    assert "is a full-path exception only for its authenticated review decision" not in full_path
    assert "For autonomous delivery, run the governing path's gate chain unattended" not in full_path
    assert "Wait **how** matters for CI" not in full_path
    for owner in (
        "SKILL.md :: Routing",
        "SKILL.md :: Validation",
        "README.md :: Workflow continuation",
        "CI_WAIT_CONTRACT.md :: Blessed path",
    ):
        assert owner in full_path

    workflow = _read(".github/workflows/verification-dispatch-request.yml")
    step = workflow.split("      - name: Fetch current PR and linked issue\n", 1)[1].split(
        "        id: snapshots\n", 1
    )[0]
    command = textwrap.dedent(step.split("        run: |\n", 1)[1])
    repository = "RasmusTho/agentic-pkm-mvp"
    body = f"Governing-Issue: #5858\n\nFixes #5858\n\nFinal-Review-Rounds: {rounds}"
    (tmp_path / "pr-fixture.json").write_text(json.dumps({"body": body}))
    closing = {
        "data": {"repository": {"pullRequest": {"closingIssuesReferences": {
            "nodes": [{"number": 5858, "repository": {"nameWithOwner": repository}}]
        }}}}
    }
    if bad_closing_snapshot:
        closing["errors"] = [{"message": "synthetic unavailable closing authority"}]
    (tmp_path / "closing-fixture.json").write_text(json.dumps(closing))
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    (binary_dir / "python3").symlink_to(sys.executable)
    gh = binary_dir / "gh"
    gh.write_text(
        f"#!{sys.executable}\n" + textwrap.dedent("""\
        import json
        from pathlib import Path
        import sys
        root = Path(__file__).resolve().parents[1]
        with (root / "gh-calls.jsonl").open("a") as output:
            output.write(json.dumps(sys.argv[1:]) + "\\n")
        if sys.argv[1:3] == ["api", "graphql"]:
            print((root / "closing-fixture.json").read_text())
        elif sys.argv[1:] == ["api", "repos/RasmusTho/agentic-pkm-mvp/pulls/5858"]:
            print((root / "pr-fixture.json").read_text())
        else:
            raise SystemExit(91)
        """)
    )
    gh.chmod(0o755)
    output = tmp_path / "github-output"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", command], cwd=tmp_path,
        env={**os.environ, "PATH": str(binary_dir) + os.pathsep + os.environ.get("PATH", ""),
             "PYTHONPATH": str(REPO_ROOT), "GITHUB_OUTPUT": str(output),
             "REPOSITORY": repository, "PR_NUMBER": "5858"},
        capture_output=True, text=True, timeout=20,
    )
    calls = [json.loads(line) for line in (tmp_path / "gh-calls.jsonl").read_text().splitlines()]
    assert calls[0] == ["api", f"repos/{repository}/pulls/5858"]
    dispatch = tmp_path / "verification-dispatch"
    if rounds != 2:
        assert result.returncode == 0, result.stderr
        assert len(calls) == 1  # No closing-reference request or downstream Issue lookup.
        assert output.read_text() == "full_path=false\n"
        assert not (dispatch / "full-path").exists()
        assert not (dispatch / "closing-issue-snapshot.json").exists()
    else:
        assert len(calls) == 2 and calls[1][:2] == ["api", "graphql"]
        assert (dispatch / "full-path").exists()
        if bad_closing_snapshot:
            assert result.returncode != 0
            assert "malformed" in result.stderr
            assert output.read_text() == "full_path=true\n"
            assert not (dispatch / "live-closing-issues.json").exists()
        else:
            assert result.returncode == 0, result.stderr
            assert output.read_text() == "full_path=true\nissue_number=5858\n"
            pr = json.loads((dispatch / "pr.json").read_text())
            assert pr["live_closing_issues"] == [{"number": 5858, "repository": repository}]
    assert "if: steps.snapshots.outputs.full_path == 'true'" in workflow


def test_validation_policy_reuses_evidence_without_relaxing_required_checks() -> None:
    policy = _read("docs/development/GOVERNANCE_PROPORTIONALITY.md")
    assert "## Evidence reuse and stop rule" in policy
    assert "Required GitHub checks remain current-head" in policy
    assert "Live deployment/health evidence" in policy
    assert "new agent" in policy
    implementation = _read(".codex/skills/issue-to-code/SKILL.md")
    assert "currently fails against the unchanged code path" not in implementation
    assert "One meaningful test may cover several ACs" in implementation


def test_routine_evidence_policy_preserves_material_and_executor_boundaries() -> None:
    """Routine evidence can stay in existing artifacts without weakening delivery gates."""
    readme = _read(".codex/skills/README.md")
    issue_to_code = _read(".codex/skills/issue-to-code/SKILL.md")
    capture = _read(".codex/skills/capture-learning/SKILL.md")
    retrospective = _read(".codex/skills/learning-retrospective/SKILL.md")
    coordinator = _read(".codex/skills/deliver-issue-set/SKILL.md")
    closeout = _read(".codex/skills/klart/SKILL.md")
    verification = _read(".codex/skills/verification-and-closure/SKILL.md")
    feedback = _read("docs/development/DELIVERY_FEEDBACK_LOOP.md")
    proportionality = _read("docs/development/GOVERNANCE_PROPORTIONALITY.md")
    closeout_normalized = " ".join(closeout.split())
    coordinator_normalized = " ".join(coordinator.split())
    feedback_normalized = " ".join(feedback.split())

    assert "Routine delivery already represented by its Issue, PR, or reviewed repo artifact is" in " ".join(
        issue_to_code.split()
    )
    assert "material, actionable-now" in issue_to_code
    assert "weekly cold-path" in capture
    assert "weekly cold-path review" in retrospective
    assert "existing durable authority" in readme
    assert "optional BuilderOps record availability is not an additional gate" in closeout_normalized
    assert "protected executor" in readme
    assert "Executor/in-flight delivery" in verification
    assert "current-head CI cannot be replaced by local evidence" in verification
    assert "identified worker/operation against live Issue/PR/SHA/worktree authority" in coordinator_normalized
    assert "event/cursor wait surface" in coordinator_normalized
    assert "known required check is failed" in coordinator_normalized
    assert "No new queue, evidence" in proportionality
    assert "material upstream repair is actionable now" in feedback_normalized
