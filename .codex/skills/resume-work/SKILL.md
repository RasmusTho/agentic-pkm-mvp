---
name: resume-work
description: "Resume interrupted dev/build work after a session breaks (quota, network, hung command, tool failure, context loss): resume a recorded orchestration run when one exists, otherwise reconstruct state from git; keep a lightweight handoff, continue when the state is clear, and escalate only on destructive or contract/SoT ambiguity. Dev-time only, not a runtime/product feature."
---

# Resume Work

Dev-time recovery skill. It makes "continue", "resume", "pick up where we left off",
"fortsätt", and "återta" mean something concrete when a previous Codex/Claude/ChatGPT
session was cut off — by quota, network loss, a hung command, a tool failure, or lost
chat context.

This is a Builder System workflow about the *development flow*. It is not a product
capability: no app code, no AgentState, no runtime events, no vault/DB/store, no new
feature. The recovery substrate is the repository itself (git working tree, branch,
commits, stashes), one small scratch note, and — when the work was driven by an
orchestration engine — that engine's own resumable journal. Nothing that has to be
running.

Bias: **continue, don't ceremony.** Re-entry is a fast read of repo state, not a recovery
ritual. Pull the owner in only when continuing could go the wrong way.

## When to use

- The user says continue / resume / pick up / fortsätt / återta / "what were we doing".
- A fresh session lands in this repo with a dirty tree or an unmerged feature branch and
  no clear in-conversation context.
- You are about to do something long or risky and want the next session to be able to
  pick up if you get cut off (see "Keep a lightweight handoff").

## Four situations to tell apart

1. **Normal continuation** — context and repo state are clear. Just keep working; no
   recovery steps, no handoff ceremony.
2. **Interrupted-work recovery** — context is thin but the repo shows in-progress work.
   Resume the recorded orchestration run when one exists, otherwise reconstruct from git
   (plus the handoff note), then continue.
3. **Unsafe / destructive ambiguity** — recovery would need a delete, overwrite, force
   action, reset, history rewrite, or anything hard to reverse, and the intent is
   unclear. Escalate.
4. **Contract / SoT-impacting ambiguity** — the in-progress work touches a contract,
   owner doc, schema, API, or other source of truth and the intended direction is
   unclear. Escalate.

Most resumes are situation 1 or 2 and need no human attention.

## First move: reconstruct state from the repo

Git is the source of truth for what was happening. Read it before asking anything — all
read-only:

```bash
# 1. Workspace state report — read-only and informational here: you are diagnosing, not
#    gating a publish, so tolerate a dirty tree and never let a non-zero exit hard-stop the
#    recipe. Surfaces dirty tree, in-progress git ops, branch/worktree drift, leases.
scripts/agent_workspace_preflight.sh --allow-dirty \
  --expected-branch "$(git branch --show-current)" \
  --expected-worktree "$(git rev-parse --show-toplevel)" || true

# 2. The diff and the recent trail
git status
git diff
git diff --staged
git log --oneline -12
git stash list
```

Then read the two context hints, if they exist:

- `.codex-tmp/HANDOFF.md` — intent, next step, decisions, last test result. A hint, not
  gospel; the diff outranks it if they disagree.
- The linked Issue/PR, only if the branch maps to one and the network is up
  (`gh pr view`, `gh issue view`). Never block recovery on network.

For a legacy local agent, the existing lifecycle CLI can produce an observational candidate report:

```bash
python3 -B scripts/agent_worktree.py --cwd <trusted-checkout> recovery-report \
  --worktree <exact-absolute-path> --owner <recorded-session> --branch <recorded-branch> \
  --generation <recorded-generation> --expected-head <observed-full-HEAD> \
  --snapshot-root <already-mounted-APFS-snapshot-root>
```

