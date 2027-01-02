State: SoT v5.5 Reality-MVP baseline locked (baseline definition anchored in `docs/STATUS.md#baseline-definition`).
Doc role: Core SoT
Authority: Canonical testing and validation strategy for the active baseline, including required layers and guardrails for code changes.
# TESTING

## Layers
- Unit / contract testing: pure functions, schemas, adapters, and bounded logic in isolation.
- Integration testing: component boundaries such as API ↔ stores ↔ services, routing compilation, and outbox/store interactions.
- System / bootstrap testing: end-to-end runtime flows such as note → ingest → index → ASK, watcher → panel → promotion chains, and clean-state local startup/bootstrap verification.
- Scripted UAT: seeded-vault checks that assert operator-visible outcomes on the canonical local test path.
- Deployed technical acceptance: automated journeys against a qualified non-production candidate with isolated synthetic actors/data, proving the claimed user outcome and failure boundaries.
- Human acceptance exception: a specific human observation or reserved choice that cannot be automated; it is separate from technical test execution.
- System integration testing (SIT): opt-in flows that exercise multiple runtime systems or external dependencies together, such as live LLM/provider wiring and full startup/runtime verification.
- LLM eval (DeepEval/Ragas): opt-in `@pytest.mark.eval` tests for ASK/retrieval quality (see `docs/eval.md`).
- Property-based ingest invariants: `tests/ingest/test_normalize_properties.py` ensures normalize outputs Core-6 fields robustly.

## Architecture And SBS Fitness Checks

Architecture tests under `tests/architecture/` include deterministic fitness checks for target-state boundaries that are stable enough to enforce mechanically.

The first SBS enforcement rail is `tests/architecture/test_sbs_fitness_rules.py::test_target_sbs_contracts_do_not_reintroduce_active_vault_identity`. It is a read-only pytest check that scans target public SBS contract stubs outside the WSP ActiveContextSet contract for `activeVault`, `vaultPath`, `active_vault`, `vault_path`, `vault_root`, `vault path`, or `vault root` contract terms. Violations fail with file and line context and should be corrected by using an ActiveContextSet reference plus source binding. The check reports only; it does not mutate policy, memory, retrieval, knowledge, execution, or contract docs.

## Companion UI Browser Runtime Tests

Explicit DEV/TEST `text-capture` activation has source integration coverage in
`tests/deploy/test_text_capture_activation.py` and
`tests/api/test_text_capture_serving.py`. The tests use the actual host request,
supervisor, immutable journal, worker guard, deploy shell/source bootstrap and
API factory, with external native/model ports injected. They cover default/full
compatibility, propagation mismatch, same-operation refusal, foundational
admission failure, the finite method/path perimeter, startup/classifier omission,
and real temporary-vault capture → literal body discovery → exact original read
with WriteGuard/context and event receipts preserved. No live native dispatch or
provider inference is part of that proof.
The served document controller also crosses the real gateway and text API for
carrier-free and already selected scoped sessions. It uses the existing session
liveness reads and document-bound compatibility capture with real admission;
picker and note-save mutations remain unavailable. The live journey's plain and
compatibility capture URLs consume one shared capture budget and use the same
response/offline interception. These are temporary-fixture integration checks.

Text activation deliberately leaves semantic serving and background producers
unavailable; its liveness, version, cached health diagnostics or PG profile do not
qualify a full channel or signed TEST promotion. The deployment owner defines
the exact scope and retained identity/migration/rollback requirements. Actual
same-candidate DEV/TEST browser proof remains separate under #6321 and #3347.
The existing initialized-fixture, source selection, current-day-briefing or
disabled-producer navigation checks and one-use capture/no-replay admission below
are unchanged. A scope header or source-test PASS cannot replace any of them.

