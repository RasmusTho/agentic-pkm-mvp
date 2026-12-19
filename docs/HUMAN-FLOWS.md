State: SoT v5.5 Reality-MVP baseline locked; v5.6 delivery line closed; v6 interaction, finding/reorienting, persistence-surface, and commitment specifications are active planning surfaces; read-only Chat cognition has a shipped scaffold, canvas co-authoring is materially implemented behind `CANVAS_ENABLED`, and hybrid Chat/Panel mutation remains future work. Re-scoped 2026-07-07 to the Yggdrasil ecosystem level: this document now owns the human-function axis for the whole personal agentic ecosystem (ADR-0044), with the newly ratified capability lines (Heimdal lived-world capture, the Episode primitive and closure-driven receding, durable decision records, external-source acquisition, native client surfaces, and language-native interaction) described as human functions; §14 declares which of these are shipped, emerging, or target state.
Doc role: Core SoT
Authority: Canonical user-facing function contract for the whole Yggdrasil ecosystem — every constituent and client surface serving the one human; architecture and implementation changes should remain compatible with this document unless it is updated intentionally. Constituent capability charters and client-surface contracts remain authoritative for their own mechanisms; this document owns what the human needs from them.
Owner: Product / human-function SoT
Temporal class: strategic
Review cadence: event-driven
Source of truth: mixed
Last reviewed: 2026-12-19 (active note body update check only)
Last verified against: tests/api/test_note_body_metadata.py (#6865, active note body update). Previous broader review covered docs/PROJECT_KERNEL.md, docs/ARCHITECTURE.md, docs/STATUS.md, docs/OPERATIONS.md, docs/GLOSSARY.md, docs/adr/ADR-0044-research08-d1-conforms-to-acknowledged-sos.md, docs/adr/ADR-0050-cross-repo-governance-and-bifrost-client-repo.md, docs/adr/ADR-0051-episode-as-ontological-primitive.md, docs/adr/ADR-0054-episode-resolution-engine-is-a-mimer-organ.md, docs/HEIMDAL/CAPABILITY_CHARTER.md, docs/BIFROST/APP_TOPOLOGY_AND_PLATFORMS.md, docs/DECISION_RECEIPT_LOG/README.md, docs/KNOWLEDGE_ACQUISITION/README.md, docs/EPISODE_RESOLUTION_ENGINE/README.md, docs/CONTEXTUAL_RELEVANCE_ENGINE/README.md, docs/CONCEPTS/MOMENT_ARTIFACT_CONTRACT.md, docs/CONCEPTS/RELEVANCE_EVALUATOR_CONTRACT.md, docs/CONCEPTS/REACHOUT_AND_SCARCITY_GATE_CONTRACT.md, docs/plans/CONTEXTUAL_RELEVANCE_ENGINE.md, app/relevance/now_surface.py, tests/relevance/test_vault_native_moments.py, merged PRs #1948/#1977/#2092/#2097/#2098/#2133, docs/MEETING_CONTEXT_ASSISTANCE/README.md, docs/CONCEPTS/ARTIFACT_RETENTION_POLICY_CONTRACT.md, docs/HUMAN_FLOW_TO_RUNTIME_MAP.md, docs/plans/SCENARIO_ACCEPTANCE_MATRIX.md, and current repo baseline at 393ca4287 (2026-09-27)


# Human Flows — Yggdrasil

> Audience: the human using the ecosystem — today mainly in Obsidian + CLI, with voice capture shipping and native app surfaces as settled directions. Human language is canonical; automation is additive, not authoritative.

This document is about what the system is for.
It describes the human problems the system is meant to help with, the kinds of work it must
support, and the functions it must preserve across implementation changes.

It is not primarily a document about watchers, pipelines, or current internals.
Those matter only insofar as they help or hinder the human functions described here.

This document owns the **function axis** — what the human is trying to do. The dual **situation
axis** — the condition the human is in when they meet the system (first contact / no vault, warm vs
cold return, vault switch, degraded runtime, device role) — is owned by
`docs/CONCEPTS/USER_SITUATION_MODEL.md`, so that situational intent has an upstream home without
being narrated here.

### Ecosystem scope

This document is scoped to **Yggdrasil** — the whole personal agentic ecosystem — not to any single
constituent. Under ADR-0044, Yggdrasil is the ecosystem apex: an acknowledged System of Systems
under one human apex authority, governed by contracts rather than by any runtime component. Its
current constituents are:

- **Mimer** — the knowledge-and-cognition constituent: the vault, ingestion/indexing, retrieval,
  governed agent action, and the Knowledge Acquisition Platform. Mimer is the second brain proper.
- **Heimdal** — the sensor / event-capture constituent: it observes lived reality and converts it
  into attributed, timestamped events with confidence and provenance, published as a stream that
  Mimer consumes as candidate evidence, never as authority.
- A thin **private-bindings** constituent for operator-bound configuration (not human-facing).

Client surfaces — Obsidian, the CLI, the Companion UI, external app agents, and the **Bifrost**
native apps (iPhone, iPad, Apple Watch) — are bridges between the human and the constituents, not
constituents themselves (ADR-0050).

The human is one person. Human needs do not split along constituent boundaries, so the function
axis lives here, once, for the whole ecosystem. This re-scope does not merge or redefine
constituent architecture: capability charters (for example `docs/HEIMDAL/CAPABILITY_CHARTER.md`)
and client contracts (for example `docs/contracts/MIMER_CLIENT_CONTRACT.md` and
`docs/BIFROST/APP_TOPOLOGY_AND_PLATFORMS.md`) remain authoritative for their own mechanisms,
downstream of the human functions described here. Where this document says "the system" it means
the ecosystem as the human experiences it, whichever constituent happens to carry the function.

For the broader ontology of the system as a second-brain environment, see:
- `docs/CONCEPTS/COGNITIVE_ONTOLOGY.md`
- `docs/CONCEPTS/CONTEXT_TERMINOLOGY_CONTRACT.md`
- `docs/CONCEPTS/ARCHIVE_BRAIN_CONTRACT.md`
- `docs/CONCEPTS/USER_NEEDS_MODEL.md`
- `docs/CONCEPTS/USER_SITUATION_MODEL.md`
- `docs/CONCEPTS/COMMITMENT_LAYER_CONTRACT.md`
- `docs/CONCEPTS/AGENT_ONTOLOGY_CONTRACT.md`
- `docs/CONCEPTS/STATE_AXES_CONTRACT.md`
- `docs/CONCEPTS/MIRROR_RECEIPT_DECISION.md`
- `docs/CONCEPTS/COMPANION_NOTE_CONTRACT.md`
- `docs/plans/ARTIFACT_MODEL_AND_LIFECYCLES.md`
- `docs/plans/V60_COGNITIVE_SUPPORT_PRIORITIES.md`
- `docs/plans/USER_STORIES_AND_REQUIREMENTS.md`
- `docs/plans/SCENARIO_ACCEPTANCE_MATRIX.md`

## 0. Product thesis: cognitive prosthesis, second brain, and agent memory

Yggdrasil — the personal agentic ecosystem, with Mimer as its knowledge-and-cognition heart — is
three things at once, held together by design:

- **A cognitive prosthesis for the human.** It supports cognitive functions a human cannot
  reliably do unaided — durable capture, reorientation, retrieval, commitment tracking,
  reflection, source-anchored interpretation — without taking authorship away.
- **A second-brain environment.** Human-authored Markdown artifacts in the vault are the
  primary durable knowledge surface, meant to remain readable and editable directly, with or
  without the system running.
- **A governed memory and runtime substrate for agents.** System agents act as bounded
  delegates over the vault and over supporting machine surfaces (databases, indexes, events,
  receipts), under explicit authority contracts. Their memory and writes are first-class
  inspectable objects, not hidden model state.

Heimdal extends the same design outward into lived reality: what happens in the human's day —
spoken thoughts, meetings, errands, situations — can become durable, attributed candidate evidence
without the human sitting at a keyboard, under the same authorship and consent discipline as
everything else.

Runtime behavior — watchers, indexes, agents, APIs — remains subordinate to human-readable
artifacts and to the authority contracts that govern machine action. When the two come into
tension, the human-authored surface and the authority contract win.

Security controls are in service of the same human contract. Use `docs/SECURITY_ARCHITECTURE.md`
for threat-model tiers, security invariants, and review routing when a change affects exposure,
tool/provider execution, data flows, or mutation authority; security hardening must preserve
authorship, accountability, and local-first artifact control rather than replacing them.

The full product-level statement of this thesis, including the failure modes that would
violate it, lives in `docs/COGNITIVE_PROSTHESIS_CHARTER.md`. The bridge from these human flows
to the runtime substrate lives in `docs/HUMAN_FLOW_TO_RUNTIME_MAP.md`. The agent-facing
function contract — how helping agents, including human-delegated external agents, use this
substrate to serve these flows — lives in `docs/AGENT-FLOWS.md`, downstream of this document.

### Cognitive-load reduction as prosthetic function

Reducing cognitive load is a central human-first function, not an accessibility side topic. The
system should carry externalizable burdens that otherwise sit in working memory: remembering where
the human left off, keeping source and proposal together, preserving pending decision state,
separating facts from interpretation, and making receipts visible after action.

The rule is: reduce friction, not intelligence. The system should remove mechanical costs around
decoding, parsing, spelling, text production, source comparison, and resumption without flattening
the content, hiding uncertainty, or treating the human's slowest channel as the human's reasoning
capacity.

Encoding assistance belongs to this function only when it preserves the human's intended meaning
and voice. A correction may reduce spelling friction; it must not silently rewrite authorship,
normalize style, or replace what the human meant.

Resurfacing belongs to this function only when it lowers orientation and memory-context load. It
should be scarce, source-linked, and non-authoritative; a persistent stream of suggestions that the
human must monitor is a new burden, not a prosthetic aid.

This function must not reduce load by hiding consequences, replacing source review with agent
summary, or making the system's recommendation behave like approval. Reading-support and
accessibility techniques can help implement the function, but the owning product category is
authority-preserving cognitive offloading. The projection boundary for this work is
`docs/COGNITIVE_LOAD_PROJECTION_LAYER.md`.

### Dyslexia-friendly surfaces and the dual user model

Human-facing surfaces must be dyslexia-friendly by design, not as a later accommodation. They should
be visual and low-text — the human points and recognizes rather than spells. In particular, **no
human-facing surface may require typing or pasting a filesystem path, search string, or other
free-text identifier to proceed**; selection is always a visual pick (chooser, recents, recognizable
candidates, browse). Reading and text-production friction is a first-class design constraint on every
entry, selection, and recovery surface, not an edge case.

The system always has a **dual user model**, and the two kinds of user meet different surfaces:
- the **one human** meets dyslexia-friendly, visual, authorship-preserving surfaces;
- **AI agents acting on the human's behalf** meet machine-friendly CLI/API surfaces, where paths,
  identifiers, and structured text are entirely appropriate.

Both serve the same human and the same vault artifacts; the agent-facing contract is owned downstream
by `docs/AGENT-FLOWS.md`. A surface intended for the human is judged by the dyslexia-friendly
constraint; a surface intended for agents is not. This division is a design rule, not an asymmetry to
be smoothed away.

**Single-user means one human per instance — it does not limit the number of agents.** "Single-user"
is a statement about the human: one human owner per instance, with one coherent set of contexts and
authorship. It does not exclude a multitude of AI agents operating on that human's behalf; many agents
serving one human is the expected runtime shape, not a multi-user configuration.

## 1. What the system is meant to do

The system is meant to function as a human-first cognitive work environment.

Its job is to help a human:
- capture what should not be lost,
- capture from lived situations — speech, wearable, on-the-go moments — not only from a keyboard,
- externalize thought so it can be worked on,
- find and reuse what matters later,
- let material about finished situations recede so the present stays legible,
- develop knowledge over time,
- turn encountered external material — video, audio, documents — into candidate knowledge for review,
- support projects and commitments without keeping everything in working memory,
- remember decisions and the reasons behind them,
- remember the people involved — what was discussed and agreed — within contextual bounds,
- aid learning and reflection,
- meet the human in the human's own language,
- support creative work, hobby work, and world-building,
- preserve contextual integrity across different life spheres, contexts, and role identities,
- remain evolvable as the user's needs change over time,
- work across multiple devices without abandoning local-first principles,
- keep central human artifacts understandable even if the current system changes or dies,
- and let assistance happen without losing authorship, accountability, or trust.

It should therefore be usable not only for "knowledge management" in a narrow sense, but for
ongoing cognitive life across overlapping spheres and contexts:
- knowledge work,
- writing,
- learning,
- planning,
- reflection,
- creative exploration,
- hobby practices such as roleplaying,
- and GTD-like commitment handling.

## 2. The human problems being solved

The system exists because unaided cognition is limited.

In lived practice, the human faces recurring problems such as:
- too much to keep in working memory at once,
- ideas that disappear unless captured quickly,
- moments that happen away from any keyboard — walks, meetings, errands — lost because capture
  required a device, an app, and text production,
- sources that become hard to relocate or trust later,
- projects that fragment across notes, materials, and time,
- open loops that continue to occupy attention without being clarified,
- material about finished situations that keeps resurfacing as noise long after it stopped mattering,
- decisions that get re-litigated because the reasons behind them were never durably kept,
- conversations and agreements with people that fade — who said what, what was agreed, what is owed,
- valuable long-form material (videos, talks, documents) that is consumed once and never becomes
  usable knowledge,
- difficulty turning vague intentions into actionable next steps,
- difficulty maintaining learning momentum and reflective continuity,
- difficulty moving between different life contexts without cognitive contamination,
- fear that important material may become trapped in one system's implementation,
- and creative/hobby material that does not fit cleanly into "task" or "knowledge" categories but
  still needs to be held, developed, and revisited.

The system should reduce those burdens without pretending to replace judgment, memory, or meaning.

The system also exists in a longer arc of use:
- the user does not know all future needs in advance,
- the system must be able to evolve without breaking its human purpose,
- and access may be distributed across devices that do not always have identical state or capability.

## 3. Core human functions

The following functions are primary.
They define what the system must continue to support even as implementation details change.

Automation is additive to these human functions. When the runtime is allowed to act on the user's behalf, it must still preserve authorship, provenance, and a visible receipt trail so the human can tell what happened and why.

### Canonical human loops

These loops are compact recurring patterns, not a claim that all work must follow one rigid workflow.
They summarize the kinds of cycles the system should keep legible and support across changing runtime implementations.

- Capture -> clarify -> place
- Meet -> capture -> contextualize -> review/place
- Retrieve -> orient -> act
- Source -> interpret -> stabilize
- Intent -> propose -> decide -> execute -> receipt
- Review -> reclassify -> promote/archive
- Remember -> recall -> explain -> correct
- Live -> observe -> attribute -> episode -> close -> recede
- Encounter -> acquire -> refine -> triage -> keep/discard

Validation note:
- these loops and the everyday scenarios below are the product-level acceptance source for system-level UAT
- they are intentionally broader than the currently locked runtime baseline
- the two newest loops lean furthest ahead of the runtime: `Live -> ... -> recede` is realized only
  as far as discrete Heimdal capture plus the ratified Episode ontology (the Episode Resolution
  Engine is specified, not built), and `Encounter -> ... -> keep/discard` is realized for the
  YouTube acquisition path; both remain acceptance targets, not shipped end-to-end loops
- when implementation lags the human contract, the scenario should still be kept as a non-blocking acceptance target rather than rewritten to fit today's internals
- use `docs/TESTING.md` and `docs/plans/SCENARIO_ACCEPTANCE_MATRIX.md` to classify whether a scenario is a baseline gate, a partial/non-blocking acceptance target, or a future release gate

Scope note:
- `Intent -> propose -> decide -> execute -> receipt` is a canonical loop for mutation-capable interaction surfaces, especially AI-panel and action-driven flows.
- **For artifact-local interaction, Panel is the primary surface for this loop.** Its distinctive function is to make likely artifact intentions visible before they are fully formed as user commands. The agent may propose what the user likely wants to do with the active artifact; the user recognizes, corrects, or confirms; only confirmed intent enters governed execution; a receipt is written near the artifact.
- New emergent features (for example resume my thinking, suggest next action, memory candidate, research pack, dormant project resurfacing, agent learns my workflow, and meeting context assistance) compose these loops together with context bundles, reusable capabilities, policy evaluation, and feedback signals; see `docs/EMERGENT_FEATURES_MODEL.md` for the composition pattern and the rule that emergent features must not bypass governance, write guards, provenance, or authority boundaries.
- It is not a blanket requirement that every runtime interaction must pass through a human approval step before the system can propose or execute low-risk work.
- The runtime should reduce cognitive load by generating autonomous proposals where the action is low-risk and the artifact value is not threatened, while reserving harder guardrails for writes or transitions that could damage artifact integrity, provenance, or user trust.
- Suggested actions may surface as proposed checkbox items in an AI panel when the system has enough context to help but not enough certainty or authority to mutate directly.

### Source -> interpret -> stabilize

Shipped Source Understanding support (#1646, delivered by #1689/#1691/#1692/#1693) gives this loop
a narrow runtime seam for source material and selected passages. It is not generic summarization,
automatic literature review, or durable knowledge creation.

The shipped surface is:

- `POST /api/source-understanding/p0`, which accepts one source or selected passage and returns a
  non-authoritative Source Understanding packet with Orientation, Structure, Claims, and Evidence;
- a stabilized-note proposal handoff model that stages review material without auto-promotion;
- Concept and Critique lens projections that distinguish source-defined concepts, agent
  clarification, source-stated limitations, and agent-inferred review concerns; and
- Integration and Action lens projections that distinguish caller-supplied retrieved context from
  agent speculation, degrade when broader context is unavailable, and keep possible next steps as
  proposal-class review objects.

All Source Understanding packets and lenses are non-authoritative projections. They preserve source
identity, source references, selection scope, line anchors where supplied, and explicit anchor
limitations where exact anchors are unavailable. Selection-scoped output must not claim
whole-document understanding.

The shipped runtime does not mutate canonical Markdown, notes, relations, metadata, receipts,
memory, tasks, or commitments by generation alone. Stabilized notes, concept notes, integration
links, and action execution remain target-state or governed handoff work unless a later accepted
proposal crosses an existing governed mutation path with WriteGuard and receipt posture.

Related cognitive-load work under #1638 supports the same authority-preserving projection posture
through source-preserving summaries, resurfacing, and correction-as-proposal surfaces. It remains a
separate parent path; #1646 owns Source Understanding Mode.

### Capture

The system must let the human get material out of fragile working memory and into a durable external
surface quickly enough that important thoughts, tasks, fragments, and source references are not
lost.
Capture must work for:
- notes,
- source material,
- fleeting thoughts,
- project fragments,
- creative fragments,
- roleplaying/hobby material,
- and open loops that are not yet clarified.

For desktop meetings, the target flow also supports explicit-start audio capture, time-aligned
transcription, real-time retrieval of relevant vault and meeting context, private source-linked
assistance, and review of a linked note proposal after the session. Capture and transcription are
not yet shipped as a live meeting workflow; see `docs/MEETING_CONTEXT_ASSISTANCE/README.md` for
the target-state scope, privacy boundaries, and subsystem ownership. User-outcome acceptance is
captured in `docs/plans/SCENARIO_ACCEPTANCE_MATRIX.md` §13.

Capture must also work from the lived world, not only from a writing surface. When something
happens on a walk, in a meeting, or in a passing conversation, the human should be able to speak it
— one press on a watch or phone, no app to open, no text to produce — and trust that it lands as a
durable, attributed, timestamped record with provenance. This is Heimdal's function as the
ecosystem's sensor constituent. Two boundaries protect it:

- **Consent is a human surface, not a mechanism detail.** Capture of lived reality is opt-in per
  place and session; always-on capture is off by default and remains an explicit owner decision.
  Third parties are marked and protected rather than silently recorded, and the human controls what
  raw material is retained and for how long.
- **Captured events are candidate evidence, never authority.** What the sensor heard enters the
  system as material to review, attribute, and promote — it does not silently become truth.

### Externalize and work on thought

The system must support thinking by making thought manipulable outside the head.

This includes:
- drafting,
- sketching,
- comparing,
- linking,
- restructuring,
- questioning,
- and revising.

The point is not only storage.
The point is to let external representations help produce understanding.

### Retrieve and re-orient

The system must help the human recover relevant material when needed.

This includes:
- finding the right note, source, or artifact,
- recalling what a project was about,
- recovering context after interruption,
- and re-orienting to what matters now.

Retrieval is therefore not only question-answering.
It is also orientation, rediscovery, and return-to-context.

### Develop knowledge

The system must help ideas move from raw capture toward clearer, more durable understanding.

This includes:
- collecting source-backed material,
- refining interpretations,
- stabilizing concepts,
- and making some material reusable over time.

Knowledge development is one function among several.
It must not erase the existence of creative, reflective, or commitment-oriented material.

### Compile and curate memory

The system should help the human compile and curate memory by weaving together `Source -> interpret -> stabilize`, `Capture -> clarify -> place`, `Review -> reclassify -> promote/archive`, and `Retrieve -> orient -> act`.
Compilation should reduce cognitive load while preserving human authorship, provenance, uncertainty, and review posture across the resulting working artifacts.
Generated compiled artifacts are not automatically canonical truth; they remain reviewable outputs until the human decides what to keep, promote, revise, or archive.

### Remember -> recall -> explain -> correct

The human must be able to trust that the system's memory about prior work, decisions, and agent
actions remains legible and correctable:
- the system may remember support material on the human's behalf,
- recalled material must show what was used and where it came from,
- recall must be explainable rather than presented as bare conviction,
- and when the system's memory diverges from the human's, the human can inspect and correct it,
  with corrections producing new records rather than rewriting prior ones.

This loop is the human-facing contract behind inspectable agent memory. The agent-facing
obligations — per-flow recall bindings, explanation duties, and paired correction paths — are
owned by `docs/AGENT-FLOWS.md`; memory semantics remain owned by
`docs/CONCEPTS/AGENT_MEMORY_AND_KNOWLEDGE_CONTRACT.md`.

### Live in episodes: let situations open, close, and recede

The human lives in situations — a trip, a meeting, a build session, a shopping errand — and much of
what is captured is *about* one of them. The system should treat these lived situations as
first-class context (the **Episode** primitive, ADR-0051): a bounded, human-legible record of a
situation, indexed the way humans actually remember — by time, place, cause, goal, and who was
involved — with artifacts attached to the episode they are about.

Closure is the load-bearing human function:
- while a situation is open, its material stays hot — open loops keep their pull,
- when the situation closes, material that only mattered inside it recedes from view — the grocery
  list stops surfacing after the shopping is done,
- receding is a retrieval consequence, never erasure: nothing is deleted, trust and provenance are
  untouched, and a receded episode can be reopened with full salience.

Relevance is lost at the triggering event, not by the calendar. Age-based expiry is a poor proxy
for "this stopped mattering"; episode closure is the honest signal.

The human always owns the cut. The system may propose episode boundaries, and silence may accept
them, but the human can re-cut — merge, split, re-time, re-label — by editing the episode note
itself, and the system never overwrites a human's cut. The engine realizing this function is
specified in `docs/EPISODE_RESOLUTION_ENGINE/`.

### Remember decisions and their why

Decisions are among the most expensive things a human produces and among the first things unaided
memory loses. The system should keep a durable, human-readable record of decisions — what was
decided, under what authority, on what basis, with what outcome — so that:
- a past decision can be re-grounded instead of re-litigated,
- the reasons survive even when the human no longer remembers making the call,
- and the record outlives any database: decision records belong on the readable, backed-up human
  surface, with machine stores as rebuildable projections (see `docs/DECISION_RECEIPT_LOG/`).

This is the decision-specific case of the general receipt contract (§11): accountability material
is only useful if the human can actually find it, read it, and trust it years later.

### Acquire external sources into candidate knowledge

Much of what the human learns arrives as long-form external material: videos, talks, podcasts,
documents. The system should let the human point at such a source and have it acquired, transcribed
or normalized, and distilled into a **candidate** — summary, claims, entities, possible actions —
queued for the human's normal triage (the Knowledge Acquisition Platform,
`docs/KNOWLEDGE_ACQUISITION/`).

The boundary is authorship: acquisition ends at candidate. The system never auto-promotes acquired
material into standing knowledge and never authors the human's takeaways; every acquired note
arrives marked for review. The human decides what any of it means and whether it earns a place.

### Remember people, conversations, and agreements

Lived situations involve people. When capture and episodes carry attribution — who was there, who
said it, who it concerns — the system can help with a need unaided memory serves badly:
- recalling what was discussed or agreed with a particular person,
- keeping per-person open loops visible — what I owe them, what they owe me,
- and confirming or correcting attribution when the system guessed ("who was this about?");
  attribution is proposed and human-confirmable, never silently authoritative.

This is memory support inside the human's own life, not a CRM and not surveillance of others:
third-party protection (see Capture) and contextual integrity (§9) bound it. People-related recall
stays within the life sphere it was captured in unless the human makes overlap explicit.

### Reconstruct the day and feed review from lived capture

When capture, episodes, and decision records accumulate, the system can assemble the human's own
record of "what actually happened" — today, this week — as a starting point for journaling, weekly
review, and reflection, instead of asking the human to reconstruct the period from unaided memory.

Day reconstruction is orientation material, not judgment: it should show the episodes, captures,
and decisions of the period with provenance, let the human correct the record (re-cut,
re-attribute, annotate), and hand off into the existing review rhythms (§5) rather than becoming a
separate reporting chore.

### Notice patterns over long horizons

Across months and years of episodes and reflections, the system should help the human notice what a
single day never shows: recurring situations, energy and habit patterns, themes that keep
returning, commitments that always slip. This extends the reflection-and-calibration function to a
longer horizon.

The posture is assistance to self-observation, not a surveillance dashboard: patterns are surfaced
as source-linked, reviewable observations the human can inspect, question, and dismiss — never as
scores, streaks, or behavioral verdicts the human must answer to.

### Keep archives usable as sources

Retained source material — PDFs, media, emails, project files — must remain usable as a first-class
source surface without being rewritten into notes first: findable, citable, previewable, with
provenance and domain boundaries intact. Archive work is already named as a work type (§4) and an
everyday scenario (§8); it is also a core function in its own right, because "keep it and still
find it, without converting it" is one of the burdens unaided cognition carries worst.

### Meet the human in their own language

The human thinks, speaks, and writes in Swedish as well as English. Human-facing surfaces —
capture (especially spoken capture), retrieval, proposals, explanations, and read-aloud — should
meet the human in the language the human is using, without degrading into a second-class
experience. Language is part of the dyslexia-friendly contract (§0): a surface that only works well
in one language, or that forces silent translation of the human's own words, adds exactly the kind
of friction this system exists to remove. Vault artifacts remain in whatever language the human
wrote them in; language support must never rewrite the human's voice.

### Support commitments and action

The system must help the human manage open loops, commitments, projects, waiting states, and next
actions without relying on memory alone.

This includes GTD-like functions such as:
- clarifying what something is,
- deciding whether it is actionable,
- identifying the next concrete action,
- tracking what is waiting,
- revisiting commitments in review cycles,
- and closing, deferring, or renegotiating commitments explicitly.

The system should reduce the cognitive cost of staying responsible over time.

### Support learning

The system must support learning as an active process, not only archiving information.

This includes:
- linking source material to understanding,
- turning reading into working representations,
- consolidating concepts,
- revisiting prior understanding,
- and making it easier to see what has or has not yet been learned.

Learning support must remain compatible with self-regulation:
- setting goals,
- monitoring understanding,
- noticing gaps,
- and returning for review or correction.

### Support reflection and calibration

The system must help the human examine:
- what is understood,
- what is uncertain,
- what remains open,
- what is being neglected,
- and whether the system is still trustworthy as a guide to work and memory.

This is why reflection, weekly review, after-action notes, and other review practices matter.
They are not decorative add-ons.
They are part of keeping the system useful and believable.

### Close the loop on human outcomes

The system's success is not that capture happened, an index updated, or a receipt was written.
Those are Maintenance signals — necessary, but they only prove the system did not lose anything.
The function this flow names is the harder one: did the human's cognition actually improve?

On the human's own review rhythms, the system should help answer questions like:
- did I re-orient faster than I would have unaided,
- did I decide with better-grounded evidence,
- did I understand or learn something that stuck,
- did I produce work I could not have produced without the system.

This is the Expansion-side acceptance signal (see `docs/COGNITIVE_PROSTHESIS_CHARTER.md` §2.1). It
is a non-blocking target: when the runtime cannot yet support a given outcome, the question is still
kept as the real measure of whether the prosthesis is working, rather than being replaced by
mechanism-level metrics that look like success without being it.

### Support creative and hobby work

The system must explicitly support forms of work that are not reducible to stable knowledge or
task execution.

This includes:
- idea generation,
- motifs,
- fragments,
- draft scenes,
- speculative structures,
- world-building,
- campaign planning,
- character material,
- setting notes,
- rule interpretations,
- and other hobby/RPG artifacts.

The point is not to force these materials into the same mold as factual notes or action lists.
The point is to let them remain generative, revisitable, and developable over time.

### Support context-specific role identities and controlled overlap

The system must support the fact that the same human operates in different contexts with different
role identities, responsibilities, tones, and cognitive expectations.

This means:
- work, private, creative, and RPG contexts must remain distinguishable,
- the purpose of domain separation is contextual integrity rather than total isolation,
- overlap between contexts may be normal and useful,
- but that overlap must remain explicit, bounded, and intelligible rather than accidental.

The system should therefore support both:
- protected separation when contexts should stay apart,
- and explicit, reusable overlap when the human wants stable participation across contexts.

### Support safe operator enablement

When the system exposes automated watcher behavior, the operator must be able to decide whether it is safe to enable without reading implementation code.

The system should make the following questions answerable from `settings-explain`, `status`, and the runbook:
- what the effective watcher auto-exec mode is,
- which actions are allowlisted,
- whether the allowlist matches the loaded panel actions,
- whether provenance and write-guard metadata are present,
- and whether recent watcher ticks show only expected skips and receipts.

The operator decision should not depend on a single environment variable alone.

### Support long-term evolution of the system itself

The system must remain compatible with the fact that the user's needs, practices, and preferred workflows will change.

This means the system should:
- allow important capability areas to evolve over time,
- avoid locking core human functions to one premature technical solution,
- support incremental refinement rather than requiring total redesign,
- and preserve continuity even when some modules are more mature than others.

This is a human need, not only an architecture preference.
The user needs to be able to grow the system without being trapped by early design choices.

### Support local-first multi-device use

The system must support use across multiple devices while keeping local artifacts primary.

This means:
- a person should be able to use the system from different devices,
- not every device needs to behave identically at all times,
- synchronization may be eventual rather than instantaneous,
- and satellite-like setups are legitimate if they preserve continuity, intelligibility, and ownership.

The goal is not perfect sameness across all devices.
The goal is reliable continued use across contexts without abandoning the local-file principle.

Core functions should remain available even on narrower devices or partial satellites:
- capture,
- reading central artifacts,
- basic orientation,
- and other minimum continuity functions.

Richer assistance may vary by device role as long as that asymmetry is understandable and does not threaten trust in the underlying artifacts.

Current operational examples the system should remain compatible with:
- a Mac mini acting as the richer home/master runtime node,
- an iPad reading and lightly editing through iCloud-backed file sync,
- and a laptop/satellite node using Git-backed synchronization with narrower or delayed local capability.

The human contract is not that every device behaves identically.
The contract is that the important artifacts remain understandable, recoverable, and usable.

### Preserve long-lived artifacts beyond the current system

<!-- vault-first-human-surface -->

The system must treat the human's central artifacts as longer-lived than any current stack, runtime, or implementation choice.

The vault is the primary durable human cognitive surface. Human writing, decisions, and standing meaning live in vault notes (with companion notes as the system-owned continuity pair). Runtime substrate — LangGraph orchestration state, any future Deep Agents harness, the Orchestrator, the event/outbox layer, derived indexes — is operational and rebuildable. It carries bounded execution under governance; it does not own canonical cognition. The corresponding architectural framing lives in `docs/ARCHITECTURE.md :: layered cognitive/runtime architecture` and `docs/ARCHITECTURE.md :: runtime state vs canonical cognition`.

This means:
- central notes and core artifacts should remain directly comprehensible without the current system,
- local files and primary artifacts should not depend on hidden runtime state to make sense,
- metadata, projections, and machine-side connections may evolve more freely,
- but they must not become the only way to recover the meaning of core human artifacts.

The working assumption should be that the system may evolve, split, or die over decades while the human material remains.

## 4. Types of work the system must support

The system must support several major kinds of work without collapsing them into one narrow model.

### Knowledge work

Examples:
- research,
- note-making,
- synthesis,
- writing support,
- reference management,
- source-grounded recall.

### Archive and source work

Examples:
- PDFs,
- media,
- emails,
- project files,
- reference collections,
- archive retrieval,
- source citation without forced note-conversion.

### Commitment and execution support

Examples:
- projects,
- next actions,
- waiting states,
- planning horizons,
- checklists,
- review cycles,
- operational follow-through.

### Creative work

Examples:
- drafts,
- partial ideas,
- forms,
- exploratory structures,
- themes,
- narrative fragments,
- concept generation.

### Hobby and roleplaying work

Examples:
- campaign material,
- world-building,
- lore,
- session prep,
- character arcs,
- scenario ideas,
- house rules,
- inspiration capture.

### Reflective and personal development work

Examples:
- journaling,
- learning logs,
- after-action reflection,
- weekly review,
- self-observation,
- value clarification.

### Lived-capture and episodic work

Examples:
- spoken capture from watch or phone during the day,
- meeting and conversation records with attribution,
- errand, trip, and session episodes that open, close, and recede,
- day and week reconstruction for journaling and review,
- long-horizon pattern observation over one's own episodes.

These forms of work may overlap.
The system should help coordinate them without assuming they are the same thing.

### Cross-device and evolving use

Examples:
- a home machine with richer local capabilities,
- a work device with narrower access,
- a travel device with delayed synchronization,
- a satellite setup with partial functionality,
- and a system that gains new memory, sync, or retrieval capabilities over time without abandoning prior artifacts.

## 5. Human rhythms and recurring use

The system should support recurring human rhythms, not only isolated interactions.

### In the moment

When something appears, the human should be able to:
- capture it quickly,
- capture by voice when no keyboard is at hand,
- mark or infer enough context that it can be found again,
- and continue working without needing to fully classify everything immediately.

### During focused work

When the human is actively working, the system should help by:
- resurfacing the most relevant material,
- preserving context around a project or line of thought,
- keeping source material available,
- and reducing the need to remember supporting details manually.

### When interrupted

After interruption, the system should help the human return by making it easy to see:
- what this work was,
- what mattered,
- what was next,
- and what remains unresolved.

### In review

At daily/weekly or other recurring review moments, the system should help the human:
- start from a reconstruction of what actually happened — episodes, captures, decisions — rather
  than from unaided recall,
- re-open the right commitments,
- notice what has drifted,
- detect waiting states and neglected loops,
- and restore trust that the external system still reflects reality well enough.

### Over longer time

Across weeks and months, the system should help the human:
- develop durable knowledge,
- preserve continuity in projects and learning,
- carry creative/hobby worlds forward,
- notice long-horizon patterns across episodes and reflections,
- and maintain a usable memory of prior thought, prior decisions, and prior action.

### Made proactive

Historically these rhythms were almost entirely *pull*: the human had to remember to open
orientation, run review, or check what was next. The **Contextual Relevance Engine** makes the
rhythms *proactive* — the system anticipates the moment and brings the right thing — without becoming
a firehose. It computes **moments** from the context model and reaches out only as far up a graduated
ladder (glance → in-app nudge → OS push) as a moment's urgency clears the human's **current**
interruption threshold. **Sleep and declared do-not-disturb are a zero-tolerance floor: never a push,
regardless of urgency.** Below threshold, a moment is not dropped — it **defers** to the glance
surface and re-attempts when interruptibility rises (suppression is timing, not deletion). Every
materialized moment and every reach-out or deliberate suppression is a non-authoritative, source-linked
vault artifact with a receipt. Scarcity is the discipline (§0): right thing, right moment — silent
otherwise. See `docs/plans/CONTEXTUAL_RELEVANCE_ENGINE.md` and `docs/CONTEXTUAL_RELEVANCE_ENGINE/`.

## 6. Choosing the right representation

A user-facing system like this should help the human distinguish not only *content*, but *what kind
of thing this currently is*.

The system should make it increasingly clear whether something is primarily:
- a note to think in,
- a source to rely on or cite,
- a project that requires multiple steps,
- a next action,
- a waiting item,
- a creative fragment,
- a reflective artifact,
- a lived episode that other artifacts are about,
- an attributed capture event awaiting review,
- a companion note or other system-surface continuity artifact,
- or a system receipt/status surface.

The human should not need to force everything into one representation too early.

Good support means:
- vague things can begin vague,
- commitments can become clearer over time,
- creative fragments can remain exploratory,
- and sources can remain sources rather than being prematurely absorbed into personal claims.

## 7. What the user should be able to rely on

From the human point of view, the following expectations matter:

- captured material should not disappear silently,
- important source/provenance context should remain inspectable,
- the system should not silently rewrite meaning-bearing content,
- suggestions should be distinguishable from accepted truth,
- commitments should remain recoverable across time,
- decisions and the reasons behind them should remain recoverable years later,
- material about closed situations should recede from view without being lost,
- creative and hobby material should remain usable without being downgraded to second-class status,
- central artifacts should remain understandable without the current runtime,
- narrower devices should still preserve minimum continuity functions,
- and meaningful automated action should leave inspectable receipts.

Just as important is what the user should *not* be asked to rely on:
- opaque hidden reasoning,
- silent classification changes,
- unexplained cross-domain leakage,
- hidden dependency on one implementation for understanding core artifacts,
- or the assumption that current runtime mechanics are the same thing as the domain model.

## 8. Everyday scenarios and user needs

The system should be understandable not only in abstract principles, but in ordinary lived cases.

### Case: a fleeting idea appears

User need:
- "I need to get this out of my head before it disappears."

The system should help the user:
- capture the idea quickly,
- avoid demanding premature classification,
- and make it easy to come back later and decide whether it is:
  - a note,
  - a project seed,
  - a creative fragment,
  - or nothing important after all.

### Case: I am trying to learn something difficult

User need:
- "I need to move from reading and collecting to actual understanding."

The system should help the user:
- keep source material attached to evolving understanding,
- let partial understanding remain visible,
- support revision and consolidation over time,
- and make it easy to revisit prior thinking instead of starting from zero.

### Case: I know the material exists, but it is not in my active notes

User need:
- "I need to find and use archived source material without first rewriting it into notes."

The system should help the user:
- retrieve retained source material as a first-class source surface,
- preserve provenance and domain boundaries,
- support citation, preview, and controlled reuse,
- and avoid forcing every useful retained artifact into the writing surface.

### Case: I have too many open loops

User need:
- "I know many things need attention, but I cannot hold them all in mind."

The system should help the user:
- externalize open loops,
- clarify what each one is,
- identify what is actionable,
- separate projects from next actions,
- preserve waiting states,
- and support recurring review so the whole landscape becomes trustworthy again.

### Case: I am returning after interruption

User need:
- "I do not want to spend thirty minutes reconstructing what I was doing."

The system should help the user:
- recover the relevant note, project, or source,
- restore the local context of the work,
- show what mattered and what was next,
- and reduce the restart cost after context loss.

### Case: I am writing or producing an output

User need:
- "I need to turn notes, sources, and thought into something shippable."

The system should help the user:
- gather relevant material,
- preserve provenance,
- keep draft work separable from settled claims,
- and support movement from exploration to output without laundering uncertain material into false certainty.

### Case: I am doing creative work

User need:
- "I need a place where fragments, motifs, half-ideas, and strange connections can stay alive."

The system should help the user:
- hold fragments without forcing closure,
- let ideas be revisited and recombined,
- support emergence rather than only classification,
- and protect exploratory material from being prematurely treated as finalized knowledge.

### Case: I am running a hobby or RPG world

User need:
- "I need to keep lore, scenarios, character ideas, rules, and plans coherent over time."

The system should help the user:
- preserve continuity of the world or campaign,
- keep exploratory and canonical material distinguishable,
- support session prep, inspiration capture, and later reuse,
- and make it possible to move between fragments, references, and structured materials without losing coherence.

### Case: I am switching between work and another life mode

User need:
- "I need these contexts to stay different enough to support me, but not so separate that useful overlap becomes impossible."

The system should help the user:
- preserve contextual integrity between domains,
- make recurring overlap explicit rather than accidental,
- and support bounded cross-context permissions that feel intentional instead of contaminating.

### Case: I need this to remain understandable in the future

User need:
- "I need my central material to still make sense even if this system changes completely."

The system should help the user:
- keep primary artifacts readable and meaningful without hidden machinery,
- avoid putting core understanding only in derived metadata,
- and treat the current implementation as support infrastructure rather than the sole home of meaning.

### Case: I need to know whether I can trust the system right now

User need:
- "I need to know whether this is a suggestion, a source-backed result, an active commitment, or a system action that already happened."

The system should help the user:
- distinguish source from interpretation,
- distinguish suggestion from accepted meaning,
- distinguish commitment from note text,
- and inspect what the system did, under what authority, and with what result.

### Case: something happens while I am away from any keyboard

User need:
- "I'm on a walk, in a meeting, or in the middle of an errand. I need to say it once and trust that it lands."

The system should help the user:
- capture by voice with one press, without opening an app,
- record when it happened, what it may be about, and who it concerns as reviewable attribution,
- respect consent boundaries — capture is opt-in per place and session, and other people are
  protected,
- and deliver the capture into the normal review flow rather than into a separate silo.

### Case: the shopping is done

User need:
- "Material that only mattered inside a finished situation should stop surfacing on its own."

The system should help the user:
- notice that the situation closed — by event, not by age,
- let its material recede from proactive surfaces and ranked retrieval,
- keep everything recoverable — receding is ranking, never deletion,
- and keep genuinely durable material (a decision, a lesson) alive past the episode it was born in.

### Case: the system cut my day wrong

User need:
- "The system thought this was one situation, but it was two. I need to correct its memory of my day."

The system should help the user:
- see what episodes it believes happened, as readable notes,
- re-cut by direct edit — merge, split, re-time, re-label — with no forms or approval loops,
- treat the human's cut as final: new evidence may produce a new proposal, but never silently
  overwrite the correction,
- and restore full salience when the human reopens something the system had closed.

### Case: what did I decide, and why?

User need:
- "I know this was settled. I need the decision and its reasons back, not a re-run of the argument."

The system should help the user:
- retrieve the decision as a durable, readable record — what was decided, under what authority, on
  what basis,
- see the outcome and any later corrections alongside it,
- and trust that the record survives system and database changes because it lives on the
  human-readable, backed-up surface.

### Case: I watched something worth keeping

User need:
- "That video/talk/document contained real substance. I want it in my system without doing the transcription work myself — but the takeaways stay mine."

The system should help the user:
- acquire the source from a simple pointer (a URL, a file),
- produce a candidate: transcript-grounded summary, claims, entities, possible actions,
- keep the candidate clearly marked as unreviewed, with provenance back to the source,
- and leave promotion into standing knowledge as the human's decision.

### Case: what did I agree with this person?

User need:
- "Before I meet them again, I want to remember what we discussed, what was agreed, and what is still open between us."

The system should help the user:
- recall conversations and agreements by person, with provenance,
- show per-person open loops without turning people into database rows,
- let the human confirm or correct who something was about,
- and keep person-related recall inside its life sphere unless overlap is made explicit.

### Case: what happened this week?

User need:
- "For my review, I want to start from what actually happened, not from what I happen to remember."

The system should help the user:
- assemble the period's episodes, captures, and decisions as orientation material,
- make that record correctable rather than authoritative,
- and flow directly into the existing review rhythm instead of adding a new reporting duty.

### Case: I am switching devices

User need:
- "I was working at my desk; now I have only my phone. I need continuity, not identical features."

The system should help the user:
- keep capture, reading, and basic orientation available on the narrower device,
- let richer assistance vary by device role without making the artifacts themselves device-bound,
- and make any asymmetry understandable, so that partial capability never reads as data loss.

### Case: this material has earned standing

User need:
- "This started as a rough capture and has become something I actually rely on. The system should reflect that."

The system should help the user:
- let material mature gradually — capture, working note, stabilized knowledge — without forcing
  early classification,
- make promotion an explicit, human-owned step with provenance intact,
- and keep maturity visible, so reliable and exploratory material are not confused.

### Case: I want the system in Swedish

User need:
- "Jag tänker och pratar ofta på svenska. Systemet ska möta mig där — särskilt när jag pratar in något."

The system should help the user:
- accept spoken and written capture in Swedish as first-class,
- retrieve, propose, and explain in the language of the interaction,
- read material aloud with a natural voice in the right language,
- and never silently translate or rewrite the human's own words.

### Case: I want to think on a note with a writing partner

User need:
- "I have a note that is rough, or partial, or messy, and I want to work on it with assistance that edits the note directly, not in a separate chat window."

The system should help the user:
- open a canvas session on the note where edits apply in place as they are generated, the way a collaborative editor behaves,
- treat the note itself as the surface they are working on, not a conversation transcript,
- keep sessions short and purposeful rather than accumulating a long chat log per note,
- retain the session as a subordinate intent trail so the user can later ask "why did this note become what it is," without that trail growing into a second document that competes with the note,
- keep content edits in the active session authorized by the user's presence, and keep any governance-bearing change (classification, cross-note moves, lifecycle transitions) on the same gated-execution path the Panel already uses,
- and undo any edit the way the user would undo their own typing.

This case is what the canvas-Chat surface exists for. The note remains the artifact; the session log remains the provenance of intent behind it.

## 9. Context-sensitive use

The same human may use the system across multiple life spheres and contexts.

Examples:
- work,
- private life,
- creative work,
- roleplaying/hobby worlds,
- long-term learning,
- reflective/self-development work.

The system should support this without collapsing everything into one undifferentiated pool.

User need:
- "I want continuity across my life, but I do not want all contexts mixed by default."

Therefore the system should:
- preserve operational scope boundaries where they matter,
- support different role identities across contexts,
- allow intentional and even recurring cross-domain use when wanted,
- avoid accidental leakage,
- apply the same contextual integrity to lived capture: what the sensor layer hears in one life
  sphere must not leak into another by default, and capture consent is granted per context,
- make stable overlap possible through explicit shared participation and bounded cross-context
  permissions when needed,
- and make it possible for different kinds of work to coexist without forcing the same standards of
  truth, urgency, or structure on all of them.

## 10. What a good experience looks like

Good looks like:
- the human can put something down before it is lost,
- come back later and recognize what it is and why it mattered,
- find relevant prior material without trawling blindly,
- develop knowledge without flattening all work into "facts",
- run projects and commitments without carrying all open loops mentally,
- support creative/hobby domains without treating them as second-class,
- learn through interaction with externalized material,
- move between contexts without losing role integrity,
- rely on central artifacts remaining understandable over time,
- and understand what the system did and why.

Bad looks like:
- the system becoming a pile of notes with no orienting function,
- the human losing track of commitments because they were modeled only as text,
- creative and hobby material being forced into inappropriate taxonomies,
- different life contexts contaminating each other in ways that make the system harder to inhabit,
- central artifacts becoming dependent on hidden system structures to remain intelligible,
- retrieval returning material without intelligible provenance,
- and automation acting in ways the human cannot reconstruct or trust.

## 11. Human-first boundaries

The following boundaries protect the functions above.

### The human remains the bearer of meaning

The system may assist, suggest, structure, and automate bounded work.
It must not silently become the owner of interpretation, commitment, or truth.

### Human-facing interaction must be dyslexia-friendly

Surfaces the human uses must not require typing or pasting paths, search strings, or other free-text
identifiers; the human selects by visual pick. Agent-facing CLI/API surfaces are exempt — the
constraint protects the human channel, not the machine channel (see §0, "Dyslexia-friendly surfaces
and the dual user model").

### External representations support cognition; they do not replace it

The system should reduce cognitive load, not produce dependence on opaque machine behavior.

Good support helps the human:
- think better,
- remember better,
- act more coherently,
- and learn more reflectively.

### Accountability is part of usefulness

If the system proposes, mutates, classifies, promotes, or executes, the human must be able to see:
- what happened,
- why it happened,
- what authority allowed it,
- and how to inspect or reverse it.

### Different work types must remain distinguishable

The system must not force:
- commitments into note semantics only,
- creative fragments into knowledge semantics only,
- or learning/reflective material into task semantics only.

### Retrieval must preserve provenance

The system should help the human remember and reuse material without laundering uncertain or
external content into uncited truth.

### Assistance should degrade safely

When the system is uncertain, incomplete, or missing context, it should:
- suggest rather than assert,
- ask rather than assume,
- preserve reversibility,
- and leave the human able to continue work without hidden damage.

This matters because trust is lost more by silent overreach than by visible incompleteness.

## 12. Functional implications for ontology

Because of the functions above:
- commitment structures must be first-class,
- creative artifacts must remain first-class,
- source and provenance must remain explicit,
- review posture and maturity must remain distinct,
- execution plans must not replace human project/commitment structure,
- system agents must remain bounded and accountable,
- and receipt/accountability surfaces must not be confused with mirrors or event traces.

These are not arbitrary modeling choices.
They follow from what the system is meant to help the human do.

## 13. Current human-facing surfaces

<!-- vault-first human surface -->

**Vault notes are the primary durable human cognitive surface.** The Obsidian vault is the authoritative writing, reading, capture, and working surface for the human. All runtime state — indexes, stores, execution traces, agent outputs — is derived from and subordinate to the human-authored vault artifacts. Runtime services serve this surface; they do not replace it, redefine it, or become semantically primary over it.

The vault-first principle means:
- vault notes remain readable and meaningful without the current runtime,
- runtime stores and indexes are rebuildable projections from the file-based continuity set (vault notes + companion notes),
- automation and agent behavior must preserve authorship, provenance, and the integrity of vault-first artifacts,
- and no execution substrate (LangGraph, orchestrator, Deep Agent harness) becomes the canonical cognitive record in place of the vault.

The current baseline exposes these main surfaces:
- Obsidian vault: the primary writing, reading, capture, and working surface.
- CLI: operator/developer tooling for ingest, retrieval, watcher control, and diagnostics.
- HTTP API: `/api/ask`, `/api/health`, `/api/status`, and the bounded `/api/canvas/sessions*`
  surface when `CANVAS_ENABLED=1`.
- AI panels + receipts: bounded in-note surfaces for suggestions, explicit actions, and visible
  outcomes.
- Canvas co-authoring: a bounded note-body editing surface with session logs and governance-routing
  for mutation-bearing requests; this is implemented but still explicitly gated behind
  `CANVAS_ENABLED`.
- Heimdal capture: a first discrete-capture slice — voice capture converted into attributed,
  timestamped events with provenance — is delivered; always-on capture remains an explicit,
  undecided owner posture.
- External-source acquisition: CLI acquisition of YouTube sources into candidate companion notes
  (Knowledge Acquisition Platform), ending at `candidate` and never auto-promoting.

Settled directions not yet shipped as surfaces: the Bifrost native apps (iPhone on-the-go review
and capture, iPad as a thinking canvas, Apple Watch capture; ADR-0050 and
`docs/BIFROST/APP_TOPOLOGY_AND_PLATFORMS.md`) and the Episode Resolution Engine
(`docs/EPISODE_RESOLUTION_ENGINE/`), which will realize episode segmentation, closure-driven
receding, and human re-cut.

These surfaces are important only insofar as they serve the human functions described above.

The human may also occasionally observe system-surface artifacts such as companion notes.
Those artifacts are not normal authoring surfaces, but their presence should still remain legible
enough that the human is not surprised by them.

A canvas-Chat surface now exists as a bounded human-facing surface for thinking on a note with
assistance — direct in-place editing during an active session, with session logs retained
alongside the note as subordinate intent trails. The shipped surface is intentionally narrow:
session logs, body-only co-authoring, and governance-routing are present, while broader hybrid
Panel/Chat behavior and richer Chat cognition remain separate work. Its authority model and
artifact conventions are specified in
`docs/INTERACTION_SURFACES_AND_AUTHORITY/DEFINE_CANVAS_COEDITING_MODEL.md` so that the co-editing
posture cannot be either over-restricted (reintroducing ASK-shaped turn-taking) or
over-permissive (collapsing the gated-execution invariant) as the surface expands.
Hybrid Panel/Chat behavior remains future work; its docs-only compatibility schema is
`docs/INTERACTION_SURFACES_AND_AUTHORITY/HYBRID_CHAT_INTEGRATION_SCHEMA.md`.

### Satellite and tablet flow

The system should support a practical flow where:
- the Mac mini runs the richer ingest/watch/runtime loop,
- iCloud propagates changed vault files to an iPad for reading and light editing,
- Git propagates tracked files to a laptop or narrower satellite,
- and the runtime reacts to changed files rather than assuming one transport is the only real one.

This means:
- companion notes may travel with the vault's system-owned files,
- runtime DB/index state may differ temporarily across nodes,
- but continuity should still be recoverable from the file-based artifacts.

This section is the authoritative user-facing description of the current operational topology.
Architecture and roadmap docs may reference it, but should not duplicate device-specific narrative
unnecessarily.
## 14. Current baseline realization

The current baseline realizes only part of the broader function set.

### Already materially supported

- vault-first writing and capture
- source-grounded retrieval through ASK
- bounded frontmatter updates and side-channel system metadata
- AI-panel-driven suggestions and visible receipts
- bounded canvas co-authoring with session logs and governance-routed mutation-bearing requests
- discrete voice capture into attributed events (Heimdal v1)
- external-source acquisition into candidate notes (Knowledge Acquisition Platform, YouTube first)
- first slices of the durable decision receipt record on the readable surface
- early support for promotion / standing changes
- early support for open-loop/project semantics in docs and ontology

### Emerging but not yet fully realized

- explicit commitment-layer support in runtime
- richer review-cycle support
- stronger learning-oriented flows
- clearer creative/hobby-specific support patterns
- fuller receipt artifacts beyond current overlays and operational traces
- the Episode primitive as a runtime reality: the ontology is ratified (ADR-0051), but the Episode
  Resolution Engine — segmentation, closure-driven receding, human re-cut — is specified, not built
- native app surfaces (Bifrost: iPhone/iPad/Watch) — settled topology, early delivery
- people/relationship memory, day reconstruction, and long-horizon pattern observation — named
  human functions with no dedicated runtime yet
- Swedish-first interaction across human surfaces (spoken capture, retrieval, read-aloud)
- hybrid Panel/Chat integration that preserves Panel as primary command surface without making it
  the exclusive authoritative intent source (see
  `docs/INTERACTION_SURFACES_AND_AUTHORITY/HYBRID_CHAT_INTEGRATION_SCHEMA.md`)

This is acceptable as long as the system is developed toward the broader human functions rather than
mistaking current baseline mechanics for the full target.

## 15. Research orientation

The direction described here is consistent with research and practice around:
- distributed cognition and external representations,
- epistemic action and thinking-through-manipulation,
- self-regulated learning and reflective monitoring,
- personal knowledge management,
- and workflow/commitment practices such as GTD-like clarification and review.

This document does not attempt to turn those traditions into dogma.
It uses them as orientation for what kinds of human function a system like this should support.

## 16. Current runtime notes

The current runtime remains relevant, but secondary.

- Heimdal captures lived events into an attributed, append-only stream that Mimer consumes as
  candidate evidence, never as authority.
- Ingest projects artifacts into runtime stores and rebuildable indexes.
- Companion notes preserve system-side continuity and healing context for tracked vault notes.
- PanelAgent provides bounded suggestion/action surfaces inside notes.
- Promotion flows currently carry only part of the broader artifact/commitment model.
- Watchers and orchestration are implementation conveniences, not the essence of the human
  contract.

If future implementations change these mechanics while preserving the human functions above, this
document should continue to hold.

## References

- `docs/PROJECT_KERNEL.md`
- `docs/AGENT-FLOWS.md`
- `docs/adr/ADR-0044-research08-d1-conforms-to-acknowledged-sos.md`
- `docs/adr/ADR-0050-cross-repo-governance-and-bifrost-client-repo.md`
- `docs/adr/ADR-0051-episode-as-ontological-primitive.md`
- `docs/adr/ADR-0054-episode-resolution-engine-is-a-mimer-organ.md`
- `docs/HEIMDAL/CAPABILITY_CHARTER.md`
- `docs/BIFROST/APP_TOPOLOGY_AND_PLATFORMS.md`
- `docs/DECISION_RECEIPT_LOG/README.md`
- `docs/KNOWLEDGE_ACQUISITION/README.md`
- `docs/EPISODE_RESOLUTION_ENGINE/README.md`
- `docs/contracts/MIMER_CLIENT_CONTRACT.md`
- `docs/CONCEPTS/COGNITIVE_ONTOLOGY.md`
- `docs/CONCEPTS/USER_NEEDS_MODEL.md`
- `docs/CONCEPTS/COMMITMENT_LAYER_CONTRACT.md`
- `docs/CONCEPTS/AGENT_ONTOLOGY_CONTRACT.md`
- `docs/CONCEPTS/STATE_AXES_CONTRACT.md`
- `docs/CONCEPTS/TRUST_SEMANTICS_CONTRACT.md`
- `docs/CONCEPTS/MIRROR_RECEIPT_DECISION.md`
- Zhang, J. & Norman, D. A. (1994). [Representations in Distributed Cognitive Tasks](https://pages.ucsd.edu/~scoulson/203/zhang.pdf)
- Kirsh, D. & Maglio, P. (1994). [On Distinguishing Epistemic from Pragmatic Action](https://philpapers.org/archive/KIRODE.pdf)
- Zimmerman, B. J. (2002). [Becoming a Self-Regulated Learner: An Overview](https://mathedseminar.pbworks.com/w/file/fetch/94760840/Zimmerman_-_2002_-_Becoming_a_SelfRegulated_Learner_An_Overview.pdf)

## Companion UI converse handoff update (2026-05-03)

Converse interaction design handoff materials are now available at `companion-ui/design_handoff/2026-05-03-converse/`.
The handoff reinforces the document-first Converse behavior: vault note remains primary, dialogue operates as a secondary rail/sheet, and suggestion moments are staged for explicit user action.
That direction is no longer handoff-only: a bounded implementation now exists in `companion-ui/companion-app/` with rail-state geometry, thread/composer states, the staged suggestion moment (apply/discard intents, mirrored proposal identity cues, and dimmed non-focused region), the session-drawer/portrait-sheet interaction slices, a read-only real-note workspace shell, and confirm-response artifact refresh delivered by PRs #745, #746, #750, #762, #1069, and #1070. The supporting runtime path now exposes `GET /api/artifacts/note` for read-only artifact hydration and `POST /api/panel/confirm` for explicit governed panel confirmation.

## Vault Browser as orientation surface

The Companion UI vault browser is the human-first navigation and orientation surface over the vault for the reorient/find/return-to-context flows. Its long-term capability contract — concepts (`VaultArtifact`, `VaultView`, `VaultQuery`, `VaultRelation`, `VaultActivity`, `VaultHealth`, `VaultAction`, `VaultProposal`, `VaultReceipt`), action-mode boundary, MLP-versus-future scope, and non-goals — is owned by `docs/VAULT_BROWSER_CAPABILITY_CONTRACT.md`. Current shipped behavior is bounded as `Vault Browser MLP v0`: read-only Markdown enumeration with deterministic title/path filtering, active-vault identity, empty/error/identity-unavailable states, and note selection into the Companion workspace. When a browse cap applies, the retained subset is deterministic: lexicographically smallest matching note paths are preserved. The browser is a projection layer; the vault and Markdown/frontmatter remain the human control surface. Per the topology authority decision in `docs/CONCEPTS/VAULT_TOPOLOGY_CONTRACT.md` and #1488, current browser `zone` posture is frontmatter-preferred with path-derived fallback over the active vault; topology-derived zones remain deferred projection material until a future issue defines source, provenance, degradation, and visible ranking/filter semantics.

The System Entry Point work now gives these flows a declared shell substrate: the system can render cold start, re-entry, and active-document states explicitly; return-to-context can use the latency-ladder treatment; and command/capture/memory/receipts/system-map/guidance/settings overlays return to the document anchor instead of becoming separate apps. Parent #1782 closed through #1795 validation, but this remains a composed Companion UI capability rather than a claim that every planned shell idea is shipped: source-peek presentation, posture emphasis switching, and the context lane / place band remain unshipped follow-ups.

Commitment surfacing now supports the `Support commitments and action` flow as a read-only Companion
projection: durable vault-backed commitment artifacts can be queried into the workspace and rendered
with next-action, waiting, and review-return distinctions plus provenance/freshness cues. This is
orientation support, not commitment execution: mutation, reminders, automatic closure, and proactive
commitment reach-out remain governed follow-up work.

## Companion Niflheim dev UAT workspace update check

For Niflheim dev UAT, Companion workspace update capability must be visible as runtime-declared state before mutation testing proceeds:
- the runtime safety strip must declare workspace update availability as `available` or `disabled`
- disabled state must remain non-mutating in the UI (no active body-update composer)
- workspace update capability is scoped to active-note body updates and must not authorize governance-bearing actions

## Companion Niflheim dev UAT active note body update check

For Niflheim dev UAT, active-note body updates in Companion workspace must stay bounded and guarded:
- entering the active-note body update flow must be explicit and note-local
- update attempts must be scoped to the active note path only
- target paths must resolve to Markdown note files (`.md`) before any write occurs
- successful updates must preserve frontmatter, including UUID, trust and original line endings, byte for byte
- if the editor cannot identify the metadata boundary safely or the replacement introduces frontmatter, the update must fail and leave the note unchanged
- reopening or saving an unchanged note with CRLF or CR line endings must not report a conflict. An edit based on stale content must still fail
- blocked updates must show a clear guard reason (for example WriteGuard or capability disabled)
- failed updates must show a clear failure state distinct from blocked
- blocked/failed update attempts must preserve loaded workspace context so the note and status surfaces remain visible