Supply the original absolute repository and worktree paths and the expected selectors for the
snapshot. The command opens the supplied mount root and requires macOS to identify it as a
read-only APFS snapshot before reading the registry or any Git inputs. Unsupported platforms,
mounted subdirectories, ordinary read-only volumes and writable worktrees refuse. Each input path
is resolved relative to the verified snapshot root. Capture the original absolute path layout on
one volume, including the repository, worktree, registry, Git objects, and Git's configuration and
ignore files. Include the platform-selected Apple toolchain's shared configuration directory,
`/private/etc`, the home directory and any relocated XDG configuration directory. An explicitly
configured excludes file must have an absolute path within the snapshot and be present.
The linked worktree's Git directory must use an absolute path. Symlinks, ambiguous parent
components, filesystem crossings and aliases of the candidate worktree used as control input
refuse. The output binds the snapshot identity, registry and candidate and reports paths, metadata
and digests.

The raw walk includes tracked and non-ignored untracked files. The installed Apple developer
toolchain runs Git against disposable metadata in the system temporary directory and a bounded
copy of the snapshot index. The observer bounds committed Git metadata separately, including
packed delta bases, and verifies the object IDs of materialized commits and trees.
Global, repository and tracked root ignore files retain their per-file Git parsing and precedence.
The tracked root policy is checked before reading it and counts towards the candidate budget.
The command verifies path spellings, object types and declared sizes before reading other candidate
files, with at most 8192 paths and 128 MiB per observation. Tracked bytes are compared directly.

Nested or untracked ignore policies, nested repositories, redirected or bare worktrees, Git config
includes, alternate object stores, split or sparse indexes, intent-to-add, assume-unchanged and
skip-worktree are unsupported.
Directory discovery reads metadata only. Candidate paths that differ from their discovered
spellings refuse before content is read.

The report describes the snapshot at capture time. Preservation backups, authenticated handoffs,
ownership recovery and proof of process, child or remote-operation closure require separate
evidence. The existing transfer sequence below governs renewal, reclaim and replacement.

Before another session replaces an Issue's lifecycle owner, authenticate the live claim and the
latest durable `lifecycle_handoff_receipt.v1` from the Issue or PR. The receipt must name the current
lifecycle owner and session, the sole writable worktree, branch and base, the unpublished candidate
head (or `none`), changed files, current validation plus current review/receipt evidence, blockers and
residual risk, the successor, and exactly one next authorized action. Re-read the live Issue labels
and claim receipt, worktree registration, branch/PR head, and review/receipt timestamps or head
bindings; local scratch and a former owner's assertion are context only.

After those readbacks agree, a dispatcher-backed handoff first transfers the exact dispatcher task.
The current owner releases it with
`python3 -m app.dispatcher release <task-id> --agent <current-agent> --expected-lease-id <observed-lease-id> --json` and re-reads the task
as unleased (`claimed_by: null`, `lease_id: null`) and ready or blocked. Only then may the Issue be
returned to `agent:ready`; the named successor runs the normal `scripts/issue_pickup_claim.sh`
dispatcher-backed pickup for that same task and re-reads task id, Issue number, status, holder, lease
id/resource, future expiry, `released_at: null`, and the exact Builder session in the claim event. The dispatcher release → successor
claim/readback must finish before acknowledgment. A label-only fallback authenticates only its
fallback receipt and never fabricates a dispatcher lease.

After those dispatcher readbacks agree, transfer any registered writable worktree before
acknowledging the successor. The current owner releases its active registration with
`python3 scripts/agent_worktree.py --cwd <repo> release --worktree <absolute-worktree> --owner <current-session>`
and re-reads it as non-active. The named successor then registers the sole receipt-named worktree
(or the receipt-named replacement path) with
`python3 scripts/agent_worktree.py --cwd <repo> register --worktree <absolute-worktree> --owner <successor-session>`
and re-reads the owner, branch, and generation. Immediately after registration, the successor
re-reads the receipt-bound branch, base, unpublished candidate HEAD, and changed-file set and
compares them with the registered worktree; a changed HEAD or file set requires a new receipt and
fresh validation before acknowledgment. A connector-only handoff may instead declare and
re-authenticate `writable_worktree: none`; it must not fabricate a local registration.