Decision (#1435): Companion UI client-JS runtime behaviour uses Playwright, not Selenium or
Preview-MCP-only UAT. Browser runtime tests are additive to the existing static
`tests/companion_ui/*_browser.py` assertions.

Use static Companion UI browser assertions when the contract is server-emitted HTML from
`render_index_html`: stable selectors, text, data attributes, fallback DOM, and API wiring visible
in the rendered string. These tests stay fast, run in normal pytest lanes, and do not require
browser binaries.

Use real browser runtime tests when the contract depends on actual client execution: dynamic
`import()` loading, DOM mutation after module scripts run, event/click behaviour, async fetch
handling, browser storage, or layout/runtime APIs. The current harness serves `render_index_html`
output on `127.0.0.1` and drives Chromium headlessly through Playwright.

Determinism rule: browser tests must not depend on live `esm.sh` or other network resources. The
browser harness fulfills the pinned Mermaid and CodeMirror module URLs from repo-local ESM stubs and
blocks unexpected external requests. These stubs prove Companion UI runtime wiring and graceful
degradation; they are not a new product bundle authority.

Execution:
- Normal companion UI test runs skip browser-runtime tests unless explicitly enabled.
- Local opt-in command:
  `COMPANION_UI_BROWSER_TESTS=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/companion_ui/test_runtime_unavailable_browser.py tests/companion_ui/test_mermaid_browser.py`
- CI runs these in `.github/workflows/browser-runtime.yml`: the deterministic, fully offline
  `test_runtime_unavailable_browser.py` runs as a **blocking** gate, while `test_mermaid_browser.py`
  stays advisory (step-level `continue-on-error`) so its heavier-ESM flakiness cannot block a PR.
  The existing smoke gates must not install browser binaries or depend on this job.
- Live UI smoke (`tests/companion_ui/test_companion_ui_live_smoke.py`) is a separate opt-in check
  against a *running* gateway; it skips unless `COMPANION_UI_SMOKE_URL` is set, so it never gates a PR.
  Before opening the entry surface, the smoke polls the ordinary read-only operator health route
  for a real healthy observation within a finite 60-second budget. Set
  `COMPANION_UI_SMOKE_HEALTH_WAIT_MS` to use a shorter positive budget. Entry navigation uses the
  same finite 60-second default through `COMPANION_UI_SMOKE_NAVIGATION_MS`; zero, unbounded, and
  values above 60 seconds are rejected. These checks do not synthesize freshness or healthy state.

The advisory Jev pilot wraps three finite offline browser matrices: Vault Browser listing/identity,
managed Focus owner facts and Focus evidence state. The default surface is `vault-browser`.

Install the Chromium version matching the selected Python Playwright package before the first
local run (CI already performs this setup). Preserve other installed browser versions:

```bash
PLAYWRIGHT_SKIP_BROWSER_GC=1 python3 -m playwright install chromium
python3 scripts/run_jev_browser_advisory.py --output-dir .codex-tmp/jev-browser-advisory
# Existing local Mac helper only, after installing the merged direct-tool script:
python3 scripts/run_jev_browser_advisory.py --output-dir "${ADVISORY_EVIDENCE_ROOT:?set a persistent evidence directory}" --live-jev
# The separate Focus surface uses the same helper and durable attempt fence:
python3 scripts/run_jev_browser_advisory.py --surface focus-owner-facts --output-dir "${ADVISORY_EVIDENCE_ROOT:?set a persistent evidence directory}" --live-jev
python3 scripts/run_jev_browser_advisory.py --surface focus-evidence-state --output-dir "${ADVISORY_EVIDENCE_ROOT:?set a persistent evidence directory}" --live-jev
```

For live runs, set `ADVISORY_EVIDENCE_ROOT` to a retained absolute directory outside temporary
worktrees. Use an isolated clean checkout. The runner retains exact source SHA, fixture/rubric versions,
JUnit, fixture screenshots/traces and a separate `jev-browser-advisory.v1` report. Vault Browser
requires all twenty exact browser cases to pass and all sixteen desktop/narrow observation records.
Skips, xfails, failed, missing or duplicate cases fail the deterministic gate before model
dispatch, including all four regressions for simultaneous partial/error and unresolved-identity
notices (registry `KD-87DEE784B97A`, repaired by #5980).
Eight desktop cases supply sixteen independent listing/identity Choice questions. Jev sees only
synthetic expected facts, visible status prose, any visible identity badge and row counts; no note paths,
titles, bodies, DOM or screenshots. The pane deliberately hides metadata badges; they are absent evidence, and healthy identity
judgments check for false degradation warnings. Unavailable identity requires explicit visible
disclosure. Narrow-pane behavior remains covered by exact browser tests.

Focus uses `tests/companion_ui/test_focus_owner_facts_runtime.py`: eight source/subject states
at two widths, all sixteen mandatory passes. Canonical and mixed-case complete subjects,
readiness-only, ask-only, unavailable, invalid outcome receipt, unrelated Issue and unrelated
repository fixtures exercise the production managed listener, shell and receipt transport; only
external source I/O is synthetic. Assertions preserve exact receipt references and requested
subject spelling, independent facts, explicit source limitations, GET-only requests and absence of
browser persistence. A bad outcome receipt must not suppress an independently admitted owner ask.
The separate `focus-owner-facts-v1` fixture and `focus-owner-facts-truth-v1` rubric require sixteen
observations and submit eight desktop cases with independent facts/authority questions. Jev sees
only expected booleans and visible fact, owner-source limitation and legality prose. Receipt IDs,
proposal hashes, locators, titles, hidden disclosures, DOM and screenshots remain local. The
existing input, output, sixteen-question and elapsed-time bounds remain unchanged.

Focus evidence state uses `tests/companion_ui/test_focus_evidence_state_runtime.py`: fresh nonempty,
fresh empty, stale empty, unknown-timing empty, partial, unavailable and unread evidence, plus an
unavailable governing source, at two widths. All sixteen cases must pass. Synthetic inputs replace
the source-read boundary; the managed HTTP route, production composer, shell and source admission
still run. Fresh watermarked zero-result reads are ready; nonfresh empties remain partial, and a
ready context leaves next-step legality unchanged. The separate `focus-evidence-state-v1` fixture
and `focus-evidence-state-truth-v1` rubric assess visible state/evidence and authority independently.
Only allowlisted synthetic prose is sent; identifiers, hashes, watermarks, raw DOM and screenshots
remain local. CI runs this third surface offline with mandatory counts and always-retained
diagnostics. Daily Mac checks compare each surface's relevant source and preserve prior attempts.

Provider input/output uses the existing bounded `jev-direct` command and validator. The installed
helper must match the checked-out script, including the total deadline repair. Keys remain inside
the helper. Hosted browser CI runs contract tests and all three exact browser matrices with live Jev
disabled; its semantic report is explicitly unassessed. Daily live checks on the current Mac use
existing access and isolated main checkouts, checking only new relevant changes for the affected
surface. Each surface has its own versioned source/rubric report; an existing report or intent is
never replayed. Unchanged surfaces reuse their last evidence. Scheduler state
is local operational state; its readback/activation receipt belongs on the governing pilot Issue.

Semantic results are advisory: supported/contradicted judgments, unknown, low confidence (pilot
threshold 0.6), absent evidence and service failures cannot replace deterministic acceptance.
Confidence is concentration, not calibrated correctness. Reproduce a model flag before normal bug
triage. The retained report records fsynced attempt intent before dispatch; repeated or interrupted
source/rubric attempts in the same evidence root never replay. Do not reset the evidence root to
retry an ambiguous send. Review usefulness, false alarms, unknowns and cost by 2026-11-11;
the pilot does not make Product/Builder runtime TypeSafe acceptance claims.

The live core-flow suite is `tests/companion_ui/test_companion_ui_live_core_flow.py`. It uses the
same installed pytest/Playwright runtime and runs one serial journey per explicit private
dev/test manifest. Its eight results cover channel/build/health, note navigation, one governed
capture, visible literal-body search and click-open in the current and a fresh browser context,
exact object/vector freshness and direct retrieval diagnostics, one grounded ASK, and two
browser-local failure cases. The visible search/click-open result is the human-facing proof;
native admission, capture acknowledgement, direct API/index checks, and object/vector freshness
remain supporting diagnostics. Required model-health failure does not hide independent
navigation or capture results after channel, build and fixture checks succeed. Dependent steps
report `blocked` when their prerequisite could not be proved; their pytest assertions are nonzero.
Navigation uses the entry page's actionable browse control and scopes folder/note selection to
the visible browser, excluding its hidden responsive copy. Offline renderer-backed navigation
proofs in `test_live_core_flow_contract.py` run with `COMPANION_UI_BROWSER_TESTS=1` for both
cold-start and document entry pages, without reaching a real application endpoint. Opt-in
DEV/TEST execution remains separate, current-candidate, non-closing technical acceptance
evidence; a blocked or skipped live run is not a PASS and does not close the governing lifecycle.
The constrained-reuse browser proof also records observed request origins: Companion pages serve
the existing token roles with the shipped local-system font fallback, remove remote font imports at
the static-token serving boundary, and fail the proof if an unexpected external origin is observed.

```sh
COMPANION_UI_LIVE_CORE_FLOW=1 \
COMPANION_UI_CORE_FLOW_MANIFEST=/private/channel-core-flow.json \
PLAYWRIGHT_BROWSERS_PATH=/installed/playwright/browsers \
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
python3 scripts/run_with_host_lease.py --resource pytest-not-pg \
  --execution-id channel:sha:run-id --wait-seconds 30 -- \
  python3 -m pytest -p pytest_asyncio.plugin -p anyio.pytest_plugin -q -m 'not pg' tests/companion_ui/test_companion_ui_live_core_flow.py
```

The mode-0600 manifest supplies `channel` (`dev`/`test`), `ui_url`, `api_url`, `expected_sha`,
`run_id`, and a fresh absolute `output_dir`. UI/backend origins use the same explicit host and
channel ports (8111/18001 or 8112/18002), using exactly `127.0.0.1` on the selected guest so the native
diagnostic and HTTP requests reach the same host. A writing journey additionally supplies `vault_id`,
`vault_path`, `known_note_path`, `known_note_uuid`, `known_excerpt`, `capture_note_path`,
`capture_note_uuid`, `vault_binding_id`, and `embedding_identity`, with explicit boolean
`allow_capture` and `allow_ask`. A capture-only journey may additionally set `capture_only: true`,
which requires `allow_capture: true` and `allow_ask: false`; its bounded four-step selection ends
after visible body-phrase discovery/click-open in the current and fresh browser contexts, so it
does not require semantic-index freshness or ASK/model success. Run that mode explicitly with
`tests/companion_ui/test_companion_ui_live_core_flow.py::test_04_capture_survives_new_browser_context`.
That selected test requires all four exact PW-01–PW-04 results and the aggregate `passed` result,
not merely PW-04. In an admitted `text-capture` activation, PW-01 requires the exact backend/gateway
version and channel, unchanged native fixture/navigation admission, and successful API `/healthz`
with the deployed `text-capture`/`full-channel-qualified: false` response headers. The gateway's
health diagnostics must independently report that same scope and `full_channel_qualified: false`.
The report retains `global_health` flags and failed required-check names, even when the scoped
text journey passes; it never promotes degraded global health to a full-channel PASS. Missing or
contradictory scoped evidence refuses before navigation or capture. A healthy ordinary full
activation can still run capture-only, while the full eight-step journey retains its existing
global-health requirement and independent per-step reporting.
Operator-qualified non-production fixtures are distinct per
channel. Before HTTP admission, native Docker reads bind the loopback gateway's running image,
published port, exact startup configuration and resolved upstream address to the selected API
container. The passive probe checks existing last-active restore inputs and complete vault/local
identities before a context read can restore selection; a configured registry must already have
its private lock and canonical rollback export. It refuses initialization, recovery, projection
repair and missing identities. A settings-rebind record is supported only in settled
`no_lifecycle` or `committed` state: applied and reload revisions must equal desired, the candidate registration
must identify the approved physical root, the persisted last-active reference must already match
that candidate, and its existing private ingress lock must be present. Legacy registrations may
omit their optional vault ID; a conflicting ID is refused and the initialized source identity is
still checked against the approved ID. A committed state additionally requires the
existing private, checksum-valid watcher receipt to report `completed` for the exact
desired revision, prior binding and candidate binding. This is the producer's
same-selection/no-reload path; pending transitions remain refused. Then the API's active context is rechecked
before navigation/effects. Note clicks use the manifest's navigation budget;
`request_ms` may be at most 180000 to cover the separately bounded capture and ASK
operations. A longer budget never acknowledges a write or permits a replay.
Evidence paths must be canonical and outside the canonical approved vault path.
This applies independently of capture permission.
The existing compatibility capture endpoint
retains its own authority semantics, so callers must keep the selected fixture stable during the
bounded test window. This test preflight is not a new server-side atomic vault fence.

Gateway document GETs also invoke the server's first-contact briefing trigger. Before the first
navigation and each later root/note navigation, fixture admission runs a native read-only check
using that producer's local date and canonical briefing path. Navigation requires the producer
to be disabled or today's regular dated artifact to exist within the approved vault; otherwise
it reports `blocked` before opening a page. The test never invokes the trigger or creates a
briefing to satisfy this precondition. Keep the fixture and dated artifact stable for the run.

The browser request guard durably consumes a mutation slot before forwarding at most one armed
capture POST and one armed ASK POST to the
declared gateway. It blocks other mutation requests. Capture/ASK refusal cases abort or fulfill
only their isolated browser context; they do not establish real-model acceptance. The native
read probe checks the selected API image, approved source UUID and storage binding, and reads
the capture endpoint's effective destination and that object's vector provenance using the
producer's canonical content hash. This diagnostic supports the existing unscoped compatibility
binding and reads the exact object/vector row in a transaction made read-only before its first
query; it does not initialize store providers (whose constructors may repair data). It performs no
deployment, service restart, reindex, reset or deletion. Captured synthetic data and its actual
acknowledgement are retained immediately in an atomic report snapshot before later UI assertions.
An observed `written` response is distinct from a validated capture; dependent readback/index
steps require the validated acknowledgement, rendered trace and source readback. ASK also requires
real provider/model provenance and rejects the runtime's mock/backend-mock synthesis shape;
do not rerun the whole write sequence as a retry.

`report.json`, failure screenshots and a Playwright trace are private in `output_dir`. The report
labels `passed`, `failed` and dependency-`blocked` steps separately and records timings, exact SHA,
run ID and capture acknowledgement. A directory already containing evidence is refused rather
than overwritten. With opt-in disabled the module skips in ordinary CI; explicit opt-in with a
missing/invalid manifest or unavailable prerequisite is not a successful skip. Live reports are
application observations and may remain red when the test implementation's deterministic contract
tests pass; neither result by itself establishes release acceptance.

## Panel Read-Mode Checkbox Projection Coverage

Companion UI read-mode Panel checkbox confirmation must keep focused coverage for:

- Parser/mapping tests proving only valid `AI-åtgärder` task checkboxes are eligible and code-block/ordinary-task checkboxes are excluded.
- Projection endpoint validation tests for `note_path`/`artifact_id`, `panel_id`, `option_id`, `content_hash`/`source_hash`, pending/selectable status, and stale-content rejection.
- Stale source tests covering changed content, moved options, missing options, removed proposal sections, and duplicate labels.
- WriteGuard and safe/degraded-mode tests proving projection does not bypass governed write policy.
- Idempotency/retry tests for duplicate browser clicks, request retries, already-checked options, watcher overlap, and projection-success/execution-failure separation.
- Watcher/runtime convergence tests proving Obsidian/plain-text checked checkboxes and Companion UI projection produce the same runtime semantics and receipts.
- Companion UI read-mode browser tests proving ordinary task checkboxes remain read-only/non-agent controls and only runtime-declared Panel options call the projection endpoint.
- Ordinary Markdown task-list regression tests proving generic rendered task-list DOM never becomes Panel authority.
- Obsidian/text-editor compatibility tests proving manually changing `- [ ]` to `- [x]` in a valid Panel remains a valid confirmation path.

The source-backed read-mode projection endpoint is `POST /api/panel/checkbox-projection`.
The existing `POST /api/panel/confirm` path remains the staged/transient confirm API and
must not be treated as Markdown checkbox projection coverage.

## Layer mapping
| Layer | Focus | Representative suites | Command |
| --- | --- | --- | --- |
| Unit | Correct logic in one function/class/module | `tests/components/llm/test_router.py`, `tests/settings/test_model_registry.py`, `tests/guards/test_no_hardcoded_inbox_scope.py` | `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/components/llm/test_router.py tests/settings/test_model_registry.py tests/guards/test_no_hardcoded_inbox_scope.py -m "not pg"` |
| Integration | Boundaries and data integration inside this repo | `tests/settings/test_runtime.py`, `tests/settings/test_auto_heal.py`, `tests/cli/test_health_llm_routing.py`, `tests/runtime/test_startup_env.py` | `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/settings/test_runtime.py tests/settings/test_auto_heal.py tests/cli/test_health_llm_routing.py tests/runtime/test_startup_env.py -m "not pg"` |
| System | Whole-system end-to-end flows in a production-like local test harness | `tests/e2e/test_reality_mvp_pipeline.py`, `tests/e2e/test_watcher_registry_e2e.py` | `STORE_BACKEND=memory PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/e2e/test_reality_mvp_pipeline.py tests/e2e/test_watcher_registry_e2e.py -m "not pg"` |
| SIT | Cross-system/runtime/provider integration, often opt-in or environment-dependent | `tests/e2e/test_panel_llm_e2e.py`, `tests/reasoning/test_reasoning_llm_live_alpha.py`, `tests/cli/test_llm_doctor_cli.py` | `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/cli/test_llm_doctor_cli.py -m "not pg"` |

## Execution Model

The active strategy is a lightweight verification and acceptance spine. It is V-model-inspired in the sense that each capability should define intent, implementation slices, verification, and acceptance, but it is intentionally kept practical and lightweight.

The root pytest harness allocates and validates a fresh temporary-root namespace
for each invocation before collection, so concurrent processes do not share pytest's
numbered-directory root. Provisioning failure aborts the run before test execution.
`tests/governance/test_pytest_temp_root_isolation.py` exercises the root hook in
overlapping subprocesses and injects creation and validation failures before collection.
New namespaces carry an owner marker and a lifetime lock; nested invocations also hold
the enclosing marked namespace locks and extend their retention on completion. Each
invocation may reclaim marked, inactive direct-child namespaces at least seven days
after a recorded completion. A missing, invalid or unverifiable owner or completion,
an uncertain child, an active lock or process, and a symlink cause preservation.
Pre-existing unmarked namespaces remain untouched, and cleanup errors do not block the
test run. The default parent is a stable UID-owned private directory under the system
temporary directory; an inherited debug root still receives a direct child. Pruning
requires a UID-owned 0700 parent on a qualified ownership-enforcing mount and a common
advisory lock across cooperating harnesses. macOS `noowners` and unknown filesystem
semantics are unqualified; mount identity is checked again before moving or deleting a
candidate. Candidates containing another mount, special files, or entries that cannot
be inspected are preserved. The parent listing and each candidate scan have a limit of
100,000 entries and share a five-second pre-rename budget; a root not fully checked
remains for separately qualified maintenance. This
does not interrupt a stalled filesystem call or bound deletion after the rename. An
unqualified default mount fails setup, while an inherited unqualified
parent permits isolated runs without pruning. A same-UID or root process that deliberately bypasses this lock is outside
the protection boundary; unqualified inherited parents are not pruned. Enclosing
markers on confirmed `noowners` mounts are left untouched; qualified enclosing
namespaces still hold lifetime fences. If an enclosing marker exists but the mount
probe is inconclusive, setup fails rather than running without its lifetime fence.
On a qualified mount, an existing unsafe marker fails
setup rather than being treated as unmarked legacy. Setup waits up to 30 seconds for a valid busy parent lock, then fails loudly. Cleanup releases that
lock before recursive deletion, so normal deletion does not delay new invocations.
The full-suite selection remains unchanged. When the governing Issue requires it,
run it under the lease owned by the development validation baseline:

```bash
python3 scripts/run_with_host_lease.py --resource pytest-not-pg --execution-id <issue-or-pr>:<sha> -- pytest -q -m "not pg"
```

For environment triage, `scripts/validation_environment_readiness.py` is an opt-in, value-free
diagnostic that reports interpreter import compatibility, selected helper visibility, and whether
the PG lane is absent, forbidden, ambiguous, or explicitly disposable. It does not connect to
Postgres, invoke a provider, or change the execution model. The existing resolver and
`scripts/run_with_host_lease.py` remain the command and host-global coordination surfaces. Make
target selection tracked by #5805 remains separate pending work; the diagnostic does not
ship or change that selection. Temporary-root isolation is supplied by the root harness above.

| Level | Purpose | Typical scope | Gate posture |
| --- | --- | --- | --- |
| Unit + contract | Catch logic/schema regressions early | pure functions, adapters, event shapes, settings validation | PR-blocking |
| Integration | Prove backend/runtime seams | pg-backed stores, queue wiring, API/store seams, CLI/service boundaries | PR-blocking for touched seams or nightly |
| System / bootstrap | Prove the canonical runtime and clean-state bootstrap chain works | watcher/runtime loop, ingest→index→ASK, docker/runtime smoke, `make test-bootstrap` slices | PR smoke plus broader nightly |
| Scripted UAT | Prove the seeded-vault operator path works | seeded vault, receipts/intents, rerun idempotence, status/health assertions | release/UAT gate |
| Deployed technical acceptance | Prove the claimed user outcome works on the deployed candidate | qualified TEST journeys, isolated synthetic fixtures, actual required integrations | feature/parent acceptance gate |

## Testing, Verification, Validation, And Acceptance

Use these terms distinctly in both docs and execution:

- Testing = the commands, suites, and checks that run.
- Slice verification = proof that one bounded slice / child issue implemented its intended contract correctly.
- Scenario acceptance = whether the human outcome and failure boundaries described in the Scenario Acceptance Matrix are met.
- Feature validation = proof that the composed user-facing outcome works across its required capabilities, surfaces, integrations, and subsystems, sometimes after merge.
- Capability validation = proof that a reusable function meets its typed contract and belongs coherently to its named subsystem; it does not replace scenario or feature acceptance.
- Acceptance = the evidence-backed conclusion that the repo can now claim and support the scoped feature outcome or capability contract in owner docs, with any genuine human exception resolved.

Real-life evidence rule:
- PRs should carry slice verification evidence.
- Parent feature issues should carry end-to-end user-outcome validation evidence; parent capability issues, when used, should carry contract-level evidence. Both keep the applicable acceptance checklist in the issue body and validation comments.
- Owner docs should change when the accepted support claim changes, not for every rerun or post-merge observation.

This keeps docs stable while still allowing truthful post-merge validation.

### Automated Technical Acceptance

This section owns Builder System technical acceptance policy. A human need describes the outcome
to prove; it does not assign the test execution to a human. Technical acceptance is automated by
default in **TEST**, including client interaction, composed feature flows and their failure paths.
Use a short **DEV** smoke for the deployed candidate and add DEV scenarios only when a DEV-specific
contract or unresolved failure requires them. TEST acceptance supplements relevant pre-merge
verification; neither a merged child nor green unit tests prove a composed deployed outcome.

Qualified acceptance requires:

- **Actual candidate identity.** Bind the observed running UI/backend and required producer to the
  intended channel and immutable source SHA/image digest using the existing channel/native
  receipts. A configured ref, healthy endpoint, test double or result from another candidate is
  insufficient. Reuse the same-candidate DEV/TEST deployment evidence; do not deploy or migrate
  merely because this policy requests proof.
- **Isolated actors and data.** Use a qualified synthetic test actor, source binding and fixtures
  within the existing non-production authority. Preserve admission, WriteGuard, locks, credential
  isolation and Product human-intent guards. Qualify each scenario's effects before execution;
  synthetic approval exercises that actor's permitted path and never records an actual owner's
  acknowledgement. The passive core-flow admission does not authorize additional writes.
- **Observable journeys.** Map every scoped AC to executable assertions of the user outcome,
  provenance and failure boundaries. Use the source-selected integration when the outcome claims
  it, including real TTS/provider or calendar paths; deterministic doubles prove wiring and refusal,
  not the claimed live integration. Client motion, focus, caret restore and playback require real
  browser execution. Keep future/non-baseline scenarios distinct under the dual validation model.
- **Complete proof.** Every required scenario must actually pass. Missing, blocked, failed, skipped,
  xfailed or excluded required tests cannot count as PASS. An opt-in suite skipped in ordinary PR CI
  remains pending acceptance. Required source-selected integration unavailability may prove graceful
  degradation while leaving the successful integration AC unmet.
- **Existing evidence and ownership.** Keep the scenario inventory, results, candidate identity,
  timings and relevant trace/screenshots/receipts in existing private artifacts and link the outcome
  from the parent or explicit acceptance Issue. Reuse valid evidence and rerun affected scenarios
  only; do not replay an uncertain write. `verification-and-closure` owns the acceptance check,
  parent reconciliation and PR-specific owner-doc result. This policy adds no registry or state.

Missing proof is executable Builder work. An unavailable qualified environment uses
`agent:blocked` / `action:restore-environment` with the named channel/service, recovery owner and
exact `unblocks_when`. Missing scenario automation becomes one bounded implementation child with
meaningful `Verify:` targets; the parent stays a validation hub. Existing infrastructure ownership,
release/deployment authority, normal non-production migration policy and production/operator gates
continue to govern the effects. A generic "live/operator acceptance" stop adds no authority gate.

The fixed autonomous-operations runner is
`tests/operations/live_operations_acceptance.py`. On the qualified native Linux host, use its
separately installed runtime (the core Docker image does **not** install the MCP SDK/sidecar):

```sh
/opt/yggdrasil/bws-deploy-runtime/bin/python -m tests.operations.live_operations_acceptance test NATIVE_OPERATION_UUID
/opt/yggdrasil/bws-deploy-runtime/bin/python -m tests.operations.live_operations_acceptance dev DEV_NATIVE_OPERATION_UUID --test-receipt /var/lib/yggdrasil/bws-deploy/operations-acceptance-results/test-NATIVE_OPERATION_UUID/receipt.json
```

These are observations and bounded Product journeys, not deployment or restoration commands.
Before any client contact, the native producer reads the current committed **full** channel
operation, original private native request/PG acceptance, actual running API/UI containers and
immutable image, baked Git resources and exact executing producer bytes. It separately checks the
installed sidecar, official SDK, Python runtime, Playwright and browser resource hashes against
that candidate. Core-flow capture activation or web resource inventory alone cannot qualify it.
The browser probe reads Playwright's installation dry-run metadata for the headless-shell payload
provisioned by the native bootstrap, then hashes its unique installed executable. The journey
rechecks and explicitly launches that exact executable. Missing, ambiguous, symlinked or foreign
payloads refuse; qualification never downloads, installs or starts a browser.

The supported explicit preparation entrypoint is the registered native/operator command below.
Its argparse entrypoint uses the existing native runtime dependencies; the full Product CLI
also exposes `ops prepare-operations-fixture` as an alias of the same composition.
It requires a **previously initialized, registered, isolated synthetic binding** and the already
configured local-operator principal and instance. Normal vault initialization and registration keep
their own explicit operator authority; preparation does not initialize an unknown folder or create
a principal, binding, consent grant, key or archive volume. The existing local clone must permit
vault writes: `readOnlySatellite` remains a hard denial, and `allowWritesToVault: false` is honored
through the normal permission owner and canonical write guards. The IDs are expected-value
assertions, not permission. Run it only under the existing native operator's authorized setup intent:

```sh
# TEST: stage the one exact encrypted synthetic RAW seed through the normal owner.
/opt/yggdrasil/bws-deploy-runtime/bin/python -m app.ops.native_operations_acceptance_runner prepare-fixture test NATIVE_OPERATION_UUID --binding-id EXISTING_SYNTHETIC_BINDING --principal-id EXISTING_OPERATOR_ROLE --instance-id EXISTING_INSTANCE --confirm-synthetic-setup --stage-raw
# After the RAW owner's real eligibility gate passes, prepare the remaining fixture.
/opt/yggdrasil/bws-deploy-runtime/bin/python -m app.ops.native_operations_acceptance_runner prepare-fixture test NATIVE_OPERATION_UUID --binding-id EXISTING_SYNTHETIC_BINDING --principal-id EXISTING_OPERATOR_ROLE --instance-id EXISTING_INSTANCE --confirm-synthetic-setup
# DEV has no RAW staging requirement.
/opt/yggdrasil/bws-deploy-runtime/bin/python -m app.ops.native_operations_acceptance_runner prepare-fixture dev DEV_NATIVE_OPERATION_UUID --binding-id EXISTING_DEV_SYNTHETIC_BINDING --principal-id EXISTING_DEV_OPERATOR_ROLE --instance-id EXISTING_DEV_INSTANCE --confirm-synthetic-setup
```

Native resolves the original committed full operation/request/PG acceptance and actual immutable
candidate, image and baked resources before invoking `app.ops.native_operations_fixture` inside
that API container. TEST staging requires existing active consent for
`native-operations-acceptance.v1:OPERATION_UUID`, issued by that principal and bound to the same
instance/binding, plus its configured raw key, fixed restore reader, retention greater than seven
days and a qualified channel archive volume. Staging uses the normal encrypted RAW insert and
its actual ingestion time. It returns `convergence_pending`, the original receipt and
`eligible_after` / `retention_expires_at`; it does **not** report the fixture ready. The normal
archive decision requires age **strictly greater than seven days** and within retention. A fresh
seed therefore requires real elapsed time before the second command can succeed. No clock,
ingestion timestamp or retention policy is changed by preparation. Native owners remain
responsible if background archival, retention or revoked consent makes that substrate ineligible.

The same original native operation and actual immutable source/image/resources must remain
qualified across that maturation window. Staging also retains the existing principal-record
identity and binding authority; changed operation, running candidate, principal or binding
authority refuses before the later preparation effects. Original receipts are never rebased onto
a successor candidate. This operational prerequisite does not authorize pausing the post-merge
controller, pinning a channel or changing normal deployment policy. If the original cannot remain
qualified, #5340 and its runtime owner retain that unresolved acceptance prerequisite. Preparation
does not inventory older RAW evidence or claim that none exists.

The second command creates the exact canonical source seeds at their fixed paths (including the
configured capture target), creates today's canonical briefing once when enabled, records the fixed
profile declaration and remembers the registry restore target through the ordinary picker owner. Existing
notes, foreign declarations, links and partially prepared state refuse rather than being healed
or overwritten. Setup intent, source/GOV receipts and known partial or UNKNOWN effects stay in the
existing instance `operation-receipts.json`, under fixed preparation and RAW-stage request IDs.
Repeating a completed call reads its original receipt; an uncertain call cannot repeat effects.
A changed operation, binding or selection cannot reset these records. Setup has its own explicit
effects and consumes no journey slots. After successful preparation, hand the **same original
native operation ID and its setup receipts** to the unchanged TEST then DEV runner commands above.
The runner and API admission still only qualify existing state; they never invoke setup.
Source tests and source delivery of this path do not establish installation, live fixture
preparation, 21 TEST / 7 DEV PASS, or owner-doc State promotion on #5340/#5329.

The existing instance registry must already contain one initialized, isolated binding whose
`native-operations-acceptance.v1` extension declares only its native `operation_id`. This declaration
is fixture data; it grants no authority. The configured native local-operator principal, instance,
binding, restore/rollback/lock state and exact known synthetic Markdown seeds must already qualify.
`app/api/native_operations_acceptance.py::source_templates` defines those stable UUIDs and seeds;
the existing configured capture path is used. There may be no extra human notes, links or symlinked
sources. TEST also needs its known encrypted raw fixture, active consent bound to the same existing
principal/instance/binding, retention policy, qualified archive volume and fixed restore reader/key.
The native registry must retain the selected vault as its last-active restore target. With briefing
enabled, today's canonical derived briefing must already exist: its owner validates the structured
content and body, and admission retains its original hash. This exact passive-navigation artifact
adds no source effect or permission; unrelated Markdown remains unqualified.
The existing layout owner must also resolve a valid configuration note inside that vault; admission
hash-binds only that selected layout note rather than permitting other Markdown in its directory.
The common native guard rechecks these exact passive path identities and bytes before effects and
native observations. The first freeze also rejects intervening file or link inventory changes.
The native registry owner freezes a fingerprint of the complete canonical document, excluding
only its validated `bindingEffectLeases` mechanical slot. Ordinary principal/ownership-fenced
read leases advance that slot without changing authority. Every other field and unknown extension
remains bound; noncanonical document bytes and malformed lease state refuse qualification.
While the fixed private qualification exists, the native registry lock checks the predecessor
before normal recovery or lease serialization can heal or normalize that drift; ordinary Product
instances retain their existing behavior. An unfinished registry transaction requires its separate
native recovery owner and cannot be repaired by the acceptance runner.
The original whole-file hash is retained as evidence and is never rebased. Principal bytes remain
fully frozen, and the existing real lease owner still refuses physical/registry divergence before
source effects. This fact projection grants no read or write permission.
An unavailable archive environment blocks qualification; it is not an unsupported operation family.
Neither the producer nor the runner initializes a vault, provisions a principal, grants consent,
changes configuration or repairs projections.
Selected-source Store, vector and relation observations are read through the existing
`app.index.doctor.inspect_source_projections` diagnostic service, with the same explicit binding
on all PostgreSQL providers. Missing or divergent projections remain visible, and provider failures
propagate rather than becoming a healthy or empty result. The independent configured-backend
doctor still runs uncached; neither read path initializes, embeds or repairs data.

The empty-body authenticated admission endpoint derives versions from the existing native owners
under their normal selection/GOV/read windows. It freezes the selection, source/configuration
hashes and exact intents. The actual owner boundary rechecks them and durably reserves at most
15 TEST source effects (capture, update, move, rename, two-item batches, conflict/concurrency and
lost-ack fixtures, archive and restore), or one DEV update, in the existing operation journal.
Admission only narrows existing native authority. Caller manifests, `approved`, forged headers,
pilot grants and a fresh selection cannot enlarge or replenish it. UNKNOWN or consumed slots stay
consumed; rerunning a retained invocation reads original evidence without replay or reissuing it.

The complete TEST inventory is `native_admission`, `sdk_profiles`, `qualified_families`,
`operation_receipt_parity`, `browser_discovery`, `browser_selected_preflight`,
`browser_confirmation_progress`, `browser_cancel`, `browser_receipt_recovery`, `browser_conflict`,
`authority_refusals`, `hostile_collision_cas`, `concurrent_refusal`, `partial_batch`,
`dropped_acknowledgement`, `client_restart`, `backend_wsp_restart`, `projection_lag`, `native_doctor`,
`native_invariants`, and `source_store_index_links`. The official SDK uses stdio, the exact v1 five
tools and explicit v2 runtime-derived schemas. Qualified reads and writes require successful native
receipts; only genuinely unsupported/uninstalled families use typed `not_supported`.
The TEST run waits for a real old selection to expire before freezing its fresh effect selection;
its fixed total budget is one hour. It does not alter native clocks or selection TTLs.

The seven-scenario DEV smoke is `native_admission`, `sdk_profiles`, `qualified_reads`,
`dev_operation_receipt`, `native_doctor`, `native_invariants`, and `source_store_index_links`.
It revalidates the original complete TEST receipt **and its artifacts**, requires the same
SHA/image/resource/producer/sidecar identity, and admits one synthetic update plus receipt reads.
Doctor, invariant and source/Store/index/link probes are independent, read-only observations;
the real doctor diagnoses the configured index backend. Its optional legacy PostgreSQL coverage
scan over the compatibility binding is separate from this runner's actual selected-binding
source/Store/index/link coverage, which remains required and is reported independently.
committed source effects never imply projection convergence. Lag or any missing, blocked, failed,
skipped, xfailed or excluded required scenario prevents aggregate PASS.

Backend/WSP restart remains a separate native authority. The runner never dispatches it. Its
fixed successor identity is derived from the original operation UUID and the profile's
`backend-wsp-restart` namespace; that identity is a correlation fact, never permission. Only an
already committed same-candidate native successor, retained original native receipt, actual API
replacement, changed WSP epoch, invalid old carrier and unchanged original receipts can satisfy
the read-only restart observation. Otherwise that required scenario stays explicitly blocked.

Original observations, private action traces and receipt hashes live outside the vault under
`/var/lib/yggdrasil/bws-deploy/operations-acceptance-results`; files are owner-only and carriers
remain in client memory. The producer emits `yggdrasil-autonomous-operations-acceptance.v1` only
for a complete bound inventory. Canonical temporary Product fixtures prove guards and orchestration
before merge and are labeled `PREMERGE_PASS`, never deployed `PASS`. Blocking browser CI executes
the exact served journey and substantive human/agent authority-and-recovery targets with a
zero-skip JUnit inventory. Automation delivery in #6479 leaves the real qualified TEST/short DEV
run, all remaining #5340/#5329 criteria and their single post-acceptance owner-doc/State promotion
pending on those existing contracts.

The served proof includes native observation latency beyond the UI's receipt-poll interval.
An original, same-context non-applied terminal refusal can precede journal reservation and have
no durable receipt. It remains inspectable after same-reference 404 reads; a newer returned
receipt or UNKNOWN outcome wins, and changed-scope responses are ignored. A failed read keeps
its unavailable/UNKNOWN state alongside any already observed refusal. A missing original reply
plus a missing receipt remains UNKNOWN and never permits replay. Separate browser regressions
exercise these states with real native CAS, receipt stores and served controls.

Browser failures preserve private original action/response JSON before cleanup without masking
the primary error. These originals stay outside the vault with owner-only protections; headers,
cookies, raw carriers and HAR are excluded. This public repository's CI artifacts contain JUnit
and finite native/visible-status summaries plus original hashes only, without request bodies,
identities, paths or native receipt envelopes. A public summary is not complete original evidence
and cannot qualify deployed acceptance.

Use `agent:needs-human` / `action:human-acceptance` only for a **human acceptance exception** that
names the observable choice or observation, why it cannot be automated, the owner, and an exact
`unblocks_when`. Put these facts in the self-sufficient **Issue body**, which readiness callers
receive; the existing blocker receipt links that contract and records its current action. For a
legacy comment-only exception, read the latest receipt and repair the body before lifecycle
reconciliation. Missing body facts do not disprove or revoke a genuine human hold. No separate
approval ceremony is required. Taste, accessibility experience or a reserved product choice may need a human;
running a browser, listening for an audio response, missing automation and missing environment are
not sufficient reasons by themselves. Route genuinely missing authorization/access through their
existing human action subtype. Resolve technical work first and retain the remaining exact choice.

Keep the four facts together beside the current unresolved condition in the existing Scope,
Constraints, AC or acceptance-path text. Completed/historical decisions and quoted examples remain
context; they cannot justify a new current technical hold. A current human choice also cannot exempt
an unrelated generic operator-UAT execution requirement. Ordinary inline Markdown formatting must
preserve the requirement's meaning. All Builder eligibility consumers use the canonical classifier;
the retained-source importer alone leaves candidate-file availability to its independently collected
source-owner/document evidence, while ordinary CLI and Ready mutations retain strict file checks.

Close a parent only when **every scoped AC**, including required deployed acceptance and owner-doc
writeback, is satisfied under `docs/development/PARENT_ISSUE_CLOSURE.md`. Move future observation or
adoption to a separate follow-up only after that proof; moving an unmet AC out of the checklist
cannot manufacture completion. Promote current-state claims only from qualified live PASS.

#### Module boundary acceptance

The module boundary Builder entrypoint is `tests.operations.module_boundary_acceptance`.
Run it on a qualified native Linux host from a clean checkout of the exact
deployed commit. The existing native channel owner must qualify the running
TEST and DEV processes, image, resources, sidecar and original PG receipts.
Both channels must identify the same immutable candidate. Each must already
have an admitted synthetic binding and a committed, settled edit receipt from
its original operations journey. A separately authorized native restart is
read through the existing retained-operation owner, which checks the original
receipt, committed successor and actual replacement process on the same
candidate. The entrypoint never prepares or renews that admission, performs a
live source mutation, or repeats an uncertain operation.

```sh
python3 -m tests.operations.module_boundary_acceptance \
  --transport split \
  --test-operation TEST_NATIVE_OPERATION_UUID --dev-operation DEV_NATIVE_OPERATION_UUID \
  --output "$HOME/Library/Application Support/AgenticPKM/operations-acceptance-results/PRIVATE_NEW_RESULT"
```

For the TARS split placement, run the command on the operator workstation with
the existing TARS SSH profile, from a clean checkout of the exact candidate
qualified on both channels. The output
directory must already exist, be owned by the operator and have mode 0700.
The fixed `ygg-test` and `ygg-dev` SSH routes use strict host key checking,
disable forwarding and execute the existing native readers on their owning
guests. The installed root-owned native reader first qualifies the original
committed operation and running candidate, including the installed producer
bytes. Only then does it materialize the authorized Git tree in private
temporary storage. The deployed checkout is never changed. The coordinator
accepts only authenticated responses for its run, candidate and channel.
Each guest opens its own loopback Product client. Both original operations
and their matching candidate must qualify before the isolated run, which
executes on TEST using its local Docker and host lease. Both channels are
qualified again after the observations. The caller needs existing native
operator authority; no additional SSH or sudo permissions are granted.
For a qualified single host with both channel configurations, omit
`--transport split` and use the native Linux Python and result directory to
retain the local route.

The output must be a new file in an existing owner-only directory outside the
vault. The command prints only the status and receipt hash. It rechecks the
native synthetic fixture, scope, source, projection and original receipt before
opening a Product session. It reads both source roles through their selected
context and checks the retained receipt. TEST and DEV are observed separately.

The existing native profile admits one binding per context. The owner approved
a separate isolated synthetic run for the two-binding and failure journeys.
The entrypoint verifies the local image against the deployed SHA and digest,
materializes the required test resources from verified Git blobs, and checks
the baked image resources before and after executing the real Product contracts.
The disposable container has no network, a read-only root and source mount,
and temporary storage only. It cannot grant live authority. Its exact identity
and isolation are checked before start and its owned container is removed after
execution. No image is pulled and no shared service is stopped or changed.
The seven isolated cases are selected by exact node ID. The temporary working
directory and fixed candidate import path also apply to native binding child
processes; the image must declare no volumes.

The isolated inventory covers independent scoped reads, freshness after a
synthetic change, interrupted rebind without a duplicate effect, retained
metadata and receipts, host refusal before archive movement, and disabled
Builder tooling. A complete isolated result is bound to the same SHA, tree
and image as the qualified channels. It cannot establish deployed channel
identity or a deployed failure-path result on its own. The private receipt
records the distinct evidence sources, per-case timings and remaining
deployed-only gaps. Missing, skipped, failed or mismatched evidence prevents
PASS. Only publish redacted status and candidate identity.

If an operation or container start is uncertain, do not replay the source
operation. Use the original native recovery owner and receipts. Container
cleanup is limited to the exact owned disposable container. If ownership
cannot be established, retain the blocker for the native operator to inspect.
The split command writes an owner-only progress file alongside the requested
output. After an interruption at a completed boundary, repeat the same command
with `--resume`. It requalifies both native operations and re-observes completed
channels through their authenticated routes. Resume starts a new correlated
run and repeats the isolated synthetic cases; stored progress cannot supply
evidence. An in-flight step or changed candidate refuses resume and requires
native reconciliation; do not delete the
progress file to retry an uncertain step. Keep both files private. No
user-supplied observation files are accepted.

#### Per-host disposable Product acceptance

For the separately authorized per-host profile, use a clean checkout of the
exact candidate running on both guests. On the operator workstation, with the
existing TARS SSH profile and native operator authority:

```sh
python3 -m tests.operations.module_boundary_hosts \
  --test-operation TEST_NATIVE_OPERATION_UUID --dev-operation DEV_NATIVE_OPERATION_UUID \
  --output "$HOME/Library/Application Support/AgenticPKM/operations-acceptance-results/PRIVATE_NEW_RESULT"
```

The existing output directory must be owned by the operator with mode 0700;
the result and adjacent progress file are private. The command qualifies the
original committed full operations and their PG receipts, actual API and
companion processes, gateway, sidecar, image, Git resources and installed
producers on both guests. The installed Dockerfile and Compose bytes are
qualified separately against their pinned Git provenance and root ownership.
Every other installed producer must match the candidate. A different launch
file, candidate, process or incomplete receipt refuses acceptance.

Each host runs the actual Product read and edit journey in its own fresh
networkless, read-only container using the same qualified image and verified
candidate snapshot. Each journey has its own synthetic instance, source,
projection and retrieved receipt. The seven exact isolated TEST cases remain
required. Direct service observations before and after the disposable work
prove process and channel identity; the synthetic results prove only the
disposable Product behavior. No shared vault, binding setup, deployment or
production data is involved. The private receipt binds the two sources of
evidence and records timings. Publish only redacted status and candidate
identity.

The runner removes only its owned disposable containers and temporary
snapshots. An interrupted or uncertain step leaves the private progress file
as a recovery fence. Use the same command with `--resume` only at a completed
boundary; it starts a fresh correlated run and requalifies both guests. An
in-flight step refuses resume and requires native reconciliation. Do not delete
the progress file or replay an uncertain operation.

## Dual Validation Model

The repo uses two complementary validation tracks and they must not be collapsed into one gate.

- Baseline verification protects the currently locked runtime baseline described in `docs/STATUS.md`.
- Human-need acceptance protects the intended product behavior described in `docs/HUMAN-FLOWS.md` and elaborated in `docs/plans/SCENARIO_ACCEPTANCE_MATRIX.md`.

Interpretation rule:
- baseline tests ask "does the current implementation still do what the active baseline claims?"
- human-need tests ask "does the system satisfy the human situation it is meant to support?"

Gate rule:
- baseline verification is blocking when it covers active baseline contracts
- human-need acceptance may begin as non-blocking system-level TDD when the current implementation does not yet fully satisfy the scenario
- a human-need scenario only becomes a blocking release or smoke gate when the baseline/status docs explicitly claim that capability as part of the active runtime

This distinction is intentional. It prevents the current architecture from becoming the accidental product definition while also preventing target-state scenarios from creating misleading smoke failures before the implementation is ready.

### Human-Need Acceptance Track

Human-need acceptance scenarios should be written from the user-facing contract first, not from the current runtime decomposition.
Their technical execution follows `Automated Technical Acceptance`; `human_uat` names the intended
human outcome, not a manual execution requirement.

They should:
- derive from `docs/HUMAN-FLOWS.md` first and `docs/plans/SCENARIO_ACCEPTANCE_MATRIX.md` second
- express observable user outcomes rather than internal component choreography
- operate as system-level TDD for the future product shape
- be classified explicitly as `baseline`, `partial`, or `future` posture in planning/docs before they are promoted into blocking gates

Suggested posture markers:
- `@pytest.mark.human_uat` for human-need scenario tests
- `@pytest.mark.release_uat` for blocking release-grade UAT on capabilities already claimed by the active baseline

Expected CI posture:
- `pr-smoke` protects baseline verification only
- nightly/on-demand jobs may run broader `human_uat` scenarios even when some are expected to remain non-blocking
- release gates may include only the subset of human-need scenarios that the active baseline explicitly claims to support

### Change-to-test mapping

| Change type | Minimum required coverage |
| --- | --- |
| Pure business logic / parser / helper | unit + nearby contract tests |
| Event schema, outbox, promotion, watcher policy | unit + contract + targeted integration/e2e |
| Store/backend/runtime queue changes | unit + pg/integration + system/e2e |
| Operator flow, watcher automation, panel/promotion UX, local test bootstrap path | system/e2e + UAT harness |
| Retrieval/ASK behavior | unit + e2e + opt-in eval when relevance/quality changes materially |

## Bootstrap As A Verification Contract

The local test bootstrap path is a first-class testable contract. It should not be treated as informal setup glue.

For bootstrap-sensitive capabilities, define all four of the following:
- design / intent
- implementation slices
- verification path
- acceptance path

Bootstrap-specific rule:
- a local bootstrap capability is not done when the stack can sometimes be started manually
- it is done when the supported clean-state path is explicit, repeatable, verified, and acceptable as a repo-supported operator/developer workflow

Current canonical local bootstrap path:
1. reset runtime state
2. initialize a clean test vault
3. seed the UAT notes
4. start the local stack
5. verify health/status
6. run scripted UAT

The canonical command wrapper for that path is `make test-bootstrap`.

See `docs/LOCAL_TEST_BOOTSTRAP/` for the complete specification and verification contract for each step.

## Evaluation Stack (Registry Watcher / Panel / Promotion)
Delivery receipt: Quality Wave phases A-F landed across PRs #197, #198, #199, #200, #201, #202, and #210; this section is the lasting validation contract for the shipped stack.
- **A. Contract tests** — assert watcher→panel→promotion event envelopes and payload invariants; run via `pytest -q tests/e2e/test_watcher_registry_e2e.py -m "not pg"` (exact command may move to `tests/fitness`).
- **B. Golden vault** — seeded vault + snapshots under `docs/examples/vault_test_seed/`; deterministic diff harness to prove no unintended note mutations.
- **C. Metamorphic runs** — vary `WATCHER_AUTO_EXEC`, `WATCHER_SCOPE_GLOB`, `WATCHER_TICK_SLEEP_SECONDS`, and `--max-ticks`; expect identical receipts/intents where applicable.
- **D. Cold rebuild** — start from empty Store + existing mirrors; prove ingest + panel/promotion chain reconstructs counters/events without dupes.
- **E. Fitness gates** — status/outbox counters checked post-run (`panel_runs`, `promote.intent.created/done`) with idempotence (no duplicate intents on rerun) enforced in CI (`app/fitness/*`, `ops/quality/baselines.yaml`).
- **F. Scripted UAT** — CLI harness for registry watcher + promotion consumer + status assertions; runs on memory backend and real vaults with the golden seed pack.

### UAT contract

The scripted UAT harness should behave like a release candidate check, not just a demo command. At minimum it must assert:

- at least one `promote.intent.created` is emitted from the seeded vault pack
- at least one promotion is applied without watcher/promotion errors
- policy-gated notes remain skipped
- the seeded evergreen note reaches the expected frontmatter state
- a second run over the same snapshot produces no new watcher/panel/promotion side effects
- the harness emits a machine-readable report for CI/UAT automation

### Local test bootstrap contract

This bootstrap contract should be treated as a stabilization and release gate for the local `test` environment. If the repo claims a supported local verification path, the bootstrap path itself must remain observable, resettable, and reproducible.

The repo-supported local test bootstrap path is:

```bash
make test-bootstrap
```

Regression protection for that path must cover:
- clean-state vault layout bootstrap without undocumented folder hints
- seeded UAT notes being inside the startup ingest contract
- scripted UAT running against the real vault root with an explicit scoped folder, not by treating `<vault>/Test` as a standalone vault
- reset clearing watcher pause/state artifacts that would make the next startup appear healthy while the watcher is paused
- shell-local bootstrap resilience when `DEBUG` is exported with a non-boolean value

## CI And Fitness Gates

- GitHub Actions workflows are the enforced CI surface for lint, tests, and fitness gating.
- The fitness gate contract is:
  - `python -m app.fitness.report` emits `CI SUMMARY ...` lines
  - CI fails whenever `GATES.ok != true`

## CI Roles

The CI surface should stay small and explicit. The intended steady-state roles are:

| Workflow role | Purpose | Expected posture |
| --- | --- | --- |
| `pr-smoke` | Fast merge blocker: lint, settings validation, `not pg` smoke, architecture/contract checks, deterministic Quality Wave UAT harness, fitness summary parsing | required on PRs |
| `integration-nightly` | Full non-PG/alpha-excluded CI suite in four parallel groups, explicit deterministic Quality Wave acceptance harness, bounded PG contracts, offline Chromium journeys, runtime contract regressions, fitness gates | nightly / scheduled |
| `release-uat` | Quality Wave gate (UAT harness + golden vault + full QW suite), fitness gates | release/UAT gate (tags + manual) |

Human-need acceptance scenarios should map onto those roles explicitly instead of silently riding along with smoke:
- use `pr-smoke` only for active baseline behavior
- use `integration-nightly` or a dedicated non-blocking acceptance job for broader human-need scenarios that are still driving implementation
- move a scenario into `release-uat` only after the baseline/status docs say the capability is part of the supported runtime

Older overlapping workflows may still exist while the surface is being consolidated, but new coverage should map to these roles instead of adding more partial gates.

Current implementation:
- `.github/workflows/ci-smoke.yaml` — PR smoke for pull-request creation, reopening, code/integration updates (`synchronize`), and base-ref retargets represented by `edited`, with explicit system dependency parity (`ffmpeg`, `ripgrep`), required `ruff check app tests` and `settings-validate` checks, split baseline pytest and deterministic Quality Wave UAT harness steps, and path-based skipping of the heavy pytest slices for docs-only PRs that do not touch code, tests, scripts, workflow, Docker, dependency, or Makefile surfaces. Pure PR title/body metadata edits keep the workflow jobs skipped and are checked by `.github/workflows/issue-pr-governance.yml`.
- `.github/workflows/integration-nightly.yaml` — full suite nightly at 02:00 UTC, explicit deterministic acceptance harness coverage via `tests/quality_wave/test_uat_harness.py`, first bounded PG contracts lane (`tests/int/test_pg_backend.py`, `tests/api/test_status_store_pg.py`, `tests/indexer/test_outbox_roundtrip_pg.py`), runtime contract regressions, and fitness gates.
  The separate `offline-browser` job runs Chromium against local fixtures, including the full
  operations workspace and overlay focus checks. Any browser skip fails the job. Live gateway
  journeys require their own environment and remain opt-in.
  Its full-suite producer checks out complete Git history for provenance and promotion/review
  fixtures, installs the standalone Mimer MCP sidecar requirements separately from the core
  Product dependencies, and excludes only the explicitly qualified `eval` marker from the default
  memory lane; the ten deterministic SV/EN checks remain in that lane and the two live checks stay
  opt-in.
- `.github/workflows/post-merge-heavy-tests.yml` — records the verdict for the heavy targets `scripts/select_pr_tests.py` defers from `Unit tests (not pg)` (today `tests/deploy`, unless the PR changes a file it reads directly). The repository controller runs them on the ygg `dev` VM after the candidate's native dev deployment and promotes the exact candidate to test only on a pass; red candidates are held without replay while later builds proceed (#6227). The host controller dispatches the verdict, recorded as the `post-merge-heavy-tests/ygg` commit status. An hourly watchdog runs a GitHub-hosted fallback and goes red when no verdict arrives within 6 hours. A red run opens or updates one `type:bug` + `prio:high` alert Issue, and the next green verdict closes it. It is not a required PR check. This repository support does not activate the host controller or accept a live channel; those gates remain #6170/#3347. See `docs/development/TEST_STRATEGY_HOT_PATH.md :: Post-merge heavy tests`.
- `.github/workflows/release-uat.yaml` — UAT harness + golden vault + full QW suite + fitness gates; triggered on version tags and manual dispatch.

Post-merge image admission is implemented by `.github/workflows/postmerge-dev-test.yml`; the existing
private host controller performs native same-digest `dev` → `test` deployment and its health/version,
fleet and UI smoke checks. The product PG selectors run once per main build, in the `Product PG acceptance`
job of `App Image Build`, inside the exact pushed image; no build is admitted without that pass (#6806).
Automatic native operations repeat only the small channel selection of `app.ops.pg_acceptance` before
their committed receipt. The Builder System PG selectors run in
`.github/workflows/postmerge-builderops-pg.yml` (#6813). All use the 120-second thread watchdog. Hosts
whose supervisor still runs an older profile keep the longer in-deploy run. Every selector must execute and every selected test must pass; required
skips, missing tests, xfails, failures, timeout or unavailable isolation refuse acceptance. Future
tests within the retained selectors are included automatically; the observed count is not a gate.
Each operation/channel uses its own disposable pgvector server, and each shard its own database and
scratch vault. Exact-SHA
readonly test/UAT/document resources accompany the admitted image; application imports use the
image's checked baked code. Tests receive no channel credentials, persistent DSN/vault, host or
Docker socket, or external network route. Profile/result identity persists in the existing native
journal and controller checkpoint, so smoke-only recovery cannot advance a candidate.
Actions admission alone does not prove deployment or functional testing, and deterministic runner
tests do not establish live equivalent coverage.

Channel-ref proof (#6226) lives in `tests/deploy/test_postmerge_dev_test.py`, including
`test_channel_refs_advance_only_on_green_verdicts` and `test_dev_hold_pins_ref_and_records_candidates`.
Its transport doubles exercise the real controller, dispatch argv, trusted-main CLI, source/image
loader and exact green artifact consumer. The matrix includes absent refs, non-force refusal,
foreign/stale inputs, hold activation and read failures, reordered or cancelled Actions requests,
retained successful attempts and recovery by rerunning the same workflow after a partial ref write.
Test eligibility depends on the exact dev-green artifact, never Actions dispatch order. This proof
does not move live refs; the [deployment owner](deployment/DEPLOYMENT_AND_ENVIRONMENTS.md#ci-deployment-automation-posture-1)
owns hold and recovery procedure and the existing activation gates.

Production promotion proof (#6228) lives in
`tests/release_channels/test_stable_promotion_from_test.py`. It exercises the real green-ref
producer, signed STARTUP receipt/report validator, immutable Git reader and native pre-secret
admission, substituting only external transports. Refusal cases cover stale or mismatched C/D/S/M,
approval/narrative changes, protection or API denial, foreign PRs, invalid local merge objects,
signed source/receipt substitution and changed frontiers. Actual shell/Make and native CLI tests
cover argument forwarding and refusal; the deploy harness also proves previous-good immutable
rollback remains available under its separate contract. These fixtures establish repository
behavior, not a live functional PASS, production promotion or parent #6207 red-to-green acceptance.
[FAST_PR_TO_DEV_TEST_AUTOMATION](plans/FAST_PR_TO_DEV_TEST_AUTOMATION.md) sequences live activation,
functional/isolated-PG coverage handoff and ten-candidate measurement under #5675. The PG PR job is
retired after actual equivalent dev/test execution passes; non-PG PR checks and the bounded nightly
lane remain. Measurement follows activation without gating candidates. This handoff does not resolve
the separate PG nightly policy decision or authorize production promotion.

Dedicated PR workflows are path-scoped to the subsystem they validate: PanelAgent live-LLM E2E runs only for panel/promotion/LLM changes, Companion UI browser runtime only for Companion UI/API/web changes, app-image validation only for image inputs, and import-linter only when the import graph or its contract changes. Generic PR pytest excludes opt-in live/provider/browser/UAT/eval markers.

### Fixed disposable Product web qualification

`app.ops.postgres_deploy_linux qualify-web <dev|test> <committed-operation-uuid>` runs the
fixed `native-web-pilots.v1` envelope separately from the PG acceptance profile. It requires the exact
committed native journal/request, admitted SHA/digest and read-only Git resource tree. It does
not change the mandatory PG profile, deployment receipt, controller advancement or channel health.
Missing pilot wrappers are a technical refusal, so the native envelope can be delivered before
the Deep Review (#5958) and Daily Briefing (#5959) wrappers.

The candidate runs its baked Product API and Companion UI with an operation-owned pgvector
database, vault and synthetic configuration. The API child performs canonical vault/source
bootstrap and fills its own memory review queue before normal startup. It then registers that vault
with disposable instance state through the production registry, principal and rebind producers;
otherwise no served page receives write permission and every capture is refused. The Product's own
outbox worker then starts on that registration, because operator health requires it. The fixed child
`app.api.native_web_qualification` composes the real API queue and normal capture formatter with
the lower-layer fixture and acknowledgement observer; `app.ops` never imports interaction routes.
A private loopback CalDAV service supplies real REPORT responses to the selected reader.
Fixed read-only snapshots contain
the already-installed native Playwright 1.63.0/Chromium 1243 and the selected Piper sv-SE/Kokoro
en-US assets; cache/audio and other mutable data stay disposable. There are no channel credentials,
persistent channel mounts, host/Docker sockets, arbitrary commands or selectable test profiles.
The candidate therefore has no model access, and full operator health cannot pass inside it. By owner
decision (2027-01-01) Deep Review's `native_admission` excuses exactly `llm_access`, `llm_task_routes`
and `embedding_index`, the last only when its reason is the missing model configuration. Every other
required check, the database and the worker must be healthy, and the proof names each excused check in
`health.without_model_access`. A PASS here is therefore no evidence of model access or index health;
channel acceptance still requires full health.
The Product image has no browser OS libraries. The runner resolves them with `ldd` from the host's
installed browser, adds the NSS modules it opens by name, and binds them as hash-checked read-only
assets for the pilot/browser process only; libc and the compiler runtime stay the image's own. An
unresolved library refuses before the candidate starts. The UI gets the deployed TEST UI's API and
capture time budgets, and the runtime sets both wrappers' opt-in variables itself.
Fresh web admission is retained on unknown cleanup or an interrupted/missing result, despite the
already-committed PG receipt. Only confirmed worker cleanup plus the same directory/owner inode,
held reconciliation flock and matching operation permit retirement; retries use that existing
recovery seam. Ordinary PG/Karakeep terminal-lock defaults remain unchanged.

Only the two named live wrappers execute. Each consumes the private `native-web-context.v1`
readback and calls `app.ops.native_web_runtime.before_effect(pilot, effect)` before a declared
browser effect. Native validates the original report schemas, exact run/source/image/resource and
fixture bindings, all original scenario proofs and required effect counts. Each retained original
trace must be a usable Playwright archive with actual fixed UI navigation; JUnit must contain the
complete original scenario inventory or the actual successful fixed pytest wrapper. Pytest owns
the latter artifact when the original helper does not write JUnit itself. No replacement success
report is generated. The original pilot reports currently admit feature PASS only on `test`.
Daily runs before Deep in the same operation. Start/end native observations use actual UI process,
health and baked program/assets; they do not navigate the root/workspace and trigger generation.
The original Daily preflight must observe its current-day target absent before its first admitted
normal API first-contact. Later first-contact, Daily navigation and Deep root requests may only
replay that acknowledged present note without changing bytes. `scheduled_replay()` calls the
fixed zero-write native hook in the actual API process; a missing note refuses before the normal
scheduled producer is called. Original first_contact2/navigation4 and all13+8 outcomes remain.

The version-bound writer keeps recovery copies beside a note it rewrites. Daily's source inventory
admits such a copy only when its location and generated name match a target that the API acknowledged
rewriting, and its bytes are that rewrite's recorded before or after version. Any other added,
changed or missing file still blocks.

The Product offers Resume only after two hours away. The pilot cannot wait that long, so Deep
Review simulates the absence. First the served page must save the place itself, when it shows the
note. Then `POST /__native_web_fixture/simulate-absence` makes that saved place three hours older in
the disposable store, once for each operation. It changes only the times, and it refuses if the
browser saved no place for that note. The Resume proof names the absence as simulated, with both
times, and is rejected without that statement. The request guards admit the page's
`/api/companion/note/opened` call for the note in the page's own address; it is a trace, not a
budgeted effect.

Native readbacks bind API process, image, resources, UI program, configuration and fixture
identities at start/before-effect/end. A consumed hook binds a declared mutable target version;
the actual normal request must still have those exact pre-write bytes. Only the normal guarded
acknowledgement, original receipt and exact permitted post-write bytes advance that version.
The original report acknowledgement must match the API observer's response hash. The original
Daily helper receives its pre-existing relative marker and creates current-day sources before
the native monthly decision append. Its all-vault inventory tracks the two declared Deep-owned
notes at their acknowledged versions; every other source retains its original hash. Daily source
degradation/restoration uses two fixed guarded writes to its own synthetic Moment, with all
Daily-owned source hashes required again at end. Each original degrade_source1/restore_source1
slot explicitly contains one fixed Moment CAS write and one normal same-day `regenerate_briefing`
CAS write. The latter preserves the default health guard and adds admitted source/note version
checks at the normal write seam, so a late internal CAS-token read cannot absorb an intervening
edit. Both actual receipts and exact pre/post hashes are retained; the final generated note must
match its healthy generation version. The actual observer advertises these two subcounts/paths
before reservation, with no new effect class or wrapper-side writer. Missing named Moment
degradation in the delivered Product reader cannot satisfy the original partial-source outcome.
A requested write alone cannot excuse drift.
The mandatory outer consumer independently validates complete hashes for every contact and
source/derived transition, anchors the first Moment prehash to the admitted seed, and permits
replays only at the healthy or degraded note versions. Matching original report/observer fields
cannot excuse missing hashes or a foreign/incomplete healthy-to-degraded-to-restored lineage.
These observations do not assert an idle freeze of a long-lived channel.

Unavailable assets/OS libraries/selected integrations, wrong ABI/platform, missing wrappers,
skips/xfails, incomplete scenarios, over-budget effects, unacknowledged drift, interrupted execution
or uncertain cleanup never produce a feature PASS. Correct the named prerequisite through its
existing owner, then retry the same admitted native operation; exact owned ID/generation readback
precedes cleanup and a fresh disposable generation. Real uncached synthesis, WAV decoding and
browser playback belong to the Daily wrapper. Unit/contract tests prove envelope and refusal
behavior only. The first all-scenario PASS is the 2027-01-02 TEST run recorded on #2443 and #3314; it
holds for that image only and does not establish a currently healthy deployment.

The separate fixed `native-journaling.v1` extension is invoked with
`app.ops.postgres_deploy_linux qualify-journaling test <committed-operation-uuid>`.
It does not add a third pilot to `native-web-pilots.v1`. It reuses the committed native
request/PG proof, SHA/digest, baked Product code, immutable Git resources and exact
operation/generation cleanup. No command, provider, selector, manifest, fixture or budget is
caller-selectable. Canonical vault initialization, commitment persistence, decision receipt
append and capture-candidate writeback supply all three current-day source families. The private
manifest is created inside the disposable image and consumed by the exact #5988 live wrapper.
The wrapper runs without deterministic-suite conftests: their mock provider/memory defaults are
not qualified Product evidence. Original Product calls and returns are observed, not replaced;
the fixed six-effect order binds two distinct sessions, primary/addendum candidates, one exact
synthetic checkbox write and one guarded receipt-bound canonical materialization. All ten original
scenarios, exact budgets, source hashes and accepted-primary preservation are mandatory.
Canonical settings compilation and runtime ingestion precede provider admission in the fresh
scratch runtime. Every original Product model call is reserved and observed at its real call
seam, with successful remote preflight/response and undegraded actual route. Draft cognition
provider failures or missing model calls refuse even if the original wrapper's degraded collation
remains useful. A source that the model answers with nothing to claim is a completed call; a draft
where no source yields anything refuses; preflight alone cannot attest model execution.

The existing protected `/etc/yggdrasil/model-access/runtime.env` four-key binding must select
an actual private IPv4 HTTPS Product executor with existing mTLS material. The file names the
certificates as the service containers see them (`/run/model-access/codex-client`); the runner reads
them from the host directory that Compose mounts there. Only finite private
certificate snapshots enter the image. The candidate retains its configured endpoint/model/TLS
identity; a native-owned bounded ciphertext relay on an operation-local loopback /32 connects
only that same executor. The candidate remains network-none, with no socket mount or general
egress. Missing references, unsupported endpoints, provider unavailability, transport limits,
skips, incomplete effects or drift refuse; there is no mock, host Product overlay or fallback.
The loopback alias uses an open descriptor of the exact owned Docker namespace inode, not a
recyclable PID pathname. Relay worker exit is part of cleanup; container absence cannot confirm
an unknown host relay exit.

The candidate writes its report, JUnit and review outbox to one operation-owned host directory, its
only writable mount, because Docker cannot copy a file out of a tmpfs.
Private report/JUnit retention is complete-before-rename under `native-journaling-results/`,
outside the disposable vault. Separate terminal evidence binds operation, SHA/digest, generation,
fixture/actor, exact wrapper, report hashes, transport budget and cleanup readback. Partial
retention is non-PASS; unknown cleanup keeps channel admission, and foreign resources remain
untouched. Retry uses the same committed operation and existing inode/flock reconciliation before
a fresh generation. A deterministic mechanism test or refused receipt is not parent acceptance:
only an actual post-merge TEST all-PASS `conversational_journaling_execution.v1` receipt on #3347
permits delivered-capability owner-doc promotion and parent closure. PG, Daily/Deep, channel health
and production eligibility remain separate authorities.
The original guarded review outbox is also retained and hash-bound to the materialization receipt.
Terminal evidence is fsynced before atomic no-overwrite publication; a failed publication leaves
no consumable PASS file. A complete pre-rename owner-preparing proof recovers its exact generation,
while malformed pre-owner bytes can only be retired when no durable resource exists. Foreign
proofs remain preserved. Journaling refusals retain their own profile and cleanup attribution.
Relay uncertainty is durable: an operation/generation-bound private proof records the native
owner's Linux boot/PID/start-time identity before listener effects. Interrupted teardown or a
fresh runner preserves admission until the exact owner is proved departed; no PID is killed.
Deadline exhaustion refuses even if late container logs contain PASS. Terminal interruption
invalidates only its own published inode and syncs absence, with no fallible cleanup after the
publication acknowledgement.
The shared channel lock's existing `bws-owner` inode durably binds the fixed qualifier profile
before effects. Only that same profile can reconcile/retire it after confirmed cleanup; another
qualifier or generic deploy recovery cannot release unknown cleanup. Legacy empty owners are
adopted under the held inode/flock only after opposite-profile resource absence is proved.
Foreign/nonempty mismatched owners and replacement inodes remain untouched.

### Nightly deterministic acceptance harness

The deterministic Quality Wave acceptance harness belongs in `integration-nightly`, not `release-uat`.

Reason:
- it is a trusted recurring verification signal for the active memory-backed runtime posture
- it proves the CLI-first UAT contract continues to pass outside tag/manual release events
- it should run alongside the broader nightly `not pg and not alpha_llm and not eval` surface rather than only as a release gate

Current nightly harness target:
- `tests/quality_wave/test_uat_harness.py`

### First bounded PG verification lane

The first recurring Postgres lane is intentionally small and contract-focused. It exists to establish a credible recurring PG signal without broadening nightly into all PG coverage at once.

The required `integration-nightly / pg-contracts` step invokes
`python -m app.ops.pg_acceptance --ci --nightly`. Its complete bounded target inventory is
`app/ops/pg_acceptance.py::NIGHTLY_SELECTORS`; the original entry targets include:
- `tests/int/test_pg_backend.py`
- `tests/api/test_status_store_pg.py`
- `tests/indexer/test_outbox_roundtrip_pg.py`

Required service/env contract:
- GitHub Actions service container: `pgvector/pgvector:pg16`
- `POSTGRES_USER=app`
- `POSTGRES_PASSWORD=app`
- `POSTGRES_DB=app_test`
- `DATABASE_URL` or `DB_DSN` points at the target Postgres endpoint; the repo DB abstraction normalizes psycopg/SQLAlchemy forms
- `STORE_BACKEND=pg`
- schema prepared with `alembic upgrade head`

The shared `RequiredResults` guard requires every target to collect and every selected node to
pass, including setup and teardown. Imported fixture skips, missing or deselected targets, xfails,
collection errors and watchdog failures refuse the required invocation. The nightly log records
the required selector inventory and passed node IDs. Ordinary optional developer pytest keeps its
explicit environment skips. The separate native dev/test profile retains its existing `SELECTORS`
inventory and immutable disposable-resource contract.

First-green definition:
- every required selector collects and every selected node passes against the provisioned Postgres service in `integration-nightly`, with zero required skips, xfails or errors
- the deterministic acceptance harness step is green in the same nightly workflow run
- the existing memory-backed nightly suite and runtime contract regressions remain green

## Required baseline checks

- `ruff check app tests`
- `mypy app`
- the governing Issue's `Verify:` targets and focused tests for the affected subsystem
- `python -m app.cli settings-validate --json` when settings/runtime contracts are affected

The repo-wide non-PG suite is an escalation, not the default. Run it when the governing contract
names it or cross-system blast radius cannot be covered by focused subsystem tests:

- `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 scripts/run_with_host_lease.py --resource pytest-not-pg --execution-id <issue-or-pr>:<sha> --wait-seconds 900 -- pytest -p pytest_asyncio.plugin -p anyio.pytest_plugin -q -m "not pg"`

> **Plugin-load guard:** <!-- plugin-load-guard --> When `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` is set, flags provided by
> plugins are not available unless the plugin is also explicitly loaded with `-p <plugin_name>`.
> For example, to use `pytest-xdist` with autoload disabled:
> ```
> PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -p xdist.plugin -n auto ...
> ```
> Do not assume installing a plugin is sufficient — verify the flag resolves with an explicit
> `-p` load if autoload is disabled.

When that repo-wide escalation is required and must bypass workspace/global pytest configuration, prefer:
- `STORE_BACKEND=memory PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 scripts/run_with_host_lease.py --resource pytest-not-pg --execution-id <issue-or-pr>:<sha> --wait-seconds 900 -- pytest -p pytest_asyncio.plugin -p anyio.pytest_plugin -q -m "not pg" -c /dev/null`
- `make smoke` (parallel by default via `pytest-xdist`; override workers with `SMOKE_WORKERS=<n|auto>`, and include e2e lane with `SMOKE_E2E_WORKERS=<n>`)

Bare repo-wide pytest commands in older feature/spec evidence are descriptive shorthand only. Local
execution always routes the full non-PG or broad repo smoke suite through the repo-common host lease;
targeted file/directory suites do not require that lease.

## Concurrency Tests (docs-only)
These regression suites live in `docs/CONCURRENCY.md` and the new watcher/promotion/test libraries.

- **Event deduplication:** `tests/ops/test_watcher_auto_exec_idempotent.py` validates watcher dedup + policy gating plus the `skipped_dedup` signal.
- **Optimistic locking:** the same suite exercises note writes when `DEFAULT_WRITE_GUARD` is engaged to ensure stale writes bail out cleanly.
- **Action idempotency:** `tests/promotion/test_consumer_idempotency.py` uses `EventDedupStore` to prove duplicate `promote.intent.created` events are recorded but do not reapply maturity changes.
- **Settings gating:** `tests/settings/test_panel_actions_settings.py` and `tests/settings/test_watcher_settings.py` cover panel action catalog validation, precedence, and provenance (path/mtime/sha).

Example commands:
- `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/ops/test_watcher_auto_exec_idempotent.py -m "not pg"`
- `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/promotion/test_consumer_idempotency.py -m "not pg"`
- `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/settings/test_panel_actions_settings.py tests/settings/test_watcher_settings.py -m "not pg"`

## Hermetic test environment
- The test suite clears VAULT_ROOT and PANEL_ACTION_WIRING_PATH by default to prevent accidentally reading a user’s real vault (often iCloud-backed) which can block and hang tests.
- Tests that require vault wiring overrides must set VAULT_ROOT explicitly (use monkeypatch + temp vault containing System/Config/panel-action-wiring.yaml) or set PANEL_ACTION_WIRING_PATH explicitly.
- Non-PG cases reset the in-process memory object, vector and relation stores before and after each test. A prior case's corpus or embedding identity must not change API responses or mocked embedding/evaluation requests. This memory-only isolation never truncates database tables or selects a model route; intentional identity mismatches within a case still fail before embedding dispatch. `tests/ci/test_api_memory_store_isolation.py` runs the affected API and embedding cases after a synthetic prior occupant to guard this boundary.

## Focused commands
- TypeSafe acceptance marker publication uses synthetic temporary state to check
  overlapping consumers and refusal after interrupted or unsafe publication:
  `python3 scripts/run_with_host_lease.py --resource pytest-not-pg --execution-id <issue>:marker -- python3 -m pytest -q tests/architecture/test_executor_host_boundary.py`.
- Single test:
  - `pytest -q tests/agents/test_normalizer.py`
- Eval (opt-in):
  - `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q -m "eval"`
- Human-need acceptance (opt-in):
  - `RUN_HUMAN_UAT=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/e2e/test_human_need_uat.py -m "human_uat"`
- PanelAgent LLM E2E (opt-in, real LLM):
  - `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/e2e/test_panel_llm_e2e.py -m "panel_llm_e2e"`
- Registry watcher deterministic E2E:
  - `STORE_BACKEND=memory PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/e2e/test_watcher_registry_e2e.py -m "not pg"`
- Architecture guardrails:
  - `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/architecture/test_outer_inner_boundaries.py tests/architecture/test_obsidian_port_boundaries.py -m "not pg"`
- Panel wiring precedence:
  - `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/agents/panel_agent/test_panel_wiring.py -m "not pg"`

## Debugging hanging tests
- `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONFAULTHANDLER=1 python3 scripts/run_with_host_lease.py --resource pytest-not-pg --execution-id <issue-or-pr>:<sha>:debug --wait-seconds 900 -- pytest -p pytest_asyncio.plugin -p anyio.pytest_plugin -vv -m "not pg" --faulthandler-timeout 60`
- Note: the dump shows where the test is blocked (e.g. filesystem read / iCloud / background threads).

## Reality-MVP pipeline sanity
- Scenario: `tests/e2e/test_reality_mvp_pipeline.py` runs the canonical note → ingest/normalize/classify → store/outbox/index → hybrid search warm-load → `/api/ask` flow against `tests/fixtures/reality_mvp/demo_note.md` (see `docs/scenarios/REALITY_MVP.md`).
- Command: `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/e2e/test_reality_mvp_pipeline.py --maxfail=1`
- Fit: keeps the top of the pyramid honest while unit/contract/property tests cover the lower layers (ingest invariants, agent contracts, retrieval).

## Determinism
- Hashing-based embeddings in tests for stable semantics
- Fixed chunk sizes and overlap

## Quality And Guardrails In Validation

- Guardrails are part of the validation surface, not just runtime behavior.
- Current quality checks worth preserving in test/eval design:
  - forbidden-content filtering
  - source requirements
  - token budget enforcement
  - circuit-breaker behavior when it becomes runtime-wired
- Performance budgets currently tracked operationally:
  - retrieval p95 target
  - QA answer latency target
  - ASR wall-time target
- Use `docs/guardrails.md` for the runtime safety policy itself; this document owns how those expectations are validated.

<!-- SECTION:TESTING-MATRIX:BEGIN -->
## Test matrix
| Type | Focus | Command |
| --- | --- | --- |
| Unit | Pure functions (retrieval, guardrails) | `PYTHONPATH="$(pwd)" pytest tests/retrieval -q` |
| Smoke (local/CI) | CLI + pipelines without Postgres | `LLM_PROVIDER=mock PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 scripts/run_with_host_lease.py --resource pytest-not-pg --execution-id <issue-or-pr>:<sha>:smoke --wait-seconds 900 -- pytest -p pytest_asyncio.plugin -p anyio.pytest_plugin -q -m "not pg"` |
| Transcribe smoke | yt-dlp + ffmpeg + faster-whisper stubs | `pytest -q tests/test_transcribe_smoke.py -m "not pg"` |
| Hybrid search | End-to-end recall | `pytest -q tests/test_hybrid_search.py` |
| Reality-MVP e2e | Note → ingest → index → ASK sanity (memory backend) | `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/e2e/test_reality_mvp_pipeline.py --maxfail=1` |

## Selective runs & mocking
- Set `LLM_PROVIDER=mock` and `LLM_MOCK_RESPONSE='{"type":"note","trust":"own","tags":["topic/test"],"confidence":0.95}'` for deterministic answers (mirrors `.github/workflows/ci-smoke.yaml`).
- Mock ASR by patching `app.media.transcribe.WhisperModel`; see `tests/test_transcribe_smoke.py`.
<!-- SECTION:TESTING-MATRIX:END -->
