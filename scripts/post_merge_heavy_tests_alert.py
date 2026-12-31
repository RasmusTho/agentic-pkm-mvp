"""Render the rolling alert Issues for red dev verification and nightly runs.

The heavy test targets that `scripts/select_pr_tests.py` defers from the PR
path run on the ygg `dev` VM; `.github/workflows/post-merge-heavy-tests.yml`
records the host's verdict, or runs a GitHub-hosted fallback when no verdict
arrives. When a run is red on `main`, the workflow opens one rolling
`type:bug` + `prio:high` Issue with this body (or comments on the open one),
and a later green verdict closes it. The body follows the canonical Issue
contract so the alert is directly pickup-ready (#6154, #6158).
`.github/workflows/integration-nightly.yaml` uses `--nightly` for its own
rolling Issue, which only a green nightly closes (#7098).
`scripts/rolling_pg_alert.sh` uses `--builderops-pg` (#6813) and `--product-pg` (#6806) the same way.
"""

from __future__ import annotations

import argparse
from pathlib import Path

ALERT_TITLE = "bug: dev verification is red on main"
LEGACY_ALERT_TITLE = "bug: post-merge heavy tests are red on main"
NIGHTLY_ALERT_TITLE = "bug: integration-nightly is red on main"
BUILDEROPS_PG_ALERT_TITLE = "bug: Builder System PG acceptance is red on main"
PRODUCT_PG_ALERT_TITLE = "bug: Product PG acceptance is red on main"
ALERT_LABELS = ("type:bug", "prio:high", "agent:ready")
ALERT_MARKER = "<!-- post-merge-heavy-tests-alert:v1 -->"


def render_alert_body(*, sha: str, run_url: str, targets: str, reason: str = "") -> str:
    reason_line = f"\nReason: {reason}\n" if reason else ""
    return f"""{ALERT_MARKER}
## Context

Dev verification is red on `main` at `{sha}`: {run_url}
{reason_line}
These heavy targets are deferred from the required PR check `Unit tests (not pg)` unless a PR changes a source they exercise (owner decision 2026-10-16, #6154). They run on the ygg `dev` VM after the candidate's native dev deployment, before test promotion (#6227), and the workflow records that verdict as the `post-merge-heavy-tests/ygg` commit status. A red verdict holds this candidate from test promotion while later builds continue. A terminal dev deployment failure is a refused verdict (`dev_deploy_failed`). A red result means a regression may already be on `main`; a missing or refused verdict means the VM path itself is broken. Later red runs comment on this Issue. The next green verdict closes it.

Heavy targets: `{targets}`

## Scope

Find the failing tests (named in the reason above, or in the GitHub-hosted fallback log), identify the merged change that broke them, and repair the code or the test on `main`. For `dev_deploy_failed`, repair the failing native dev gate. For another missing or refused verdict, restore the host controller or VM path instead.

## Source Anchors

- `.github/workflows/post-merge-heavy-tests.yml`
- `scripts/post_merge_heavy_tests_verdict.py`
- `scripts/select_pr_tests.py :: HEAVY_PR_DEFERRED_TARGETS`
- `docs/development/TEST_STRATEGY_HOT_PATH.md`

## SBS Impact

Depends on the failing suite. Classify it from the failing tests' owning subsystem before repair.

## Constraints

- Do not remove, skip, or weaken a failing heavy test to turn the run green. Repair the regression.
- Do not move the target back onto the PR path as a workaround.

## Acceptance Criteria

- [ ] AC1: The dev verification verdict is green on `main` at a commit containing the repair. Verify: `docs/development/TEST_STRATEGY_HOT_PATH.md :: Post-merge heavy tests`

## Out of Scope

- Changing which targets are heavy. That needs its own Issue with a timing receipt.

## Suggested Validation

- Rerun the failing heavy target locally, or dispatch the workflow without a verdict for a GitHub-hosted run.

## Source Docs

- `docs/development/TEST_STRATEGY_HOT_PATH.md`
- `docs/TESTING.md`

## Applies learning (optional)

"""


def render_nightly_alert_body(*, sha: str, run_url: str, jobs: str) -> str:
    return f"""## Context

The scheduled `integration-nightly` run is red on `main` at `{sha}`: {run_url}

Red jobs: `{jobs}`

Later red runs comment on this Issue. The next green nightly closes it.

## Scope

Find the failing tests in the job summary and the uploaded `nightly-pytest-log-*` shard logs, and repair the code or the test on `main`. For a timeout, rebalance the suite groups.

## Source Anchors

- `.github/workflows/integration-nightly.yaml`
- `docs/development/TEST_STRATEGY_HOT_PATH.md`

## SBS Impact

Depends on the failing test. Classify it from the test's owning subsystem before repair.

## Constraints

- Do not remove, skip, or weaken a failing test, or only raise a timeout, to turn the run green.

## Acceptance Criteria

- [ ] AC1: `integration-nightly` is green on `main` at a commit containing the repair. Verify: `docs/development/TEST_STRATEGY_HOT_PATH.md :: Current Protection Surface`

## Out of Scope

- Changing what the nightly selects.

## Suggested Validation

- `gh workflow run integration-nightly.yaml --ref <branch>`

## Source Docs

- `docs/development/TEST_STRATEGY_HOT_PATH.md`
- `docs/TESTING.md`
"""


