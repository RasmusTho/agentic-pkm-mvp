State: Accepted and enforced (blocking), owner-directed 2026-12-18 (issue #6846). Supersedes the withdrawn ADR-0013.
Doc role: Decision record (ADR)
Authority: Governs code import-dependency direction between `app.*` packages, the package registry that assigns each package its layer, and the baseline that records known violations. `docs/architecture/package_registry.json` is the machine source; `importlinter.ini` and the package table in `docs/CODE_INVENTORY.md` are generated projections of it.
Owner: Architecture (CES practice) with OEF fitness enforcement
Temporal class: Durable decision; supersede through a later ADR.
Source of truth: This ADR plus `docs/architecture/package_registry.json`.

# ADR-0071: Package registry and layer ratchet

**Date:** 2026-12-18
**Status:** Accepted and enforced (blocking). Supersedes ADR-0013, which the owner withdrew on 2026-12-18.

## Context

ADR-0013 projected the DESIGN_PRINCIPLES §3 layers onto `app.*` packages but machine-enforced only
one rule: nothing outside the interaction layer imports it. Its fuller layered rules were deferred,
and by 2026-12-17 the code had drifted well past them:

- 39 of 95 packages had no layer in ADR-0013's seed map, and `docs/CODE_INVENTORY.md` did not name
  38 of them.
- 69 of the 95 top-level `app.*` packages and modules formed one import cycle, and function-level
  imports, the usual cycle workaround, had grown from 13 % to 26 % of cross-package imports in
  81 days.

The owner withdrew ADR-0013 on 2026-12-18 because it no longer provided value, and asked for this
ratchet as the first step towards shrinking the system to something manageable.

## Decision

1. **One registry.** `docs/architecture/package_registry.json` lists every `app/*` package
   (`app/alembic` excepted) exactly once, with:
   - `layer`: `interaction`, `cognition`, `execution`, `memory`, `governance` or `foundation`;
   - `status`: the `docs/CODE_INVENTORY.md` vocabulary (`canonical`, `support`, `planned`,
     `deprecated`);
   - `owner`: an SBS boundary code, `builder-system` or `platform-ops`. The owner is a
     best-effort ownership label and may be corrected in the registry; it is not a demand for one
     package per boundary;
   - an optional `note`.

   A new package directory without an entry fails the test suite.
2. **Layer direction.**
   - The order is interaction > cognition > execution > memory > foundation, and governance is
     cross-cutting.
   - **Interaction is protected:** no other layer imports it.
   - **Forward-only:** memory does not import execution or cognition, and execution does not
     import cognition.
   - **Foundation is a leaf:** it imports only foundation.
   - Governance may import every layer except interaction, and every layer may import it.
3. **Direct imports only.** The layer contracts check direct imports (import-linter
   `allow_indirect_imports = True`), including function-level imports. Indirect paths through
   allowed edges are not violations.
4. **Ratchet.** The registry's `baseline` lists every direct import that broke a layer rule on
   2026-12-18, at module level. Each entry carries a tracking issue (`#6846` until a follow-up issue
   takes it over).
   - The generated contracts ignore exactly these imports. Any new violation fails the blocking
     import-linter job.
   - A baseline entry that no longer matches an import also fails the job, through import-linter's
     default unmatched-ignore alerting. The baseline therefore only shrinks.
   - Adding a baseline entry to make a new violation pass is not allowed.
5. **Generated projections.**
   - `python3 scripts/package_registry.py write` regenerates the marked block of `importlinter.ini`
     and the package table in `docs/CODE_INVENTORY.md`.
   - `check` reports drift.
   - `prune-baseline` removes entries for violations that have been fixed.
   - `tests/architecture/test_package_registry.py` and `tests/architecture/test_code_inventory.py`
     keep the registry, the generated files and the live import graph in agreement.

6. **Diagnostic cycle projections.** `python3 scripts/package_registry.py cycle-report` scans
   direct imports, including function-local imports, once. `package_graph` collapses registered
   packages and excludes imports within the same package; `module_graph` retains modules in
   registered packages; `all_app_module_graph` includes all scanned `app` modules, including
   top-level modules outside the registry. Each reports unique directed edges, cyclic strongly
   connected components, their members and shortest return paths with import locations. Multiple
   import sites do not add edges. The existing `unregistered_module_cycles` remains a filtered
   diagnostic and does not describe the largest full graph component.
   Compare with `python3 scripts/package_registry.py cycle-report --compare-revision <git-ref>`,
   or save the JSON output and pass it to `--compare-to <report.json>`. Comparisons list edge
   deltas separately from changes in cyclic component membership. Older v1 reports with
   `all_app_module_edges` can supply membership changes from those edges; when that field is
   absent the full graph comparison is unavailable. These measurements do not change layer
   enforcement or the baseline.

## Layer assignment

The first assignment keeps each package where the existing interaction-protected contract grouped
it, with these role-based corrections:

- **`components` → foundation.** It is a tool provider (LLM fabric, embeddings, rerankers, settings
  loaders) that every layer uses.
- **`orchestrator`, `episodes`, `episode_debrief`, `standing_questions` → cognition.** They are
  derivation and agent-orchestration capabilities, not durable stores.
- **`meeting_context` → execution.** It consumes the capture pipeline.
- **`archival`, `retention`, `rebuildability` → governance.** They are lifecycle policy and
  continuity checks.

Later role corrections:

- **`middleware` → foundation** (2026-12-31, #7158). It holds request tracing and the shared SSO token
  verifier (ADR-0072), which Product, remote MCP and Builder surfaces all use. It imports only
  `observability`.

Mixed-role packages (for example `ops`, `services`, `model_access`) stay whole and carry a registry
note; splitting them is follow-up work. Packages with no production importer are marked
`deprecated` with a removal note.

## Consequences

- One file answers "what is this package, which layer is it in, and who owns it". The package
  status map can no longer silently miss packages.
- New upward imports and new foundation leaks fail on the PR that introduces them. Fixing a
  baselined import requires removing its entry (or running `prune-baseline`) in the same change.
- 171 baselined imports remain: 67 foundation leaks, 61 execution → cognition, 43 memory → upward.
  Fixing them is follow-up work; this decision does not move, merge, rename or split packages.
- Top-level modules (`app/*.py`, for example `app/write_guard.py`) are not in the registry yet.
- ADR-0013's other positions are not carried forward. That includes its rejection of splitting
  subsystems into separate packages or repositories.

## References

- Issue #6846
- `docs/adr/ADR-0013-code-dependency-direction.md` (withdrawn, superseded by this ADR)
- `docs/architecture/package_registry.json`, `scripts/package_registry.py`, `importlinter.ini`
- `.github/workflows/import-linter.yaml`
- `docs/CODE_INVENTORY.md :: Complete Package Map`
- `docs/architecture/SBS_FITNESS_RULES.md :: Seed Rules`
