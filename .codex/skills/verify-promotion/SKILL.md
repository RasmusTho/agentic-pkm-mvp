---
name: verify-promotion
description: "Verify that prod is healthy and functionally correct after a promotion or rollback: run health checks, status checks, and smoke assertions against the running prod channel."
---

# Verify Promotion

> **Status: current source promotion policy (ADR-0068 D4, Issue #6228).**
> `stable` is the production promotion authority. Normal advancement requires TEST-qualified
> candidate C ancestral to or equal to current `test`, trusted green TEST evidence, a durable functional PASS, and explicit approval
> of the concrete plan. Protected merge M records stable authority; it does not qualify a new
> source version or image. Production deploys the tested source C and immutable digest D.
> Repository support does not establish a running-prod observation or physical cutover. Current
> infrastructure observations belong to `RasmusTho/yggdrasil-infra/CURRENT_STATUS.md`.

Use this skill immediately after `execute-promotion` succeeds, and again after `rollback-promotion`. Its sole job is to confirm the running prod channel is healthy and report any failures clearly.

Do not use this skill to:
- produce the promotion plan (use `prepare-promotion`)
- execute the promotion (use `execute-promotion`)
- roll back a failed promotion (use `rollback-promotion`)

## Capability boundary

Read `docs/HEALTH.md` before running — it owns the health contract that this skill exercises. The release-channels validation path in `docs/RELEASE_CHANNELS/README.md` (Validation / acceptance path) defines what "accepted" means at the capability level; this skill covers the runtime verification step.

Verifying a promotion is Builder System boundary work: the verification receipt is a Builder System
governance artifact, while prod's health and behavior are Product/Runtime truth. Use
`docs/architecture/SBS_OPERATING_MODEL.md` to route SBS impact, owner-doc writeback, and
fitness-rule evidence without treating the verification receipt itself as runtime memory or
Product truth.

This skill is **prod-scoped**: it verifies the running prod channel only. Do not run it against
the test channel (`promote-to-test` runs its own test-scoped verification directly — see step 6
(Test-scoped verify) in that skill — because this skill's checks assume `PKM_ENVIRONMENT=prod`).

## Deployment model

Before verifying, resolve the prod channel's deployment model:

- **Checkout model (interim / no-dead-window):** the channel remains on the checkout model until a
  cutover receipt exists for prod: a fleet-model fitness PASS recorded at
  `ops/deployments/prod-latest.json`. In this mode, keep the existing checkout-based code-ref check
  against protected `stable`. A generated merge M is not automatically qualified as a checkout
  runtime; normal forward admission refuses that mismatch before effects.
- **Pinned-image model (post-cutover):** once the cutover receipt exists, verify the physical deploy
  by consuming the `scripts/deploy_channel.sh` receipt at `ops/deployments/prod-latest.json` and by
  confirming `/version` and `/api/health.version` report the authorized SHA. The checkout may still
  exist for operations, but it is not proof of running code after cutover.

### fleet-model fitness

Every post-promotion verification must run the live fleet-model guard:

```
python -m app.release_channels.fleet_model_fitness prod --json
```

The guard always checks `api`, `worker`, `watcher`, and the gateway. Capture-watch is required only
when `HEIMDAL_CAPTURE_WATCH_DIR` is non-empty in the running API container's resolved environment;
the direct guard reads only that configured/unconfigured state and never prints the value. The
deployment path passes its preflighted state explicitly. In the guard, a configured capture watcher
must be present and match the image/pin checks; the guard does not inspect its health. During deploy,
`scripts/deploy_channel.sh` enforces capture health separately through `capture_watch_gate`.

`model=checkout` is an allowed informational result before prod has a pinned-image cutover receipt.
In pinned-image mode, the guard is a required FAIL/PASS check: it must fail on any repo `/app`
bind-mount, channel pin vs running tag vs `/version` or `/api/health.version` divergence, API/gateway
SHA divergence, or gateway `/healthz` failure. The guard receipt embedded in
`ops/deployments/prod-latest.json` is the cutover evidence consumed by the deployment-model switch.

## What this skill does

1. Confirms the running source C and immutable digest D match the authorized deployment identity.
   For a normal pinned-image promotion, revalidate the approved plan through
   `python -m app.release_channels.stable_promotion --plan <plan> --phase deploy --candidate <C> --image-digest <D>`;
   read `ops/deployments/prod-latest.json`, including `stable_promotion`, and confirm its C/D, S/M,
   approval digest and functional receipt identity. `/version` and `/api/health.version` must report
   **C**, and the running image must be D; M is the protected stable merge, never an assumed tested
   runtime or rebuilt image. For separately authorized recovery verify the recorded previous-good
   pin and recovery receipt instead of applying forward-promotion eligibility. A checkout
   reproducibility check uses `python -m app.release_channels.prod_ref_fitness <prod-checkout>`
   (default stable); it does not grant promotion authority. In every model run the fleet-model
   fitness guard above and treat pinned-image guard failures as verification failures.
2. Confirms the prod Postgres container is healthy (port 15432 responsive, outbox consumer running, no error state in worker heartbeat).
3. Runs `python -m app.cli status` against the prod channel and confirms all components report healthy.
4. Runs `python -m app.cli settings-explain` against the prod channel and confirms the resolved environment is `prod`, the vault root is the real vault, and the DB resolves to the prod DB.
5. Runs the repo smoke gate against prod config through the shared host lease if the environment
   supports it; records the result:
   `python3 scripts/run_with_host_lease.py --resource pytest-not-pg --execution-id verify-promotion:<sha> --wait-seconds 900 -- pytest -q -m "not pg and not alpha_llm"`.
6. Checks the watcher heartbeat and confirms it is ticking within expected cadence.
7. Reads the latest outbox state and confirms no stuck or errored events from the promotion.
8. Reports a clear PASS / FAIL with the checks run and their results.
9. Appends the observed verification receipt (timestamp, checks run, outcome) after `<!-- promotion-outcomes -->` in the promotion plan file at `ops/promotions/YYYY-MM-DD-<short-sha>.md`.

## Pre-conditions

- `execute-promotion` or `rollback-promotion` has completed.
- The prod Postgres container is running (`make prod-up`).
- The prod process is running.

## Operator steps

The `verify-promotion ...` command below is a skill invocation, not an installed shell binary — it names this skill's entry contract and arguments.

```
verify-promotion [--plan ops/promotions/YYYY-MM-DD-<short-sha>.md]
```

If `--plan` is provided, the verification receipt is appended to it. If not, it is written to stdout only.

## What PASS means

All of the following are true:
- Code identity matches the current promotion ref/SHA for the active deployment model (see step 1).
- Status and settings-explain both report env=prod, correct vault, correct DB.
- Postgres healthy, outbox consumer healthy, watcher heartbeat within cadence.
- No stuck or errored events from the promotion window.
- Smoke gate green (or explicitly waived with a reason).

Any single failure is a FAIL. FAIL after `execute-promotion` → call `rollback-promotion`. FAIL after `rollback-promotion` → escalate to the operator for manual triage; do not attempt automated recovery.

## Key constraints

- Never interpret partial health as acceptable. Report FAIL and route to rollback.
- Never mark PASS without checking every check in steps 1-7 of "What this skill does" and every condition under "What PASS means".
- Always append the receipt to the plan file if one is provided — this is the capability-level validation evidence.
- In pinned-image mode, never treat a clean checkout as proof of deployed code; the deploy receipt
  and live version endpoints are the physical-deployment evidence.

## Authority order for decisions

1. `docs/HEALTH.md` — health contract
2. `docs/RELEASE_CHANNELS/README.md` — what constitutes post-promotion acceptance
3. `docs/ENVIRONMENTS.md` — environment contract (settings-explain expected outputs)

## Routing

- Called after: `execute-promotion` or `rollback-promotion`
- On PASS after execute: promotion is accepted; update the parent feature issue with a validation receipt
- On FAIL after execute: call `rollback-promotion`
- On FAIL after rollback: escalate to operator; do not loop

## Workflow continuation

Follow `.codex/skills/README.md :: Workflow continuation`. On PASS, record the acceptance evidence
and return to the promotion caller, updating the parent validation receipt when authorized. On FAIL
after execution, invoke `rollback-promotion`; on FAIL after rollback, preserve the operator triage
gate and do not start a recovery loop.