def render_builderops_pg_alert_body(*, sha: str, run_url: str, result: str) -> str:
    return f"""## Context

The Builder System PG acceptance run is red on `main` at `{sha}`: {run_url}

Job result: `{result}`

This is the only place where these tests run against PostgreSQL. They do not gate a channel. Later red runs comment on this Issue. The next green run on `main` closes it.

## Scope

Find the failing tests in the job log or the `builderops-pg-log` artifact, and repair the code or the test on `main`.

## Source Anchors

- `.github/workflows/postmerge-builderops-pg.yml`
- `app/ops/pg_acceptance.py :: BUILDER_SYSTEM_SELECTORS, run_sharded`
- `docs/development/TEST_STRATEGY_HOT_PATH.md`

## SBS Impact

Builder System CI. Classify the repair from the failing test's owning subsystem.

## Constraints

- Do not remove, skip, or weaken a failing test, or only raise a timeout, to turn the run green.

## Acceptance Criteria

- [ ] AC1: The Builder System PG acceptance is green on `main` at a commit containing the repair. Verify: `docs/development/TEST_STRATEGY_HOT_PATH.md :: Builder System PG acceptance`

## Out of Scope

- Moving the selection back into the channel deployments.

## Suggested Validation

- `python -m app.ops.pg_acceptance --ci --builder-system` against a disposable local `app_test` database.

## Source Docs

- `docs/development/TEST_STRATEGY_HOT_PATH.md`
"""


def render_product_pg_alert_body(*, sha: str, run_url: str, result: str) -> str:
    return f"""## Context

The Product PG acceptance job is red on `main` at `{sha}`: {run_url}

Job result: `{result}`

The controller does not deploy this build to DEV or TEST. Later builds continue. Later red runs comment on this Issue. The next green run on `main` closes it.

## Scope

Find the failing tests in the job log, and repair the code or the test on `main`. After a failure outside the tests, such as an image pull, rerun only the failed job.

## Source Anchors

- `.github/workflows/app-image-build.yml`
- `app/ops/pg_acceptance.py :: SELECTORS, PRODUCT_PROFILE`
- `docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md`

## SBS Impact

Depends on the failing test. Classify it from the test's owning subsystem before repair.

## Constraints

- Do not remove, skip, or weaken a failing test, or only raise a timeout, to turn the run green.
- Do not deploy the refused build by hand.

## Acceptance Criteria

- [ ] AC1: The Product PG acceptance job is green on `main` at a commit containing the repair. Verify: `docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md :: Changing the PG acceptance profile`

## Out of Scope

- Moving the selection back into the channel deployments.

## Suggested Validation

- `python -m app.ops.pg_acceptance --ci` against a disposable local `app_test` database.

## Source Docs

- `docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md`
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--run-url", required=True)
    parser.add_argument("--targets", required=True)
    parser.add_argument("--reason", default="")
    kind = parser.add_mutually_exclusive_group()
    kind.add_argument("--nightly", action="store_true", help="Render the nightly alert; --targets names red jobs.")
    kind.add_argument("--builderops-pg", action="store_true",
                      help="Render the Builder System PG alert; --targets is the job result.")
    kind.add_argument("--product-pg", action="store_true",
                      help="Render the Product PG alert; --targets is the job result.")
    result = parser.add_mutually_exclusive_group(required=True)
    result.add_argument("--output", help="Path to write the Issue body to.")
    result.add_argument("--print-title", action="store_true", help="Print the title of a PG alert.")
    result.add_argument("--print-labels", action="store_true", help="Print the labels of a new alert.")
    args = parser.parse_args()
    if args.print_title:
        if not (args.builderops_pg or args.product_pg):
            parser.error("--print-title needs --builderops-pg or --product-pg")
        print(PRODUCT_PG_ALERT_TITLE if args.product_pg else BUILDEROPS_PG_ALERT_TITLE)
        return 0
    if args.print_labels:
        print(",".join(ALERT_LABELS))
        return 0
    if args.nightly:
        body = render_nightly_alert_body(sha=args.sha, run_url=args.run_url, jobs=args.targets)
    elif args.builderops_pg:
        body = render_builderops_pg_alert_body(sha=args.sha, run_url=args.run_url, result=args.targets)
    elif args.product_pg:
        body = render_product_pg_alert_body(sha=args.sha, run_url=args.run_url, result=args.targets)
    else:
        body = render_alert_body(sha=args.sha, run_url=args.run_url, targets=args.targets, reason=args.reason)
    Path(args.output).write_text(body, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