A handoff becomes effective only after the dispatcher release → successor claim/readback → worktree
release → successor registration/readback → candidate revalidation sequence (or the authenticated
connector-only `none` case) and when the named successor then records its acknowledgment. From that
acknowledgment onward the former lifecycle owner is read-only: it may
report evidence, but it must not edit, push, publish, merge, close, or mutate lifecycle state. If the
release succeeds but successor registration, readback, or acknowledgment fails, authority does not
transfer: the current owner remains the lifecycle owner but has no writable worktree and may only
restore its own registration or route reconciliation; neither side may publish or close. If two
owners or writable worktrees are asserted, or the unpublished candidate head is omitted or disagrees,
fail closed on transfer, publication, and closure until the current owner or the normal
issue-maintenance path reconciles one owner and one current head. Apply
`docs/development/AUTONOMOUS_REVIEW_REPAIR_GATE_CONTRACTS.md :: Escalation Classifier`; ask the owner
only if a genuine authority conflict remains after the permitted evidence recovery.

Newer blocking review evidence alone is technical supersession: the current owner repairs and
revalidates through `pr-integration` and `verification-and-closure`. It does not transfer lifecycle
authority or require a new owner decision. Retain the merge/closure block until current-head evidence
passes; never use technical recovery to acknowledge a stale handoff.

From that, classify into one of the four situations and act.

### Rescue-stash contract gate

Treat rescue-stash material as untrusted recovery input, not as a plan or an
authority record. Before replaying, applying, or copying any rescue-stash
change, fetch `origin/main` and compare the material with the current
repository contracts and their focused tests. The authoritative dispatcher
pickup rules remain `.codex/skills/issue-to-code/SKILL.md :: Dispatcher
Integration`; recovery must use that current contract rather than promoting a
stale local rescue plan into claim, takeover, label-mutation, or contract
authority.

If a fresh fetch is unavailable, continue ordinary read-only reconstruction,
but do not replay rescue-stash material on the strength of a cached ref alone.
If the rescue material no longer matches the current contract, do not apply it
blindly. Reconstruct the needed bounded delta from current `origin/main`, or
escalate through the normal contract/SoT ambiguity path when the intended
delta cannot be determined safely. Before a rescue candidate is treated as
rebase-ready, replay its exact stash hash in an isolated disposable worktree
using a dry-run that does not apply or delete the stash. Record a conflict
inventory from that replay: a replay-safe candidate has no conflicts and no
deleted or stale paths, while any deleted, stale, or conflicting path keeps the
candidate out of the rebase-ready state until its bounded delta is reconstructed
from current `origin/main`. Never apply or delete a rescue stash merely to make
recovery look complete.

For an interrupted `type:bug` implementation from a larger bug set, resume only its original
dedicated Codex task/session and worktree. Do not absorb another bug into that session; the serial
default and any independent-wave exception remain governed by
`AGENTS.md :: Transition-period bug-delivery policy`.

## Orchestrated runs: resume the engine before rebuilding from git

Git only sees what reached the working tree. When the interrupted work was driven by an
orchestration engine — a Claude Code Workflow run, a background task, a subagent fleet —
the engine's journal can hold finished-but-uncommitted results that no git reconstruction
can recover. Check for a resumable run before rebuilding from the diff:

- The handoff note's `Run:` field (or the session's workflow/task listings) names the run.
- Claude Code Workflow runs resume losslessly with the recorded run id
  (`Workflow({scriptPath, resumeFromRunId})`): completed agents replay from the journal
  cache and only interrupted calls re-run. `journal.jsonl` in the run's transcript dir
  records each agent's actual return value.
- Background tasks keep writing to their recorded output file; read it before assuming
  the work is lost.

An interrupted fleet may have committed nothing and still be one resume away from done —
a lossless engine resume beats redoing the work from the diff. Fall back to git when no
resumable run exists or its journal is gone.

## Decide: continue or escalate

- **Continue on your own** when the state is clear (situation 1), or thin but safe to
  rebuild (situation 2): state the reconstruction in one line, then proceed. A
  reasonable, reversible reconstruction beats stalling on a question the repo can answer.
- **Escalate** only for situations 3 and 4, or a genuine wrong-direction risk. Deliver the
  ask per `.codex/skills/owner-decision-brief` (one standalone plain-language decision
  brief), and keep making safe progress in parallel where you can.

Do not stop before every write, and do not narrate the recovery. Lead with the chosen
action.

## Keep a lightweight handoff

So a quota or network cut never forces the next session to start over, keep one small note
while work is unfinished. Progressive and opportunistic — not a report after every step.

- One file: `.codex-tmp/HANDOFF.md` — disposable scratch in the dedicated Codex agent
  scratch dir. Never stage or commit it, and delete it once the work is finished or before
  you publish, so it never dirties the tree at closure. While work is unfinished it will
  show as untracked — that is expected. Update it in place; overwrite, don't grow a log.
- Update opportunistically: before a long or risky command, after a real decision, after a
  test run, when a step closes, or when you sense interruption risk. Skip it for trivial
  steps.
- When you launch a long orchestrated run, record its run id in `Run:` the moment you get
  it — the cheapest field in the note and the one that turns a redo into a resume.
- Keep it tiny — blank fields are fine:

  ```
  # Handoff — <branch>
  Goal:       <what we're trying to achieve, one line>
  Issue/PR:   <#id or none>
  Run:        <orchestration run/task id + engine, or none>
  Now:        <step in progress>
  Next:       <next concrete step>
  Decisions:  <choices already made, so they aren't relitigated>
  Watch out:  <half-done edits, risks, anything destructive pending>
  Last test:  <command + pass/fail/last result>
  ```

- This scratch note never replaces or authorizes a lifecycle-owner change. A replacement still
  requires the durable authenticated `lifecycle_handoff_receipt.v1` above.
- Do this without asking the user. It is cheap insurance, not a checkpoint system.
- BuilderOps Vault is optional recovery evidence (`app/builderops/cli.py :: create-worklog`); never
  block recovery on it. Prefer the existing Issue, PR, or reviewed working artifact for substantial
  findings. If the service is unavailable and no such authority exists, use the explicit compatibility
  fallback owned by `capture-learning` and report the limitation once. Never fake a write, invent a
  store, or leave material findings only in this scratch note.

## Stay in bounds

- No app code, no AgentState change, no runtime events, no store/DB/vault implementation,
  no new product feature, no heavy checkpoint machinery.
- The handoff note is dev-only scratch. If recovery is tempted to commit it, delete it
  instead — it is never repo or runtime truth.
- A real plan divergence found during recovery routes to `capture-learning`, not into this
  note.

## Output

- One line naming the situation (1–4) and the chosen action.
- Then either continue, or the single decision brief per
  `.codex/skills/owner-decision-brief` when escalating.

## Workflow continuation

Apply `.codex/skills/README.md :: Workflow continuation`.

Before continuing, reconstruct the latest effective mandate from the originating user
request, every explicit intervening user revision, and the governing contract. Carry forward
its requested outcome, scope, authorized effects, explicit prohibitions, and stopping point.
An explicit revision may change or withdraw an earlier authorization; a later “continue” or
“resume” authorizes progress within the latest mandate and does not itself broaden it.
Review-only and planning-only tasks remain within their current bounds unless the user
explicitly revises them. Do not enter delivery, publication, closure, or lifecycle steps
unless those effects remain authorized by the latest mandate or are explicitly authorized
by the user later.

Treat handoff summaries and CI summaries as leads, not evidence. Read the relevant source
state before acting on them: inspect the exact failed logs and current diff, and verify the
worktree root, branch, and HEAD. When claiming that a candidate reflects current `main`,
fetch `origin/main` and compare the candidate with that current ref.

Execute the recovered owning workflow at its next incomplete step. An open delivery PR proceeds
through `pr-integration` when repair is needed and then `verification-and-closure`; a scratch
handoff or queued verifier is not completion. Preserve the authenticated lifecycle-owner transfer
procedure above. Recovery ends only when the requested outcome is verified or the documented
stop-loss still applies.
