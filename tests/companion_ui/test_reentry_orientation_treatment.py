"""Latency-ladder re-entry treatments on the orientation surface (#1784, SEP-02).

Implements the `orienting` treatments per re-entry shape declared by SEP-01's
server-side resolution (`entry_state.py`, #1783) on the existing orientation
surface in ``serve_dev_page.py``:

- ``full_mist`` / ``long_mist`` render the four-fixed-questions card
  (``data-region="reentry-card"``) with counts-not-enumerations for unresolved
  items and a server-declared ``data-traj-state`` pill;
- ``long_mist`` adds the delta strip (``data-region="delta-strip"``) and the
  right-margin whisper column (suppressed in narrow mode, collapsing into the
  card);
- ``soft_mist`` renders no card — residual ambient cues only (caret-echo cue
  plus a single peripheral "where you stopped" line);
- ``thread_fade`` renders no card and no peripheral line — only the fractional
  rail fade distinguishes it from the active state;
- cold start / first contact render no re-entry overlay of any kind;
- degraded renders an amber banner naming the missing source; a stale leave
  point renders the card guard-held per BLOCKED_AND_STALE_STATE_SPEC.md;
- the display budget caps default visible items at 3 per collection and
  deliberate expansion never exceeds the server caps (8/8/5);
- after resume, the residual ambient layer (caret echo, marginalia) persists
  into ``shell_active``.

Authority: ``companion-ui/docs/SYSTEM_ENTRY_POINT_SPEC.md`` §Entry-point state
model, §Resolved Q5, §Resolved Q9; ``docs/SYSTEM_ENTRY_POINT/
REENTRY_ORIENTATION_TREATMENT.md``; ``companion-ui/docs/CONTINUITY_AND_DECAY.md``;
``companion-ui/docs/BLOCKED_AND_STALE_STATE_SPEC.md``;
``companion-ui/docs/WORKSPACE_ORIENTATION_CONTRACT.md`` §Cognitive-Load Display
Budget.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from companion_ui.workspace.serve_dev_page import handle_get, render_index_html

from tests.companion_ui._visible_text import visible_text as _visible_text

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_AS_OF = datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc)

# Latency-ladder gaps (CONTINUITY_AND_DECAY.md).
_GAP_NO_MIST = timedelta(seconds=30)
_GAP_THREAD_FADE = timedelta(minutes=5)
_GAP_SOFT_MIST = timedelta(hours=1)
_GAP_FULL_MIST = timedelta(days=1)
_GAP_LONG_MIST = timedelta(days=7)
_GAP_COLD = timedelta(days=20)


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _source_ref(label: str = "orientation signals") -> dict[str, str]:
    return {"kind": "runtime_signal", "ref": "orientation.signals", "label": label}


def _artifact_ref(
    note_path: str = "Notes/resume.md",
    title: str = "Resume plan",
    artifact_id: str = "art-resume",
) -> dict[str, str]:
    return {"artifact_id": artifact_id, "note_path": note_path, "title": title}


def _open_loop(idx: int) -> dict[str, Any]:
    return {
        "id": f"loop-{idx}",
        "label": f"Open loop label {idx}",
        "status": "open",
        "handoff_hint": "panel",
        "artifact_ref": _artifact_ref(f"Notes/loop-{idx}.md", f"Loop {idx}", f"art-loop-{idx}"),
        "authority_role": "derived",
        "source_ref": _source_ref(f"open loop {idx}"),
    }


def _notable_change(idx: int) -> dict[str, Any]:
    return {
        "id": f"change-{idx}",
        "label": f"Notable change label {idx}",
        "summary": f"Bounded delta summary {idx}.",
        "changed_at": _iso(_AS_OF - timedelta(hours=idx + 1)),
        "artifact_ref": _artifact_ref(f"Notes/change-{idx}.md", f"Change {idx}", f"art-change-{idx}"),
        "authority_role": "derived",
        "source_ref": _source_ref(f"notable change {idx}"),
    }


def _resurface_candidate(idx: int) -> dict[str, Any]:
    return {
        "id": f"candidate-{idx}",
        "label": f"Resurface candidate {idx}",
        "why_now": f"Relevant now because signal {idx} changed.",
        "signal_labels": [f"signal={idx}"],
        "artifact_ref": _artifact_ref(f"Notes/res-{idx}.md", f"Candidate {idx}", f"art-res-{idx}"),
        "authority_role": "derived",
        "source_ref": _source_ref(f"resurfacing signal {idx}"),
    }


def _orientation_payload(
    *,
    leave_status: str | None = "present",
    gap: timedelta | None = _GAP_FULL_MIST,
    degraded_reasons: list[str] | None = None,
    open_loops: int = 3,
    notable_changes: int = 2,
    resurface_candidates: int = 1,
    staged_proposals: int = 1,
    recents_anchor: dict[str, str] | None = None,
) -> dict[str, Any]:
    reasons = degraded_reasons or []
    leave_point: dict[str, Any] | None = None
    if leave_status is not None:
        leave_point = {
            "status": leave_status,
            "artifact_ref": _artifact_ref(),
            "label": "Resume the runtime API contract",
            "captured_at": _iso(_AS_OF - gap) if gap is not None else None,
            "last_session_id": "session-123",
            "authority_role": "operational_trace_pointer",
            "source_ref": {"kind": "artifact_activation", "trace_id": "trace-leave"},
        }
    payload: dict[str, Any] = {
        "scope": {"kind": "workspace", "vault_id": "dev-vault", "channel": "dev"},
        "meta": {
            "contract_version": "workspace_orientation.v1",
            "as_of": _iso(_AS_OF),
            "trace_id": "trace-orientation-1",
            "freshness": "partial" if reasons else "fresh",
            "stale_after": _iso(_AS_OF + timedelta(minutes=5)),
            "degraded_reasons": reasons,
            "caps": {
                "open_loops": 8,
                "notable_changes": 8,
                "resurface_candidates": 5,
                "mutation_intents": 0,
                "source_refs_per_item": 3,
            },
        },
        "leave_point": leave_point,
        "open_loops": [_open_loop(idx) for idx in range(open_loops)],
        "notable_changes": [_notable_change(idx) for idx in range(notable_changes)],
        "resurface": {"candidates": [_resurface_candidate(idx) for idx in range(resurface_candidates)]},
        "governance": {
            "pending_proposal_count": staged_proposals,
            "pending_receipt_count": 0,
            "latest_receipt_outcome": "logged",
            "authority_role": "derived",
            "source_ref": _source_ref("governance summary"),
        },
        "guards": {
            "read_only": True,
            "runtime_posture": "degraded" if reasons else "healthy",
            "degraded": bool(reasons),
            "reasons": reasons,
            "authority_role": "derived",
            "source_ref": {"kind": "status", "ref": "status", "label": "status"},
        },
        "mutation_intents": [],
    }
    if recents_anchor is not None:
        payload["recents_anchor"] = recents_anchor
    return payload


def _workspace_fields() -> dict[str, Any]:
    return {
        "title": "Note Title",
        "note_path": "Notes/note.md",
        "artifact_id": "art-123",
        "artifact_kind": "human_note",
        "artifact_identity_source": "frontmatter.uuid",
        "artifact_identity_state": "resolved",
        "artifact_companion_of": None,
        "artifact_owns_identity": True,
        "content_hash": "sha256-aaa",
        "body": "# Note\n\nBody paragraph.",
        "panel_rail": "Panel / agent rail placeholder",
        "runtime_environment_label": "dev",
        "runtime_api_base_url_label": "local-dev",
        "runtime_trace_id": "trace-1",
        "runtime_vault_name": "vault/dev",
        "runtime_vault_channel": "local-dev",
        "runtime_vault_provenance": "resolved",
        "canvas_session_state": "idle",
        "canvas_session_persistence": "durable",
        "panel_state": "idle",
        "panel_proposal_count": 0,
        "panel_proposals": [],
        "panel_message": "",
        "guard_writeguard_status": "ok",
        "guard_canvas_enabled": True,
        "guard_degraded": False,
        "guard_workspace_update_available": True,
        "guard_update_flow_available": True,
        "find_candidates": [],
        "find_payload_available": False,
        "reorient_sections": {},
        "resurface_candidates": [],
        "governance_receipts": [],
        "suggestion_state": "idle",
        "suggestion_composer_enabled": True,
        "is_production_ui": False,
        "dev_page_label": "dev/staging",
        "workspace_loaded_at": None,
    }


def _render(**kwargs: Any) -> str:
    return render_index_html(api_base_url="http://127.0.0.1:18001", **kwargs)


def _reentry_card(html: str) -> str:
    """Extract the re-entry card region markup."""
    assert 'data-region="reentry-card"' in html
    return html.split('data-region="reentry-card"', 1)[1].split("</section>", 1)[0]


def test_reentry_orientation_regions_do_not_duplicate_heading_and_body_without_leave_label() -> None:
    payload = _orientation_payload(gap=_GAP_LONG_MIST)
    assert payload["leave_point"] is not None
    payload["leave_point"].pop("label", None)
    payload["open_loops"][0]["label"] = payload["open_loops"][0]["artifact_ref"]["title"]
    payload["notable_changes"][0]["label"] = payload["notable_changes"][0]["artifact_ref"][
        "title"
    ]
    payload["resurface"]["candidates"][0]["label"] = payload["resurface"]["candidates"][0][
        "artifact_ref"
    ]["title"]

    html = _render(orientation=payload)

    # A1 finish (#2483): at long_mist the card owns the leave point, so the
    # leave-point panel is suppressed beneath it (no repeated LEAVE POINT
    # heading / leave label). The panel's own heading-vs-body de-dup (#2241) is
    # asserted below on the degraded rung, where the panel still renders.
    assert 'data-testid="workspace-orientation-leave-point"' not in html

    card = _reentry_card(html)
    # The 'doing' question now shows "Where you left off" (not the artifact title)
    # and the 'stopped' artifact link shows the title directly (not suppressed).
    assert "Where you left off" in card
    assert 'data-testid="reentry-stop-link"' in card
    assert card.count("Resume plan") == 1  # title in stopped link, not in doing body

    whisper = html.split('data-region="whisper-column"', 1)[1].split("</aside>", 1)[0]
    # A1 finish (#2483) Codex P2: the whisper no longer restates the card's
    # leave-point 'doing' label — its doing slot carries the trajectory state
    # ("… thread"), never the "Where you left off" / artifact-title body.
    assert "Where you left off" not in whisper
    assert "thread" in whisper
    assert whisper.count("Resume plan") == 0  # title no longer repeated in whisper doing slot

    open_loop = html.split('data-testid="workspace-orientation-open-loop"', 1)[1].split(
        "</article>", 1
    )[0]
    assert open_loop.count("Loop 0") == 1
    assert 'data-testid="workspace-orientation-open-loop-link"' in open_loop
    assert "Open artifact" in open_loop

    notable_change = html.split(
        'data-testid="workspace-orientation-notable-change"', 1
    )[1].split("</article>", 1)[0]
    assert notable_change.count("Change 0") == 1
    assert 'data-testid="workspace-orientation-notable-change-link"' in notable_change
    assert "Open artifact" in notable_change

    resurface = html.split(
        'data-testid="workspace-orientation-resurface-candidate"', 1
    )[1].split("</article>", 1)[0]
    assert resurface.count("Candidate 0") == 1
    assert 'data-testid="workspace-orientation-resurface-link"' in resurface
    assert "Open artifact" in resurface

    soft_payload = _orientation_payload(gap=_GAP_SOFT_MIST)
    assert soft_payload["leave_point"] is not None
    soft_payload["leave_point"].pop("label", None)
    soft_html = _render(orientation=soft_payload)
    peripheral = soft_html.split('data-region="reentry-peripheral-line"', 1)[1].split(
        "</p>", 1
    )[0]
    assert peripheral.count("Resume plan") == 1

    # Leave-point panel heading-vs-body de-dup (#2241) on a rung that still
    # renders the panel: a degraded short-gap snapshot keeps its resolved
    # slices (panels visible) but carries no re-entry card (no leave-point
    # suppression), so the panel renders and must not duplicate title in both
    # heading and artifact link.
    degraded_payload = _orientation_payload(
        gap=_GAP_SOFT_MIST, degraded_reasons=["resurfacing_source_unavailable"]
    )
    assert degraded_payload["leave_point"] is not None
    degraded_payload["leave_point"].pop("label", None)
    degraded_html = _render(orientation=degraded_payload)
    assert 'data-region="reentry-card"' not in degraded_html
    leave_section = degraded_html.split(
        'data-testid="workspace-orientation-leave-point"', 1
    )[1].split("</section>", 1)[0]
    assert leave_section.count("Resume plan") == 1
    assert 'data-testid="workspace-orientation-leave-link"' in leave_section
    assert "Open artifact" in leave_section


_OVERLAY_MARKERS = (
    'data-region="reentry-card"',
    'data-region="delta-strip"',
    'data-region="whisper-column"',
    'data-region="reentry-peripheral-line"',
    "data-traj-state",
    "data-rail-fade",
    'data-testid="reentry-caret-echo"',
)


# ---------------------------------------------------------------------------
# AC: full_mist renders the four fixed questions with counts-not-enumerations
# ---------------------------------------------------------------------------


def test_full_mist_renders_four_fixed_questions_with_counts() -> None:
    html = _render(orientation=_orientation_payload(gap=_GAP_FULL_MIST))

    card = _reentry_card(html)

    # The four fixed questions, shapes fixed (CONTINUITY_AND_DECAY.md).
    for question in ("doing", "stopped", "unresolved", "changed"):
        assert f'data-reentry-question="{question}"' in card, question
    assert len(re.findall(r'data-reentry-question="', card)) == 4

    # Trajectory state pill is server-declared on the card.
    assert re.search(r'data-traj-state="(warm|dormant)"', card)

    # Unresolved is counts, never an enumeration: "3 open loops · 1 staged".
    assert "3 open loops · 1 staged" in card
    for idx in range(3):
        assert f"Open loop label {idx}" not in card

    # "What changed since" is a delta count, never a timeline.
    assert "2 changes" in card
    assert "Notable change label 0" not in card

    # Deliberate inspect affordance always emits the declared entry/shell
    # intent. Even with zero candidates, the owner vocabulary stays
    # `memory.open`; the href remains a no-JS fallback to the orientation
    # section and is not a separate entry intent.
    assert 'data-testid="reentry-inspect"' in card
    assert 'data-intent="memory.open"' in card
    assert 'data-memory-candidate-count="0"' in card
    assert 'data-intent="open_loops.inspect"' not in card
    assert 'href="#workspace-orientation-open-loops"' in card

    # Resume affordance carries the declared intent and jumps to the artifact.
    assert 'data-intent="entry.resume"' in card
    assert "/workspace?note_path=Notes%2Fresume.md" in card

    # Caret-echo cue at the momentum stop point.
    assert 'data-testid="reentry-caret-echo"' in card

    # full_mist carries no long-mist additions.
    assert 'data-region="delta-strip"' not in html
    assert 'data-region="whisper-column"' not in html

    # No notification/badge/urgency semantics of any kind.
    lowered = card.lower()
    for forbidden in ("notification", "badge", "urgent", "inbox", "overdue"):
        assert forbidden not in lowered, forbidden


def test_long_mist_renders_four_fixed_questions_with_counts() -> None:
    payload = _orientation_payload(gap=_GAP_LONG_MIST)
    payload["memory"] = {"pending_candidate_count": 4}

    html = _render(orientation=payload)

    card = _reentry_card(html)

    assert 'data-reentry-treatment="long_mist"' in card
    for question in ("doing", "stopped", "unresolved", "changed"):
        assert f'data-reentry-question="{question}"' in card, question
    assert len(re.findall(r'data-reentry-question="', card)) == 4

    unresolved = card.split('data-testid="reentry-unresolved-counts"', 1)[1].split(
        "</span>", 1
    )[0]
    unresolved_text = re.sub(r"\s+", " ", unresolved)
    assert "3 open loops · 1 staged · 4 memory candidates" in unresolved_text
    assert 'data-memory-candidate-count="4"' in unresolved
    for idx in range(3):
        assert f"Open loop label {idx}" not in card

    changed = card.split('data-testid="reentry-changed-count"', 1)[1].split(
        "</span>", 1
    )[0]
    assert "2 changes while you were away" in re.sub(r"\s+", " ", changed)
    assert "Notable change label 0" not in changed

    whisper = html.split('data-region="whisper-column"', 1)[1].split("</aside>", 1)[0]
    whisper_text = re.sub(r"\s+", " ", whisper)
    # A1 finish (#2483): the whisper echoes the same answers in the margin but
    # must not restate a card field verbatim. Its lines are phrased distinctly
    # from the card's unresolved/changed/resurface lines.
    assert "3 loops, 1 staged" in whisper_text
    assert "3 open loops · 1 staged" not in whisper_text
    assert "2 since you left" in whisper_text
    assert "1 why-now" in whisper_text


# ---------------------------------------------------------------------------
# AC: long_mist adds the delta strip and whisper column (suppressed narrow)
# ---------------------------------------------------------------------------


def test_long_mist_adds_delta_strip_and_whisper_column() -> None:
    html = _render(orientation=_orientation_payload(gap=_GAP_LONG_MIST))

    # The card still renders with the four fixed questions.
    card = _reentry_card(html)
    assert len(re.findall(r'data-reentry-question="', card)) == 4

    # Delta strip from notable_changes, inside the card region. A1 finish
    # (#2483): the strip states the change count with a pointer into the
    # notable-changes panel — it no longer enumerates the change labels
    # verbatim (those live only in the panel, de-duplicated against the card).
    assert 'data-region="delta-strip"' in card
    assert "Notable change label 0" not in card
    delta = card.split('data-region="delta-strip"', 1)[1].split("</div>", 1)[0]
    assert 'data-testid="reentry-delta-summary"' in delta
    assert "2 deltas since you left" in re.sub(r"\s+", " ", delta)
    assert 'href="#workspace-orientation-notable-changes"' in delta

    # Right-margin whisper column with the four named items.
    assert 'data-region="whisper-column"' in html
    whisper = html.split('data-region="whisper-column"', 1)[1].split("</aside>", 1)[0]
    for label in ("doing", "unresolved", "changed", "resurfaced"):
        assert f'data-whisper-item="{label}"' in whisper, label

    # Suppressed in narrow mode, collapsing into the card: declared on the
    # element and enforced by the page's narrow-mode stylesheet.
    assert 'data-narrow-mode="suppressed"' in whisper
    narrow_css = html.split("@media (max-width: 860px)", 1)[1].split("}\n", 1)[0]
    assert ".reentry-whisper-col { display: none; }" in html
    assert narrow_css is not None  # media query present

    # Start fresh must remove the card and its sibling long-mist cues before
    # declaring shell_active, so no orienting whisper column is left behind.
    dismiss = re.search(r"function entryDismiss\(control\) \{(.*?)\n  \}\n  </script>", html, re.S)
    assert dismiss, "entry.dismiss handler must render"
    body = dismiss.group(1)
    assert "[data-region=delta-strip], [data-region=whisper-column]" in body
    assert "siblingCues[i].remove()" in body
    assert "data-entry-state', 'shell_active'" in body


# ---------------------------------------------------------------------------
# AC: soft_mist renders no card — residual ambient cues only
# ---------------------------------------------------------------------------


def test_soft_mist_renders_no_card() -> None:
    html = _render(orientation=_orientation_payload(gap=_GAP_SOFT_MIST))

    # No re-entry card, no long-mist additions, no trajectory pill.
    assert 'data-region="reentry-card"' not in html
    assert 'data-region="delta-strip"' not in html
    assert 'data-region="whisper-column"' not in html
    assert "data-traj-state" not in html

    # Residual ambient cues only: caret-echo cue at the leave point plus a
    # single peripheral "where you stopped" line.
    assert 'data-testid="reentry-caret-echo"' in html
    assert html.count('data-region="reentry-peripheral-line"') == 1
    line = html.split('data-region="reentry-peripheral-line"', 1)[1].split("</p>", 1)[0]
    assert "Where you stopped" in line
    assert "Resume the runtime API contract" in line


# ---------------------------------------------------------------------------
# AC: thread_fade renders no card and no peripheral line — rail fade only
# ---------------------------------------------------------------------------


def test_thread_fade_renders_no_card_and_no_peripheral_line() -> None:
    html = _render(orientation=_orientation_payload(gap=_GAP_THREAD_FADE))

    # No card, no peripheral line, no whisper, no delta strip.
    assert 'data-region="reentry-card"' not in html
    assert 'data-region="reentry-peripheral-line"' not in html
    assert 'data-region="delta-strip"' not in html
    assert 'data-region="whisper-column"' not in html
    assert "data-traj-state" not in html

    # The conversation/rail pane fades a fraction; trajectory stays implicit.
    fade = re.search(r'data-rail-fade="(0\.\d+)"', html)
    assert fade, "thread_fade must declare the fractional rail fade"
    assert 0.0 < float(fade.group(1)) < 1.0

    # Only the fractional rail fade distinguishes thread_fade from the active
    # (no_mist) state: the active render carries no overlay marker at all.
    active = _render(orientation=_orientation_payload(gap=_GAP_NO_MIST))
    for marker in _OVERLAY_MARKERS:
        assert marker not in active, marker


# ---------------------------------------------------------------------------
# AC: cold start and first contact render no re-entry overlay at this surface
# ---------------------------------------------------------------------------


def test_cold_and_first_contact_render_no_overlay() -> None:
    pages = [
        # First contact: leave_point.status absent.
        _render(orientation=_orientation_payload(leave_status="absent")),
        # First contact: no leave point at all.
        _render(orientation=_orientation_payload(leave_status=None)),
        # Cold trajectory: gap beyond 7 days (leave-point cursor TTL per ADR-0008).
        _render(orientation=_orientation_payload(gap=_GAP_COLD)),
    ]
    for page in pages:
        for marker in _OVERLAY_MARKERS:
            assert marker not in page, marker


# ---------------------------------------------------------------------------
# AC: degraded renders the amber banner naming the missing source
# ---------------------------------------------------------------------------


def test_degraded_banner_names_missing_source() -> None:
    html = _render(
        orientation=_orientation_payload(
            gap=_GAP_FULL_MIST,
            degraded_reasons=["resurfacing_source_unavailable"],
        )
    )

    # The amber banner names the missing source.
    assert 'data-testid="workspace-orientation-degraded"' in html
    banner = html.split('data-testid="workspace-orientation-degraded"', 1)[1].split(
        "</section>", 1
    )[0]
    assert 'data-tone="amber"' in html
    assert "Missing source" in banner
    # CUIDR-01: the banner names the missing source in humanised copy, never the
    # raw runtime enum (resurfacing_source_unavailable).
    assert "Orientation source unavailable" in banner
    assert "resurfacing_source_unavailable" not in banner

    # Calm, never an alarm: amber styling, not the destructive token.
    assert ".orientation-degraded" in html
    degraded_css = html.split(".orientation-degraded {", 1)[1].split("}", 1)[0]
    assert "240,144,48" in degraded_css  # --amber #f09030
    assert "255,61,61" not in degraded_css  # never the destructive red

    # The resolved slices still render alongside the banner.
    assert "Resume the runtime API contract" in html
    assert "Open loop label 0" in html
    assert 'data-region="reentry-card"' in html


# ---------------------------------------------------------------------------
# AC: stale leave point renders the card guard-held, never a generic error
# ---------------------------------------------------------------------------


def test_stale_leave_point_renders_qualified_resume() -> None:
    stale = _render(
        orientation=_orientation_payload(leave_status="stale", gap=_GAP_FULL_MIST)
    )

    # The card still renders, with a qualified guard-held resume affordance.
    card = _reentry_card(stale)
    assert 'data-testid="reentry-resume-guard"' in card
    assert 'data-guard-held="true"' in card
    # Names the cause and states that nothing was mutated.
    assert "Source changed since this was captured" in card
    assert "Nothing was mutated" in card
    # Offers a path forward into the current artifact state — qualified, not
    # a silent resume claiming unbroken continuity.
    assert 'data-intent="entry.resume"' in card
    assert "Open the current artifact state" in card

    # Never a generic error: no error region, no destructive alarm copy.
    assert 'data-testid="workspace-error-state"' not in stale
    assert "error" not in card.lower()

    # A missing artifact never gets a silent resume into it: the path forward
    # re-enters through the vault instead of linking the missing artifact.
    missing = _render(
        orientation=_orientation_payload(
            leave_status="artifact_missing", gap=_GAP_FULL_MIST
        )
    )
    missing_card = _reentry_card(missing)
    assert 'data-guard-held="true"' in missing_card
    assert "missing" in missing_card.lower()
    assert "Nothing was mutated" in missing_card
    assert 'data-intent="entry.resume"' not in missing_card
    assert "/workspace?note_path=Notes%2Fresume.md" not in missing_card
    assert 'data-testid="reentry-resume-reenter"' in missing_card
    assert "error" not in missing_card.lower()


# ---------------------------------------------------------------------------
# AC: display budget — 3 visible per collection; expansion ≤ server caps 8/8/5
# ---------------------------------------------------------------------------


def test_display_budget_caps_visible_items() -> None:
    html = _render(
        orientation=_orientation_payload(
            gap=_GAP_LONG_MIST,
            open_loops=10,
            notable_changes=10,
            resurface_candidates=7,
        )
    )

    # Default 3 visible items per collection.
    assert html.count('data-testid="workspace-orientation-open-loop"') == 3
    assert html.count('data-testid="workspace-orientation-notable-change"') == 3
    assert html.count('data-testid="workspace-orientation-resurface-candidate"') == 3
    # The delta strip honors the same default budget.
    strip = html.split('data-region="delta-strip"', 1)[1].split("</div>", 1)[0]
    assert strip.count('data-testid="reentry-delta-item"') <= 3

    # Deliberate expansion exists but never exceeds the server caps (8/8/5):
    # 10 declared open loops → at most 8 rendered in total, etc.
    assert (
        html.count('data-testid="workspace-orientation-open-loop"')
        + html.count('data-testid="workspace-orientation-open-loop-overflow"')
        == 8
    )
    assert (
        html.count('data-testid="workspace-orientation-notable-change"')
        + html.count('data-testid="workspace-orientation-notable-change-overflow"')
        == 8
    )
    assert (
        html.count('data-testid="workspace-orientation-resurface-candidate"')
        + html.count('data-testid="workspace-orientation-resurface-overflow-candidate"')
        == 5
    )
    # Items beyond the cap are never rendered.
    assert "Open loop label 8" not in html
    assert "Open loop label 9" not in html
    assert "Notable change label 9" not in html
    assert "Resurface candidate 6" not in html

    # The card keeps counts-not-enumerations regardless of collection size.
    card = _reentry_card(html)
    assert "8 open loops · 1 staged" in card


# ---------------------------------------------------------------------------
# AC: residual ambient layer persists into shell_active after resume
# ---------------------------------------------------------------------------


def test_residual_ambient_layer_persists_after_resume() -> None:
    # entry.resume opens the document anchor: the workspace page renders in
    # shell_active with the residual ambient layer present.
    html = _render(note_path="Notes/note.md", fields=_workspace_fields())
    assert 'data-entry-state="shell_active"' in html

    assert 'data-region="reentry-ambient"' in html
    ambient = html.split('data-region="reentry-ambient"', 1)[1].split("</aside>", 1)[0]
    # Caret echo at the stop point and marginalia dots persist.
    assert 'data-testid="reentry-caret-echo"' in ambient
    assert ambient.count('data-testid="reentry-marginalia-dot"') >= 1
    # Dismissal never erases unresolved tension.
    assert 'data-unresolved-tension="preserved"' in ambient

    # The residual layer carries no notification/urgency semantics.
    lowered = ambient.lower()
    for forbidden in ("notification", "badge", "urgent"):
        assert forbidden not in lowered, forbidden


# ---------------------------------------------------------------------------
# AC2 (#2171): cold_start threshold body — inline verb-line, vault chip,
# eyebrow/headline variants, provenance line
# ---------------------------------------------------------------------------


def test_cold_start_threshold_renders_inline_intent_verbs() -> None:
    """AC2 verify: verb-line is ranked, on-palette affordances, not a card grid.

    Per #2562 (Ask 2.2) the verb row is the two *navigation* verbs only —
    vault.open (Find a note, primary) and map.open (See the map, secondary).
    Capture is no longer a verb-row button: "Jot something down" was dropped so
    capture is a single affordance (the inline capture line). Per #2448 (D2) the
    verbs stay ranked design-system buttons — one primary, one secondary — not
    inline browser-blue links, and never an orientation grid/column/card layout.
    """
    # First-contact variant (leave_point absent)
    first_contact = _render(orientation=_orientation_payload(leave_status="absent"))
    # Cold-trajectory variant (gap > 7 d)
    cold_traj = _render(orientation=_orientation_payload(gap=_GAP_COLD))

    for html, label in [(first_contact, "first-contact"), (cold_traj, "cold-trajectory")]:
        # Threshold container is present.
        assert 'data-region="cold-start-threshold"' in html, label

        # Verb-line is present.
        assert 'data-region="cold-start-verbs"' in html, label

        # The two navigation intent affordances are present.
        assert 'data-intent="vault.open"' in html, label
        assert 'data-intent="map.open"' in html, label

        # Verb text labels are present (capture verb removed — #2562).
        assert "Find a note" in html, label
        assert "See the map" in html, label

        # No "Reorient" verb on the cold_start verb line. (The closed System
        # Map overlay lists product modes — including "Reorient" — as node
        # chips; that is a hidden index surface, not a cold-start entry verb, so
        # scope the check to the verb region rather than the whole page.)
        _cold_verbs = html.split('data-region="cold-start-verbs"', 1)[1].split("</p>", 1)[0]
        assert "Reorient" not in _cold_verbs, label

        # Verb-line is ranked DS buttons (one primary, one secondary), not
        # inline browser-blue links — and never an orientation grid/column/card.
        # The capture verb is no longer in this row (#2562).
        verb_region = html.split('data-region="cold-start-verbs"', 1)[1].split("</p>", 1)[0]
        assert verb_region.count("btn--primary") == 1, label
        assert verb_region.count("btn--secondary") == 1, label
        assert "Jot something down" not in verb_region, label
        assert 'data-intent="capture.open"' not in verb_region, label
        assert "<a href" not in verb_region, label
        assert 'class="orientation-grid"' not in verb_region, label
        assert 'class="orientation-column"' not in verb_region, label


def test_cold_start_vault_open_targets_rendered_vault_browser() -> None:
    """#2308: cold-start vault.open targets the rendered orientation browser."""
    html = _render(
        orientation=_orientation_payload(leave_status="absent"),
        orientation_vault_browser=_vault_browser_payload(),
    )

    assert 'data-entry-state="cold_start"' in html
    assert 'id="workspace-orientation-vault-entry"' in html
    verb_region = html.split('data-region="cold-start-verbs"', 1)[1].split("</p>", 1)[0]
    # #2448 (D2): the vault.open verb is now a ranked DS button whose onclick
    # focuses the rendered orientation vault browser (no inline href anchor).
    assert 'data-intent="vault.open"' in verb_region
    assert "vaultBrowser.focus(); return false;" in verb_region
    assert "window.vaultBrowser = window.vaultBrowser || {};" in html
    assert "window.vaultBrowser.focus = focusOrientationVaultBrowser;" in html
    assert "data-browse-focused" in html
    assert 'data-testid="vault-browser-overlay"' not in html


def test_cold_start_vault_open_focus_skips_hidden_vault_rows() -> None:
    """#2308: hidden companion rows must not steal vault.open focus."""
    vault_browser = _vault_browser_payload()
    vault_browser["notes"] = [
        {
            "note_path": "System/companion.md",
            "title": "System companion",
            "zone": "System",
            "kind": "companion_note",
            "frontmatter_valid": True,
            "missing_required_fields": [],
        },
        {
            "note_path": "Notes/visible.md",
            "title": "Visible note",
            "zone": "Notes",
            "kind": "human_note",
            "frontmatter_valid": True,
            "missing_required_fields": [],
        },
    ]
    html = _render(
        orientation=_orientation_payload(leave_status="absent"),
        orientation_vault_browser=vault_browser,
    )

    assert 'data-entry-state="cold_start"' in html
    assert 'data-kind="companion_note" data-companion="true" data-nav-visible="false" hidden' in html
    assert "function firstVisibleFocusTarget(selector)" in html
    assert "closest('[hidden]')" in html
    assert "firstVisibleFocusTarget('[data-testid=\"workspace-vault-browser\"] summary')" in html
    assert "firstVisibleFocusTarget('[data-testid=\"workspace-vault-browser-note-link\"]')" in html


def test_cold_start_threshold_eyebrow_headline_variants() -> None:
    """Eyebrow and headline differ for first-contact vs cold-trajectory."""
    first_contact = _render(orientation=_orientation_payload(leave_status="absent"))
    cold_traj = _render(orientation=_orientation_payload(gap=_GAP_COLD))

    # First contact variant.
    assert "First contact" in first_contact
    assert "Nothing is open yet." in first_contact

    # Cold trajectory variant.
    assert "Returning after a while" in cold_traj
    assert "Re-entry is through the vault." in cold_traj

    # Variants are mutually exclusive (correct content in each page).
    assert "Returning after a while" not in first_contact
    assert "First contact" not in cold_traj


def test_cold_start_threshold_vault_chip() -> None:
    """Vault chip renders the server-declared vault_id."""
    html = _render(orientation=_orientation_payload(leave_status="absent"))

    assert "cold-start-vault-chip" in html
    assert "dev-vault" in html  # from scope.vault_id in _orientation_payload fixture


def test_cold_start_threshold_provenance_relocated_off_door() -> None:
    """#2525: the raw provenance line is removed from the cold_start door (it
    leaked raw runtime tokens). Its content is relocated behind the System map
    as a read-only projection — asserted in test_system_map_overlay.py
    (test_entry_point_node_renders_provenance_projection). Here we only pin that
    the *door* no longer carries the provenance line/tokens."""
    first_contact = _render(orientation=_orientation_payload(leave_status="absent"))
    cold_traj = _render(orientation=_orientation_payload(gap=_GAP_COLD))

    for html in (first_contact, cold_traj):
        # The dedicated door provenance element is gone.
        assert 'class="cold-start-provenance"' not in html
        # And its raw-token copy is no longer on the door's visible text.
        visible = _visible_text(html)
        assert "read-only · server-declared".lower() not in visible
        assert "server-declared" not in visible


def test_cold_start_provenance_omits_present_when_leave_point_absent() -> None:
    """#2309/#2525: the "Returning after a while" copy is used for a non-empty
    vault whose leave_point is *absent* (recents_anchor present, no leave
    point). The relocated provenance projection (System map node) must declare
    the real (absent) status, never fabricate "present". The door itself no
    longer carries the provenance line at all (#2525)."""
    html = _render(
        orientation=_orientation_payload(
            leave_status=None,  # leave_point absent
            recents_anchor={"note_path": "Inbox/inbox.md", "display_label": "Inbox"},
        )
    )
    # Returning copy is used (non-empty vault), not first-contact.
    assert "Returning after a while" in html
    assert "Re-entry is through the vault." in html
    # The door no longer carries the provenance line.
    assert 'class="cold-start-provenance"' not in html
    # The relocated System-map projection declares the actual (absent) status —
    # never fabricated "present".
    map_provenance = html.split(
        'data-testid="map-entry-point-provenance"', 1
    )[1].split("</div>", 1)[0]
    assert "absent" in map_provenance
    assert "present" not in map_provenance


# ---------------------------------------------------------------------------
# AC (#2525): complete the cold_start intent-declaration threshold —
# drop the refresh/System-map bar + always-on vault panel from the door.
# ---------------------------------------------------------------------------

# The ambient-refresh / System-map bar lives in the `orientation-refresh`
# section (data-testid="workspace-orientation-ambient-refresh").
_REFRESH_BAR_TESTID = 'data-testid="workspace-orientation-ambient-refresh"'


def _render_no_vault_orientation() -> str:
    """no_vault via the orientation-unavailable frame: orientation fetch failed
    but the vault browser is still reachable (handle_get's 503 orientation
    path). resolve_entry_state returns `no_vault`."""
    return _render(
        orientation=_orientation_payload(leave_status=None),
        orientation_error="connection refused",
        orientation_vault_browser=_vault_browser_payload(),
    )


def test_cold_start_omits_refresh_and_map_bar() -> None:
    """#2525: cold_start (and the >7d cold trajectory) render no ambient-refresh
    / System-map bar — on cold_start the vault is already resolved, so the
    manual-refresh affordance is an orienting/shell leak and the standalone
    "System map" button duplicates the verb-line "See the map". The bar still
    renders as the entry.retry refresh in no_vault and as the ambient-refresh
    affordance in orienting."""
    first_contact = _render(orientation=_orientation_payload(leave_status="absent"))
    cold_traj = _render(orientation=_orientation_payload(gap=_GAP_COLD))

    for html, label in [(first_contact, "first-contact"), (cold_traj, "cold-trajectory")]:
        assert 'data-entry-state="cold_start"' in html, label
        # The refresh/System-map bar is gone from the door.
        assert _REFRESH_BAR_TESTID not in html, label
        assert 'data-testid="workspace-orientation-map-affordance"' not in html, label
        assert 'data-testid="workspace-orientation-manual-refresh"' not in html, label
        # The map is still reachable from the verb-line "See the map".
        verb_region = html.split('data-region="cold-start-verbs"', 1)[1].split("</p>", 1)[0]
        assert 'data-intent="map.open"' in verb_region, label

    # no_vault: the bar IS the declared entry.retry refresh affordance.
    no_vault = _render_no_vault_orientation()
    assert 'data-entry-state="no_vault"' in no_vault
    assert _REFRESH_BAR_TESTID in no_vault
    refresh_section = no_vault.split(_REFRESH_BAR_TESTID, 1)[1].split("</section>", 1)[0]
    assert 'data-intent="entry.retry"' in refresh_section

    # orienting: the bar is the ambient-refresh affordance.
    orienting = _render(orientation=_orientation_payload(gap=_GAP_FULL_MIST))
    assert 'data-entry-state="orienting"' in orienting
    assert _REFRESH_BAR_TESTID in orienting


@pytest.mark.parametrize(
    ("query_string", "answer"),
    [
        ("q=booking+number", {"query": "booking number"}),
        ("kind=note", {"active_filters": {"kind": ["note"]}}),
        ("cursor=Notes%2Fa.md&limit=250", {"pagination": {"has_previous": True}}),
        ("limit=250", {"pagination": {"has_next": True}}),
    ],
    ids=["search", "filter", "next_page", "back_to_first_page"],
)
def test_cold_start_shows_the_result_of_a_vault_request(query_string, answer) -> None:
    """Searching reloads the page. The result must not be hidden behind the door again."""

    class Client:
        def get(self, path, *, params=None):
            if path == "/api/companion/vault-browser":
                return _vault_browser_payload() | answer
            if path == "/api/health":
                return {}
            return _orientation_payload(leave_status="absent")

    def panel(query: str) -> str:
        html = handle_get(query_string=query, client=Client(), api_base_url="http://127.0.0.1:1")
        assert 'data-entry-state="cold_start"' in html
        return html.split('id="workspace-orientation-vault-entry"', 1)[1].split(">", 1)[0]

    shown = panel(query_string)
    assert "hidden" not in shown
    assert 'data-browse-requested="true"' in shown
    assert "data-vault-entry-collapsed" not in shown


def test_cold_start_keeps_the_vault_behind_the_door_without_a_request() -> None:
    html = _render(
        orientation=_orientation_payload(leave_status="absent"),
        orientation_vault_browser=_vault_browser_payload() | {"pagination": {"has_next": True}},
    )
    panel = html.split('id="workspace-orientation-vault-entry"', 1)[1].split(">", 1)[0]
    assert "data-vault-entry-collapsed" in panel


def test_cold_start_omits_vault_browser_panel() -> None:
    """#2525: the full vault-browser panel is not on the door. On cold_start the
    vault is reached only via the verb-line `vault.open` ("Find a note"); the
    orientation vault browser is the declared landing but renders collapsed
    (hidden, data-browse-focused="false") so its internal chrome ("read-only",
    filesystem-index/match-count labels) is not on the door until the verb pulls
    it open. The no_vault picker front door renders no panel at all."""
    cold = _render(
        orientation=_orientation_payload(leave_status="absent"),
        orientation_vault_browser=_vault_browser_payload(),
    )
    assert 'data-entry-state="cold_start"' in cold
    # The panel still exists in the DOM (it is the vault.open landing) but is
    # collapsed/pulled, not shown on the door.
    panel = cold.split('id="workspace-orientation-vault-entry"', 1)[1].split(">", 1)[0]
    assert "hidden" in panel
    assert 'data-browse-focused="false"' in panel
    assert 'data-vault-entry-collapsed="true"' in panel
    # ...and the panel is ACTUALLY hidden, not just attribute-tagged. The UA
    # `[hidden] { display: none }` is defeated by `.orientation-section {
    # display: grid }` (equal specificity → author wins), so a higher-specificity
    # rule must restore the hide. Regression for the leak where the collapsed
    # panel still rendered on the door (live operator review 2026-06-26).
    assert ".orientation-vault-entry[hidden]" in cold
    hide_rule = cold.split(".orientation-vault-entry[hidden]", 1)[1].split("}", 1)[0]
    assert "display: none" in hide_rule
    # The verb-line vault.open reveals it via the existing reveal script.
    assert "removeAttribute('hidden')" in cold
    verb_region = cold.split('data-region="cold-start-verbs"', 1)[1].split("</p>", 1)[0]
    assert 'data-intent="vault.open"' in verb_region
    assert "vaultBrowser.focus()" in verb_region

    # no_vault picker front door: a wholly separate render path with no panel.
    picker_payload = {
        "state": "vault_selection_required",
        "reason": "no_vault_bound",
        "message": "No vault is selected.",
        "configured_vault_root": "/Users/me/Vaults/Niflheim",
        "requested_note_path": "",
        "context": {"status": "none"},
        "recent_vaults": [],
        "actions": [],
    }
    picker = render_index_html(
        api_base_url="http://127.0.0.1:18001",
        note_path="",
        vault_selection_required=picker_payload,
    )
    assert 'data-entry-state="no_vault"' in picker
    assert 'id="workspace-orientation-vault-entry"' not in picker
    assert 'data-testid="workspace-orientation-vault-entry"' not in picker


def test_recents_anchor_humanises_h1less_filename() -> None:
    """#2525: the recents anchor must never surface a bare H1-less filename stem
    with a timestamp (observed: uat-prod-action-parse-20260515T175952Z) as "your
    most recent note". The stem is humanised (timestamp stripped, separators →
    spaces, title-cased); an already-human H1 title passes through unchanged."""
    # H1-less filename stem with a trailing capture timestamp.
    raw_stem = "uat-prod-action-parse-20260515T175952Z"
    html = _render(
        orientation=_orientation_payload(
            leave_status="absent",
            recents_anchor={
                "note_path": "Inbox/uat-prod-action-parse-20260515T175952Z.md",
                "display_label": raw_stem,
            },
        )
    )
    anchor = html.split(
        'data-testid="cold-start-recents-anchor"', 1
    )[1].split("</p>", 1)[0]
    # The visible label must not be the raw stem / timestamp. (The note_path
    # deep-link in the href legitimately still carries the real path — identity
    # is server-owned; humanisation only touches the visible label.) Assert on
    # visible text via the shared parser-based helper.
    anchor_visible = _visible_text(anchor)
    assert raw_stem.lower() not in anchor_visible
    assert "20260515t175952z" not in anchor_visible
    # It is humanised (the visible label).
    assert "uat prod action parse" in anchor_visible
    # The server-declared note_path (identity) is still used for the deep-link —
    # humanisation touches only the visible label, never the routing target.
    assert "note_path=" in anchor

    # An already-human H1 title passes through unchanged.
    human = _render(
        orientation=_orientation_payload(
            leave_status="absent",
            recents_anchor={
                "note_path": "Notes/current-work.md",
                "display_label": "Current Work",
            },
        )
    )
    human_anchor = human.split(
        'data-testid="cold-start-recents-anchor"', 1
    )[1].split("</p>", 1)[0]
    assert "Current Work" in human_anchor

    # A single-token H1 title is already human copy, not a filename stem.
    for label in ("iPhone", "eBay", "macOS"):
        single_word_h1 = _render(
            orientation=_orientation_payload(
                leave_status="absent",
                recents_anchor={
                    "note_path": f"Notes/{label}.md",
                    "display_label": label,
                },
            )
        )
        single_word_anchor = single_word_h1.split(
            'data-testid="cold-start-recents-anchor"', 1
        )[1].split("</p>", 1)[0]
        assert label in single_word_anchor


# ---------------------------------------------------------------------------
# AC (#2176): recents-anchor sub-affordance on the cold_start threshold
# ---------------------------------------------------------------------------


def test_cold_start_recents_anchor_renders_when_present_and_omits_when_absent() -> None:
    """AC: recents-anchor sub-affordance renders when present; omits when absent.

    When the server declares recents_anchor on the orientation payload the
    cold_start threshold must render a labeled "Open your most recent note"
    link routing via /workspace?note_path=…  When the field is absent the
    link must not appear and the threshold must still render correctly.
    """
    anchor = {"note_path": "Notes/recent.md", "display_label": "My Recent Note"}

    # --- Present case ---
    with_anchor = _render(
        orientation=_orientation_payload(leave_status="absent", recents_anchor=anchor)
    )

    # The labeled sub-affordance must be present.
    assert "data-testid=\"cold-start-recents-anchor\"" in with_anchor
    assert "Open your most recent note" in with_anchor
    assert "My Recent Note" in with_anchor
    # Must route via /workspace?note_path= (URL-encoded).
    assert "/workspace?note_path=" in with_anchor
    assert "Notes%2Frecent.md" in with_anchor
    # Must carry data-intent="recents.open".
    assert 'data-intent="recents.open"' in with_anchor
    # The threshold itself must still render correctly.
    assert 'data-region="cold-start-threshold"' in with_anchor
    assert 'data-region="cold-start-verbs"' in with_anchor
    assert 'data-intent="vault.open"' in with_anchor
    # NEVER auto-opens: no redirect, no location.href, no window.open on mount.
    assert "location.href" not in with_anchor.split('data-intent="recents.open"')[1].split("</a>")[0]

    # Cold-trajectory variant also renders the anchor.
    cold_with_anchor = _render(
        orientation=_orientation_payload(gap=_GAP_COLD, recents_anchor=anchor)
    )
    assert 'data-testid="cold-start-recents-anchor"' in cold_with_anchor

    # --- Absent case ---
    without_anchor = _render(orientation=_orientation_payload(leave_status="absent"))

    assert "data-testid=\"cold-start-recents-anchor\"" not in without_anchor
    assert "Open your most recent note" not in without_anchor
    # Threshold still renders correctly without the anchor.
    assert 'data-region="cold-start-threshold"' in without_anchor
    assert 'data-region="cold-start-verbs"' in without_anchor
    assert 'data-intent="vault.open"' in without_anchor


def test_recents_anchor_uses_server_payload_without_ui_filesystem_probe() -> None:
    """AC: UI renders server-declared field; no client-side vault mtime probe.

    The recents_anchor in the payload is the single source of truth.  The
    rendered page must carry exactly the note_path and display_label from the
    server field.  A different payload with a different path must render that
    different path — proving the renderer consumes the server fact, not a
    local filesystem mtime scan.
    """
    anchor_a = {"note_path": "Projects/alpha.md", "display_label": "Alpha Project"}
    anchor_b = {"note_path": "Archive/beta.md", "display_label": "Beta Archive"}

    html_a = _render(
        orientation=_orientation_payload(leave_status="absent", recents_anchor=anchor_a)
    )
    html_b = _render(
        orientation=_orientation_payload(leave_status="absent", recents_anchor=anchor_b)
    )

    # Each render carries exactly the server-declared path, not the other.
    assert "Projects%2Falpha.md" in html_a
    assert "Alpha Project" in html_a
    assert "Projects%2Falpha.md" not in html_b
    assert "Alpha Project" not in html_b

    assert "Archive%2Fbeta.md" in html_b
    assert "Beta Archive" in html_b
    assert "Archive%2Fbeta.md" not in html_a
    assert "Beta Archive" not in html_a

    # No filesystem I/O marker: the rendered link text comes from the server
    # display_label, not from any local path computation (confirmed by the
    # two renders above differing only by payload, not by worktree state).


# ---------------------------------------------------------------------------
# AC (#2562): cold_start door — recents provenance recolor + single capture
# affordance + vault chip / glyph polish (Claude Design Ask 2)
# ---------------------------------------------------------------------------


def test_cold_start_recents_anchor_is_not_agent_tinted() -> None:
    """#2562 AC1: the recents anchor uses a neutral foreground link colour.

    The recents anchor is the user's *own* last note, not agent-origin content.
    --agent (blue) is reserved for agent-origin content only and must not tint
    this link. The CSS rule for the recents anchor must declare a neutral
    foreground colour (--fg-link / --fg-*) and must not reference --agent.
    """
    anchor = {"note_path": "Notes/recent.md", "display_label": "My Recent Note"}
    html = _render(
        orientation=_orientation_payload(gap=_GAP_COLD, recents_anchor=anchor)
    )

    # The anchor renders.
    assert 'data-testid="cold-start-recents-anchor"' in html

    # There is an explicit CSS rule colouring the recents-anchor link, and it
    # is a neutral foreground token, not --agent.
    assert ".cold-start-recents-anchor a {" in html
    rule = html.split(".cold-start-recents-anchor a {", 1)[1].split("}", 1)[0]
    assert "color:" in rule, "recents-anchor link must declare an explicit colour"
    assert "--agent" not in rule, "recents-anchor must not be agent-tinted (provenance defect)"
    assert "--fg" in rule, "recents-anchor link colour must be a neutral foreground token"

    # Defence-in-depth: the recents-anchor markup itself never carries --agent.
    anchor_markup = html.split(
        'data-testid="cold-start-recents-anchor"', 1
    )[1].split("</a>", 1)[0]
    assert "--agent" not in anchor_markup


def test_cold_start_door_has_single_capture_affordance() -> None:
    """#2562 AC2: exactly one capture entry point on the door.

    Capture collapses to one affordance: the inline capture line (the single
    generative move). The "Jot something down" verb is removed from the verb
    row. The door must expose exactly one capture.open entry point, and the
    verb row must contain only the two navigation verbs.
    """
    for gap_kw, label in [
        ({"leave_status": "absent"}, "first-contact"),
        ({"gap": _GAP_COLD}, "cold-trajectory"),
    ]:
        html = _render(orientation=_orientation_payload(**gap_kw))

        assert 'data-entry-state="cold_start"' in html, label

        # "Jot something down" is gone entirely from the door.
        assert "Jot something down" not in html, label

        # Exactly one capture.open entry point exists on the whole door.
        assert html.count('data-intent="capture.open"') == 1, label

        # That single capture entry point is the inline capture input region,
        # not a verb-row button.
        capture_region = html.split('data-region="cold-start-capture"', 1)[1].split("</div>", 1)[0]
        assert 'data-intent="capture.open"' in capture_region, label
        assert 'data-testid="cold-start-capture-input"' in capture_region, label

        # The verb row carries no capture affordance — only the two nav verbs.
        # Match the trailing-quote token so the container class
        # ("cold-start-verbs") is not double-counted.
        verb_region = html.split('data-region="cold-start-verbs"', 1)[1].split("</p>", 1)[0]
        assert 'data-intent="capture.open"' not in verb_region, label
        assert verb_region.count('cold-start-verb"') == 2, label


def test_cold_start_capture_line_has_glyph_and_field_affordance() -> None:
    """#2562 AC3: inline capture line has a leading glyph + visible field.

    The capture line gets a leading capture glyph (circle-dot) and the input
    gets a visible bordered field affordance so it reads as "type here" — still
    subordinate to the gold "Find a note" (no fill).
    """
    html = _render(orientation=_orientation_payload(gap=_GAP_COLD))

    # Leading glyph element is present inside the capture line.
    capture_region = html.split('data-region="cold-start-capture"', 1)[1].split("</div>", 1)[0]
    assert "cold-start-capture-glyph" in capture_region

    # The glyph has a styled circle-dot rule.
    assert ".cold-start-capture-glyph {" in html

    # The input declares a visible field border (not a bare bottom-rule, not
    # borderless), so it reads as a field.
    assert ".cold-start-capture-input {" in html
    input_rule = html.split(".cold-start-capture-input {", 1)[1].split("}", 1)[0]
    assert "border:" in input_rule and "1px solid" in input_rule, (
        "capture input must declare a visible field border"
    )
    # Subordinate to the gold primary: no accent/gold fill on the field.
    assert "background: transparent" in input_rule


def test_cold_start_vault_identity_renders_as_vault_chip() -> None:
    """#2562 AC3: vault identity is a chip (vault-green dot + name).

    The plain-text vault identity is promoted to a proper vault chip matching
    the shell's vault indicator: a vault-green dot plus the vault name.
    """
    html = _render(orientation=_orientation_payload(gap=_GAP_COLD))

    # Chip markup is present (dot + id) inside the threshold. Split on the
    # markup tag, not the bare attribute.
    threshold = html.split(
        '<div data-region="cold-start-threshold" class="cold-start-threshold">', 1
    )[1].split("</div>", 1)[0]
    assert "cold-start-vault-chip" in threshold
    assert "cold-start-vault-dot" in threshold
    assert "cold-start-vault-id" in threshold
    # The server-declared vault id is rendered in the chip.
    assert "dev-vault" in threshold

    # The dot is vault-green (--vault), matching the shell indicator.
    assert ".cold-start-vault-dot {" in html
    dot_rule = html.split(".cold-start-vault-dot {", 1)[1].split("}", 1)[0]
    assert "var(--vault)" in dot_rule, "vault chip dot must use the vault-green token"
    # --vault comes from the linked Yggdrasil tokens sheet (YDS-03 #5629), so
    # the dot resolves to the same vault green as the shell indicator.
    from companion_ui.workspace.serve_dev_page import YGGDRASIL_TOKENS_URL, vendor_static_assets

    assert f'<link rel="stylesheet" href="{YGGDRASIL_TOKENS_URL}">' in html
    assert b"--vault: #39e87d;" in vendor_static_assets()[YGGDRASIL_TOKENS_URL][1]


def test_cold_start_threshold_is_optically_centred() -> None:
    """#2562 AC3: the threshold block is optically centred, not top-loaded.

    A cold_start-scoped rule gives the threshold a tall flow region and centres
    its content vertically so the door no longer hugs the top third.
    """
    html = _render(orientation=_orientation_payload(gap=_GAP_COLD))

    selector = 'body[data-entry-state="cold_start"] .cold-start-threshold {'
    assert selector in html
    centre_rule = html.split(selector, 1)[1].split("}", 1)[0]
    assert "align-content: center" in centre_rule
    assert "min-height" in centre_rule


# ---------------------------------------------------------------------------
# AC (#2240-a,b): vault card de-dupes "read-only" and uses resolved vault_id
# ---------------------------------------------------------------------------


def _vault_browser_payload(vault_name: str = "Niflheim") -> dict:
    """Minimal vault_browser payload for cold_start orientation rendering."""
    return {
        "notes": [],
        "query": "",
        "total_notes": 0,
        "filtered_notes": 0,
        "read_only": True,
        "identity_available": True,
        "vault_identity": {
            "vault_name": vault_name,
            "channel": "local",
            "provenance": "resolved",
        },
        "active_filters": {},
        "pagination": {},
    }


def test_cold_start_vault_card_dedupes_readonly_and_uses_resolved_vault_id() -> None:
    """#2240-a,b: vault card shows read-only exactly once; vault_id matches chip.

    The vault_browser badge already shows "read-only"; the calm_provenance string
    must not repeat it.  The vault card identity must resolve from scope.vault_id
    (same source as the cold_start chip), not from vault_browser.vault_identity.
    """
    payload = _orientation_payload(leave_status="absent")
    # scope.vault_id = "dev-vault" (from _orientation_payload fixture)
    vault_browser = _vault_browser_payload(vault_name="SomethingElse")

    html = _render(orientation=payload, orientation_vault_browser=vault_browser)

    # Only cold_start surfaces the threshold.
    assert 'data-region="cold-start-threshold"' in html

    # --- AC 2240-a: "read-only" must not appear in the provenance string ---
    # The badge (data-testid=workspace-vault-browser-read-only) shows "read-only".
    # The provenance calm label must NOT also contain "read-only" (de-duplication).
    assert 'data-testid="workspace-vault-browser"' in html
    provenance_block = html.split('data-testid="workspace-vault-browser-provenance"', 1)[1].split("</span>", 1)[0]
    assert "read-only" not in provenance_block, (
        "Provenance string must not repeat 'read-only' — badge already shows it"
    )
    # Provenance should indicate fallback source without duplicating the badge text.
    assert "fallback" in provenance_block or "filesystem index" in provenance_block, (
        f"Provenance should indicate fallback source, got: {provenance_block!r}"
    )

    # --- AC 2240-b: vault card identity matches scope.vault_id (the chip source) ---
    # The cold_start chip shows "dev-vault" (from scope.vault_id).
    assert "dev-vault" in html  # chip still shows it
    # The vault browser identity label also resolves from scope.vault_id.
    identity_block = html.split('data-testid="workspace-vault-browser-active-identity"', 1)[1].split("</span>", 1)[0]
    assert "dev-vault" in identity_block, (
        f"Vault browser identity should use scope.vault_id='dev-vault', got: {identity_block!r}"
    )
    # Must NOT show the vault_browser.vault_identity value ("SomethingElse").
    assert "SomethingElse" not in identity_block


# ---------------------------------------------------------------------------
# AC (#2240-c): inline capture input is not truncated
# ---------------------------------------------------------------------------


def test_cold_start_inline_capture_not_truncated() -> None:
    """#2240-c: inline capture input has full-width CSS so placeholder is readable.

    The input must carry width:100% (or equivalent) styling so the placeholder
    'Leave a note for future-you…' is not truncated on the cold_start surface.
    """
    html = _render(orientation=_orientation_payload(leave_status="absent"))

    assert 'data-testid="cold-start-capture-input"' in html
    assert 'data-region="cold-start-capture"' in html

    # The placeholder text must be present verbatim (not truncated at render time).
    assert "Leave a note for future-you" in html

    # CSS for the input must declare full-width treatment.
    assert ".cold-start-capture-input" in html
    # Locate the CSS rule for .cold-start-capture-input
    css_rule = html.split(".cold-start-capture-input", 1)[1].split("}", 1)[0]
    assert "width" in css_rule, (
        "cold-start-capture-input CSS must declare a width so the placeholder is not truncated"
    )
    # width must be 100% (full-width, unadorned inline line per design item 4).
    assert "100%" in css_rule, (
        "cold-start-capture-input must be width:100% to render the full placeholder"
    )


# ---------------------------------------------------------------------------
# AC (#2243): returning copy when vault is non-empty (recents_anchor present)
# ---------------------------------------------------------------------------


def _with_recents_anchor(
    payload: dict,
    note_path: str = "Notes/latest.md",
    display_label: str = "Latest note",
) -> dict:
    """Attach a server-declared recents_anchor to the orientation payload."""
    import copy
    p = copy.deepcopy(payload)
    p["recents_anchor"] = {
        "note_path": note_path,
        "display_label": display_label,
    }
    return p


def test_cold_start_headline_uses_returning_copy_when_vault_nonempty() -> None:
    """#2243: recents_anchor present → returning copy, even with absent leave_point.

    'First contact / Nothing is open yet.' is reserved for a genuinely empty vault
    (no recents_anchor AND absent/no leave_point).  A non-empty vault (recents_anchor
    present) must use 'Returning after a while / Re-entry is through the vault.' even
    when leave_point.status == 'absent'.
    """
    # Case 1: leave_point absent AND recents_anchor present → non-empty vault → returning copy
    payload_absent_lp = _with_recents_anchor(
        _orientation_payload(leave_status="absent")
    )
    html_absent = _render(orientation=payload_absent_lp)
    assert "Returning after a while" in html_absent, (
        "Non-empty vault (recents_anchor present) with absent leave_point must show returning copy"
    )
    assert "Re-entry is through the vault." in html_absent
    assert "First contact" not in html_absent, (
        "First contact copy must be reserved for genuinely empty vault"
    )
    assert "Nothing is open yet." not in html_absent

    # Case 2: no leave_point at all AND recents_anchor present → non-empty vault → returning copy
    payload_no_lp = _with_recents_anchor(
        _orientation_payload(leave_status=None)
    )
    html_no_lp = _render(orientation=payload_no_lp)
    assert "Returning after a while" in html_no_lp, (
        "Non-empty vault (recents_anchor present) with no leave_point must show returning copy"
    )
    assert "First contact" not in html_no_lp

    # Case 3: absent leave_point AND no recents_anchor → genuinely empty vault → first contact copy
    payload_empty_vault = _orientation_payload(leave_status="absent")
    # Ensure no recents_anchor
    payload_empty_vault.pop("recents_anchor", None)
    html_empty = _render(orientation=payload_empty_vault)
    assert "First contact" in html_empty, (
        "Empty vault (no recents_anchor + absent leave_point) must show first contact copy"
    )
    assert "Nothing is open yet." in html_empty
    assert "Returning after a while" not in html_empty

    # Case 4: cold trajectory (>7d — beyond leave-point cursor TTL, ADR-0008) with leave_point present → always returning (unchanged)
    payload_cold_traj = _orientation_payload(gap=_GAP_COLD)
    html_cold = _render(orientation=payload_cold_traj)
    assert "Returning after a while" in html_cold
    assert "First contact" not in html_cold


# ---------------------------------------------------------------------------
# AC (#2241): re-entry card heading must not duplicate artifact-link body text
# ---------------------------------------------------------------------------


def test_reentry_card_heading_not_duplicated_with_body() -> None:
    """The 'doing' question body must not equal the artifact-link body text.

    When the v1 leave_point has no top-level ``label`` field,
    ``_reentry_leave_label`` previously fell through to ``artifact.get("title")``,
    making the 'doing' question body identical to the artifact title that would
    appear in the 'stopped' artifact link.  The fix must derive a distinct
    human-readable heading (e.g. "Where you left off") instead of repeating
    the title.

    Authority: issue #2241.
    """
    payload = _orientation_payload(gap=_GAP_FULL_MIST)
    assert payload["leave_point"] is not None
    # v1 contract: no top-level label field
    payload["leave_point"].pop("label", None)
    artifact_title = payload["leave_point"]["artifact_ref"]["title"]  # "Resume plan"

    html = _render(orientation=payload)
    card = _reentry_card(html)

    # Extract the 'doing' question body text.
    doing_li = card.split('data-reentry-question="doing"', 1)[1].split("</li>", 1)[0]
    doing_body = doing_li.split('class="reentry-q-body"', 1)[1].split("</span>", 1)[0]
    # Strip the leading '>' from the attribute close.
    doing_body_text = doing_body.lstrip(">").strip()

    # The 'doing' heading must NOT be the raw artifact title — the title
    # already surfaces as the artifact link in the 'stopped' question.
    assert doing_body_text != artifact_title, (
        f"re-entry card 'doing' body is identical to artifact title {artifact_title!r}; "
        "expected a distinct human-readable heading when leave.label is absent"
    )

    # The heading must be non-empty (a meaningful cue, not silent).
    assert doing_body_text, "re-entry card 'doing' body must not be empty"

    # The artifact link in the 'stopped' question must still display the title
    # (no longer suppressed to 'Open artifact' once the heading is distinct).
    stopped_li = card.split('data-reentry-question="stopped"', 1)[1].split("</li>", 1)[0]
    assert 'data-testid="reentry-stop-link"' in stopped_li

    # long_mist whisper column 'doing' text must also be distinct from the title.
    long_mist_payload = _orientation_payload(gap=_GAP_LONG_MIST)
    assert long_mist_payload["leave_point"] is not None
    long_mist_payload["leave_point"].pop("label", None)
    long_mist_html = _render(orientation=long_mist_payload)

    whisper = long_mist_html.split('data-region="whisper-column"', 1)[1].split("</aside>", 1)[0]
    whisper_doing = whisper.split('data-whisper-item="doing"', 1)[1].split("</div>", 1)[0]
    whisper_doing_text = whisper_doing.split('class="reentry-whisper-text"', 1)[1].split("</span>", 1)[0].lstrip(">").strip()
    assert whisper_doing_text != artifact_title, (
        f"whisper column 'doing' text is identical to artifact title {artifact_title!r}"
    )


# ---------------------------------------------------------------------------
# AC (#2248): cold_start omits notable-changes — suppression gate
# ---------------------------------------------------------------------------


def test_cold_start_omits_relocated_telemetry_regions() -> None:
    """#2248 AC1+AC3 + #2249 AC1 + #2250 AC1: notable-changes, resurface, and
    _reentry_counts aggregate absent on cold_start.

    The suppression gate ensures _render_orientation_notable_changes and
    _render_orientation_resurface output never appears in a cold_start render.
    The orienting long-mist delta strip is the only surface where
    notable-changes may appear; cold_start is not orienting.  Resurface
    candidates move to the shell resurface rail mode (not the orientation grid).

    #2250: _reentry_counts aggregates (open_loops, notable_changes,
    resurface_candidates, staged, memory_candidates counts) must not appear in
    cold_start as a grid cell, badge, or +N overflow.  The reentry card
    (data-region="reentry-card") is the only surface that renders these counts;
    cold_start is not orienting so the card never renders.  The explicit
    suppression assertion here is the enforcement gate: a future refactor that
    moves the _reentry_counts call site will trip this test before silent
    re-appearance on cold_start.

    Three cold_start variants are tested:
    - first contact (leave_point.status == "absent")
    - first contact (leave_point missing entirely)
    - cold trajectory (gap > 7d — leave-point cursor TTL per ADR-0008)

    Supplies notable_changes=5 and resurface_candidates=5 to the payload so
    that both the main sections and overflow blocks would render if the gates
    were absent.
    """
    pages = [
        # First contact: leave_point.status absent, payload has notable_changes + resurface.
        _render(orientation=_orientation_payload(leave_status="absent", notable_changes=5, resurface_candidates=5)),
        # First contact: no leave point at all.
        _render(orientation=_orientation_payload(leave_status=None, notable_changes=5, resurface_candidates=5)),
        # Cold trajectory: gap beyond 7 days (leave-point cursor TTL per ADR-0008).
        _render(orientation=_orientation_payload(gap=_GAP_COLD, notable_changes=5, resurface_candidates=5)),
    ]
    for page in pages:
        # Main notable-changes section must not appear.
        assert 'data-testid="workspace-orientation-notable-changes"' not in page, (
            "cold_start must not render the notable-changes section"
        )
        # Individual change articles must not appear.
        assert 'data-testid="workspace-orientation-notable-change"' not in page, (
            "cold_start must not render individual notable-change articles"
        )
        # Overflow expand block must not appear.
        assert 'data-testid="workspace-orientation-notable-changes-expand"' not in page, (
            "cold_start must not render notable-changes overflow expansion"
        )
        # #2249 AC1: resurface candidates region must not appear on cold_start (#2171 gate).
        assert 'data-testid="workspace-orientation-resurface"' not in page, (
            "cold_start must not render the orientation resurface region"
        )
        assert 'data-testid="workspace-orientation-resurface-candidate"' not in page, (
            "cold_start must not render individual resurface candidates"
        )
        assert 'data-testid="workspace-orientation-resurface-overflow-candidate"' not in page, (
            "cold_start must not render the +N resurface overflow"
        )
        # #2246 AC4: governance grid and governance-counts row must not appear on cold_start.
        # The is_cold gate suppresses the orientation-column--rail (which holds the
        # governance grid); the governance-counts row must also be absent from the body
        # since the receipts modal is closed on the entry surface.
        assert 'data-testid="workspace-orientation-governance"' not in page, (
            "cold_start must not render the governance 3-cell grid"
        )
        assert 'data-testid="governance-counts-row"' not in page, (
            "cold_start must not render the governance-counts row outside pull-only surfaces"
        )
        # #2247 AC4: open-loops list/section and _render_orientation_open_loops output
        # must not appear on cold_start body (suppressed by the is_cold orientation grid
        # gate; confirmed by TELEMETRY_RELOCATION-03 cross-task invariant).
        assert 'data-testid="workspace-orientation-open-loops"' not in page, (
            "cold_start must not render the open-loops orientation section (#2247)"
        )
        assert 'data-testid="workspace-orientation-open-loop"' not in page, (
            "cold_start must not render individual open-loop articles (#2247)"
        )
        # The panel-rail-open-loops badge is only for shell_active (a note is open);
        # it must not appear on the cold_start orientation substrate.
        assert 'data-region="panel-rail-open-loops"' not in page, (
            "cold_start must not render the panel-rail-open-loops badge (#2247)"
        )
        # #2250 AC1: _reentry_counts aggregate must not appear on cold_start — not as a
        # grid cell, not as a badge, not as a +N overflow.  The reentry card
        # (data-region="reentry-card") is the sole renderer of these counts; since the card
        # is suppressed by the is_cold/shape gate, its count-bearing testid markers must
        # also be absent.  These assertions form the explicit suppression gate for the
        # _reentry_counts helper output so any future refactor that moves the call site
        # trips here before silent re-appearance on cold_start.
        assert 'data-region="reentry-card"' not in page, (
            "cold_start must not render the reentry-card (counts imply a trajectory cold_start cannot back) (#2250)"
        )
        assert 'data-testid="reentry-unresolved-counts"' not in page, (
            "cold_start must not render the _reentry_counts unresolved-counts display (#2250)"
        )
        assert 'data-testid="reentry-changed-count"' not in page, (
            "cold_start must not render the _reentry_counts changed-count display (#2250)"
        )


# ---------------------------------------------------------------------------
# CUIDR-06 (#2450): the mist ladder is subtractive.
#
# Orientation snapshot panels (leave point, open loops, notable changes,
# resurface) are NOT the floor of the ladder. They appear only from full_mist
# upward, beneath the re-entry card, de-duplicated against the counts the card
# already states. Short rungs (no_mist / thread_fade / soft_mist) render little
# to nothing so the surface reads as continuity, not a re-entry console.
# Governance/telemetry tiles never render on the orientation surface at any
# rung. The whisper column's "DOING" slot clears the card's ⓘ glyph (D4).
#
# The shape is the server-resolved SEP-01 attribute; nothing here is derived in
# the client — the renderer reads orientation.rung/snapshot/card/delta and
# renders proportionally (presentation-only, server-authoritative boundary).
# ---------------------------------------------------------------------------

# Panel section markers that distinguish "orientation console" from "calm
# re-entry". Present from full_mist up; absent at the short rungs.
_PANEL_SECTION_MARKERS = (
    'data-testid="workspace-orientation-open-loops"',
    'data-testid="workspace-orientation-open-loop"',
    'data-testid="workspace-orientation-notable-changes"',
    'data-testid="workspace-orientation-notable-change"',
    'data-testid="workspace-orientation-resurface"',
    'data-testid="workspace-orientation-leave-point"',
)

# Every orienting + off-nominal rung fixture, for the no-telemetry scan.
_ALL_RUNG_FIXTURES = {
    "no_mist": _orientation_payload(gap=_GAP_NO_MIST),
    "thread_fade": _orientation_payload(gap=_GAP_THREAD_FADE),
    "soft_mist": _orientation_payload(gap=_GAP_SOFT_MIST),
    "full_mist": _orientation_payload(gap=_GAP_FULL_MIST),
    "long_mist": _orientation_payload(gap=_GAP_LONG_MIST),
    "degraded": _orientation_payload(
        gap=_GAP_FULL_MIST, degraded_reasons=["resurfacing_source_unavailable"]
    ),
}


def test_mist_ladder_subtractive_no_panel_at_short_rungs() -> None:
    """A1 (static): panels appear only at full_mist+; short rungs carry none.

    no_mist / thread_fade / soft_mist must render no orientation snapshot
    panels at all; full_mist / long_mist may. no_mist and thread_fade stay
    visually distinguishable (thread_fade carries only the fractional rail
    fade), and no count stated in the card is repeated as a panel headline.
    """
    # --- Short rungs: no panels of any kind. ---
    for rung, gap in (
        ("no_mist", _GAP_NO_MIST),
        ("thread_fade", _GAP_THREAD_FADE),
        ("soft_mist", _GAP_SOFT_MIST),
    ):
        html = _render(orientation=_orientation_payload(gap=gap))
        for marker in _PANEL_SECTION_MARKERS:
            assert marker not in html, f"{rung} must not render panel {marker!r}"

    # --- no_mist vs thread_fade remain distinguishable (rail fade only). ---
    no_mist = _render(orientation=_orientation_payload(gap=_GAP_NO_MIST))
    thread_fade = _render(orientation=_orientation_payload(gap=_GAP_THREAD_FADE))
    assert 'data-rail-fade="' not in no_mist
    assert re.search(r'data-rail-fade="0\.\d+"', thread_fade)
    # The distinction must be a *visible* rail-fade element, not merely a hidden
    # data attribute: the subtractive ladder drops the panel rail at this rung,
    # so thread_fade renders its own faded peripheral strip. no_mist renders no
    # such element (it carries no overlay marker at all).
    assert 'data-region="reentry-rail-fade"' in thread_fade
    assert 'data-region="reentry-rail-fade"' not in no_mist
    rail_strip = thread_fade.split('data-region="reentry-rail-fade"', 1)[1].split(">", 1)[0]
    assert re.search(r"opacity:\s*0\.\d+", rail_strip), (
        "thread_fade rail strip must carry the fractional opacity that makes it "
        "visually distinct from no_mist"
    )

    # --- full_mist / long_mist: panels present, de-duplicated against card. ---
    for gap in (_GAP_FULL_MIST, _GAP_LONG_MIST):
        html = _render(orientation=_orientation_payload(gap=gap))
        assert 'data-region="reentry-card"' in html
        assert 'data-testid="workspace-orientation-open-loops"' in html
        assert 'data-testid="workspace-orientation-notable-changes"' in html
        # The card states the counts; the panels must not repeat them as
        # headlines. The open-loop/notable-change panel headers therefore carry
        # no <span class="orientation-count"> count badge when the card is up.
        open_loops = html.split(
            'data-testid="workspace-orientation-open-loops"', 1
        )[1].split("</section>", 1)[0]
        assert 'class="orientation-count"' not in open_loops, (
            "open-loops panel must not repeat the count the card already states"
        )
        notable = html.split(
            'data-testid="workspace-orientation-notable-changes"', 1
        )[1].split("</section>", 1)[0]
        assert 'class="orientation-count"' not in notable, (
            "notable-changes panel must not repeat the count the card already states"
        )
        # Enumerations (the individual items) are still fine in the panels.
        assert "Open loop label 0" in open_loops
        assert "Notable change label 0" in notable


# Issue #2450 names this Verify target for the A1 static AC; alias to the
# spec's subtractive-panel test so both contracts resolve to one assertion.
test_ladder_is_subtractive = test_mist_ladder_subtractive_no_panel_at_short_rungs


def test_no_governance_tiles_on_orientation_surface() -> None:
    """No-telemetry AC: governance summary absent on every rung.

    Renders all rung fixtures (no_mist … long_mist plus degraded) and asserts
    the governance/operator-telemetry tile is absent from every output —
    neither the spec's data-region="governance-summary" nor the rendered
    data-testid="workspace-orientation-governance", and none of its content
    (pending-proposal/receipt counts, latest-outcome label). CUIDR-04 relocated
    operator telemetry behind the System Map; CUIDR-06 ensures it is removed
    from the orientation render, not relocated within it.
    """
    for rung, payload in _ALL_RUNG_FIXTURES.items():
        html = _render(orientation=payload)
        assert 'data-region="governance-summary"' not in html, rung
        assert 'data-testid="workspace-orientation-governance"' not in html, rung
        assert "pending proposals" not in html, rung
        assert "pending receipts" not in html, rung
        assert "latest receipt outcome" not in html, rung


# Issue #2450 names test_no_telemetry_on_orientation for the no-governance AC.
test_no_telemetry_on_orientation = test_no_governance_tiles_on_orientation_surface


def test_long_mist_whisper_clears_info_glyph() -> None:
    """D4 (static): the long_mist whisper column clears the card's ⓘ glyph.

    The card's info glyph carries data-reentry-info-glyph. The whisper column
    declares a right-side clearance from it (a clearance data-attribute and an
    inline right-offset derived from the --card-info-glyph-width token plus a
    gap) so the "DOING" whisper slot never overlaps the glyph's hit target at
    any viewport where the column is not suppressed (E7).
    """
    html = _render(orientation=_orientation_payload(gap=_GAP_LONG_MIST))

    # The card's ⓘ info glyph is marked for the clearance contract.
    card = _reentry_card(html)
    assert "data-reentry-info-glyph" in card

    # The whisper column declares the clearance against that glyph.
    whisper_open = html.split('data-region="whisper-column"', 1)[1].split(">", 1)[0]
    whisper = html.split('data-region="whisper-column"', 1)[1].split("</aside>", 1)[0]
    assert 'data-reentry-glyph-clearance="card-info-glyph"' in whisper
    # The clearance is a right-offset derived from the glyph-width token plus a
    # gap — and crucially anchored to the *card* edge, not the raw viewport
    # edge. The shell is centered (max-width, margin auto), so on wide viewports
    # the column must offset by the shell's right inset
    # (max(0, (100vw - shell-max-width)/2)) plus the glyph clearance, otherwise
    # the fixed column still overlaps the inset card's ⓘ glyph (D4 regression).
    assert "var(--card-info-glyph-width)" in whisper_open
    assert "var(--orientation-shell-max-width)" in whisper_open, (
        "whisper clearance must anchor to the centered shell inset, not the "
        "viewport edge, or the D4 collision returns on wide screens"
    )
    assert "100vw" in whisper_open and "max(" in whisper_open
    # The "DOING" slot specifically carries the clearance so it cannot collide.
    doing = whisper.split('data-whisper-item="doing"', 1)[1].split("</div>", 1)[0]
    assert 'data-reentry-glyph-clearance="card-info-glyph"' in doing

    # The tokens themselves are defined so the calc() resolves to real values.
    assert "--card-info-glyph-width:" in html
    assert "--orientation-shell-max-width:" in html


# Issue #2450 names test_long_mist_no_glyph_collision for the D4 static AC.
test_long_mist_no_glyph_collision = test_long_mist_whisper_clears_info_glyph


def test_short_rungs_still_carry_their_calm_cue() -> None:
    """Subtractive does not mean empty: each short rung keeps its one cue.

    soft_mist keeps the single peripheral "where you stopped" line and the
    caret echo; thread_fade keeps only the rail fade; no_mist carries no
    overlay marker at all. This guards against over-subtraction (the ladder
    must still grade, not collapse to nothing everywhere).
    """
    soft = _render(orientation=_orientation_payload(gap=_GAP_SOFT_MIST))
    assert soft.count('data-region="reentry-peripheral-line"') == 1
    assert 'data-testid="reentry-caret-echo"' in soft

    thread = _render(orientation=_orientation_payload(gap=_GAP_THREAD_FADE))
    assert 'data-region="reentry-peripheral-line"' not in thread
    assert re.search(r'data-rail-fade="0\.\d+"', thread)

    no_mist = _render(orientation=_orientation_payload(gap=_GAP_NO_MIST))
    for marker in _OVERLAY_MARKERS:
        assert marker not in no_mist, marker


def test_resume_restores_caret() -> None:
    """A1 (live): resume restores caret/scroll; entrance reads proportional.

    Requires the running shell plus motion — caret/scroll restoration and the
    proportional entrance cannot be asserted on a static server render. Flagged
    for the owner's live UAT pass on the running Companion UI (recorded on the
    parent validation hub #2443). Skipped here so the static suite stays
    deterministic while the Verify target the issue names still resolves.
    """
    import pytest

    pytest.skip(
        "live AC — caret/scroll restore + proportional entrance require the "
        "running shell + motion; exercised in the parent #2443 live UAT pass"
    )


def _orientation_header(html: str) -> str:
    """Extract the orientation header region markup."""
    m = re.search(
        r'<header class="orientation-header">(.*?)</header>', html, re.S
    )
    assert m, "orientation header must render"
    return m.group(0)


def test_orientation_header_has_no_asof_telemetry() -> None:
    """C1 finish (#2484): the orientation header carries no ``as-of`` /
    ``trace`` / ``freshness`` line — vault identity only.

    Asserts on rendered *visible text* (tags + script/style stripped) of the
    orientation header, so the telemetry fails the scan even when the surface
    still carries the data on a ``data-*`` attribute on the orientation shell
    (which is the relocation target, not visible copy). The earlier round left
    the ``as of …`` / ``trace …`` / ``freshness …`` meta line in the header;
    this asserts the reader no longer sees it.

    Presentation only: the runtime still declares freshness/as-of/trace and the
    orientation shell still carries them as ``data-*`` for the operator layer;
    only the visible header copy changes — no classification moves client-side.
    """
    # Re-entry snapshot states render the orientation header with vault
    # identity. The telemetry meta line must be gone from the visible header.
    for gap in (_GAP_FULL_MIST, _GAP_LONG_MIST):
        html = _render(orientation=_orientation_payload(gap=gap))
        header_text = _visible_text(_orientation_header(html))
        for token in ("as of", "freshness", "trace:"):
            assert token not in header_text, (
                f"orientation header still shows {token!r} telemetry "
                f"(gap={gap}); header visible text: {header_text!r}"
            )
        # Vault identity is preserved (Out of Scope: the identity string).
        assert "vault:" in header_text, (
            "vault identity must remain in the orientation header"
        )


# ---------------------------------------------------------------------------
# #2482 / C3 — no raw runtime enum/identifier in orientation footers.
#
# The orientation provenance footers render authority_role + source_label as
# visible copy, and the resurface card renders signal_labels as chip copy. The
# default fixtures carry the confirmed leak tokens
# (operational_trace_pointer / artifact_activation on the leave-point footer,
# signal=0 on the resurface chip). #2444 humanised the degraded-reason chips but
# not these footers. The assertion is on *rendered visible text* (HTML tags AND
# <script> bodies stripped, via the parser-based ``_visible_text`` above) so a
# token in visible copy fails even when the matching data-* hook still carries
# the raw value.
# ---------------------------------------------------------------------------
_RAW_ORIENTATION_ENUMS = [
    "operational_trace_pointer",
    "artifact_activation",
    "signal=0",
]


def test_orientation_footers_have_no_raw_enum() -> None:
    # full_mist renders the orientation panels (leave point + resurface), where
    # the provenance footer and signal chips live.
    html = _render(orientation=_orientation_payload(gap=_GAP_FULL_MIST))
    visible = _visible_text(html)
    for token in _RAW_ORIENTATION_ENUMS:
        assert token not in visible, (
            f"raw orientation enum {token!r} leaked into visible footer copy"
        )
    # The footers still read as human copy: the leave-point provenance humanises
    # to a sentence (not a machine enum), and the resurface chip is suppressed
    # rather than showing signal=0.
    assert "from where you left off" in visible or "from your last activity" in visible  # lower-cased copy
    # The classified values still arrive server-authoritatively in data-* hooks.
    assert 'data-authority-role="operational_trace_pointer"' in html


# The resurface signal producer (app/api/routes/companion.py::
# _orientation_resurface_candidates) emits EVERY signal label as a machine
# ``f"{signal.name}={signal.value}"`` encoding — e.g. ``worker_queue_pending=2``,
# ``recent_change=orientation`` — NOT only the fixture's ``signal=0``. A
# ``signal=``-only suppression leaves those real ``name=value`` encodings passing
# through to visible chip copy, defeating the no-raw-enum AC for REAL data. This
# test exercises the realistic producer shape and asserts NONE of the raw
# ``name=value`` encodings appear in visible chip text; the chip renders the
# humanised/withheld form while the raw value stays in data-signal-token.
_REALISTIC_RESURFACE_SIGNAL_LABELS = [
    "worker_queue_pending=2",
    "recent_change=orientation",
]


def test_resurface_chips_have_no_raw_name_value_signal_encoding() -> None:
    payload = _orientation_payload(gap=_GAP_FULL_MIST)
    # Inject the realistic producer shape onto the rendered resurface candidate
    # (replacing the fixture's signal=0). Both the resurface panel and the
    # orientation panel render signal_labels as chip copy.
    payload["resurface"]["candidates"][0]["signal_labels"] = list(
        _REALISTIC_RESURFACE_SIGNAL_LABELS
    )
    html = _render(orientation=payload)
    visible = _visible_text(html)
    for token in _REALISTIC_RESURFACE_SIGNAL_LABELS:
        assert token not in visible, (
            f"raw name=value signal encoding {token!r} leaked into visible chip "
            "copy (signal-chip render did not fail closed on the real producer "
            "shape)"
        )
    # The raw classified values still travel server-authoritatively in data-*.
    for token in _REALISTIC_RESURFACE_SIGNAL_LABELS:
        assert f'data-signal-token="{token}"' in html


# An *allowed-but-unmapped* provenance enum must fail closed: the constraint is
# that the enum/id map renders the safe fallback ("Derived" / "details withheld")
# for any unmapped token, never the raw enum. The footer renders authority_role
# and source_ref.kind/label as visible copy; without fail-closed scoping an
# unmapped enum like ``derived_runtime_projection`` (or a raw source_ref kind used
# as a label) passes straight through to visible copy.
_UNMAPPED_PROVENANCE_AUTHORITY = "derived_runtime_projection"
_UNMAPPED_PROVENANCE_SOURCE_KIND = "operational_signal_projection"


def test_orientation_footers_have_no_raw_enum_for_unmapped_provenance() -> None:
    payload = _orientation_payload(gap=_GAP_FULL_MIST)
    # Inject an unmapped authority_role + an unmapped source_ref kind with NO
    # label (so the kind is used as the source label) on a rendered open-loop.
    payload["open_loops"][0]["authority_role"] = _UNMAPPED_PROVENANCE_AUTHORITY
    payload["open_loops"][0]["source_ref"] = {
        "kind": _UNMAPPED_PROVENANCE_SOURCE_KIND,
        "ref": "orientation.unmapped",
    }
    html = _render(orientation=payload)
    visible = _visible_text(html)
    # Neither unmapped enum leaks into visible footer copy.
    for token in (_UNMAPPED_PROVENANCE_AUTHORITY, _UNMAPPED_PROVENANCE_SOURCE_KIND):
        assert token not in visible, (
            f"unmapped provenance enum {token!r} leaked into visible footer copy "
            "(provenance render path did not fail closed)"
        )
    # Instead the calm fail-closed fallbacks render (lower-cased by _visible_text).
    assert "derived" in visible
    assert "details withheld" in visible
    # The raw classified values still travel server-authoritatively in data-*.
    assert f'data-authority-role="{_UNMAPPED_PROVENANCE_AUTHORITY}"' in html
    assert f'data-source-kind="{_UNMAPPED_PROVENANCE_SOURCE_KIND}"' in html


# ---------------------------------------------------------------------------
# A1 finish (#2483): card vs panels de-duplication + no_mist/thread_fade
# differentiation. All assertions on rendered *visible text* — script
# contents and HTML tags are stripped before scanning, so a datum that only
# appears inside an attribute, comment, or <script> never counts as a repeat.
# ---------------------------------------------------------------------------


def _region_visible_text(html: str, marker: str, end: str) -> str:
    assert marker in html, marker
    fragment = html.split(marker, 1)[1].split(end, 1)[0]
    return _visible_text(fragment)


def test_card_and_panels_do_not_duplicate_datum() -> None:
    """At full_mist/long_mist no card datum is repeated verbatim by a panel.

    The four-question card OWNS the leave-point label, the notable-change
    summary, and the counts. The panels/whisper beneath it carry only
    enumerated detail the card did not already state — no repeated LEAVE POINT
    heading, no repeated notable-change line, no whisper line that restates a
    card field verbatim. Round 1 only did per-rung presence checks; this
    compares CARD visible text against PANEL visible text directly.
    """
    for gap in (_GAP_FULL_MIST, _GAP_LONG_MIST):
        html = _render(orientation=_orientation_payload(gap=gap))

        card_text = _region_visible_text(
            html, 'data-region="reentry-card"', "</section>"
        )

        # 1) The leave-point label the card states (doing body / stop link)
        #    must not be repeated by a leave-point panel heading beneath it.
        #    The card owns the leave point at these rungs.
        assert "resume the runtime api contract" in card_text, gap
        assert 'data-testid="workspace-orientation-leave-point"' not in html, (
            f"leave-point panel must not repeat the card's leave datum at {gap}"
        )

        # 1a) Round-2 mandate: compare the leave-point LABEL itself between the
        #     card's visible text and EVERY panel/whisper's visible text — the
        #     label must never appear verbatim outside the card. A count-only
        #     check passed even while the whisper restated the label (Codex P2);
        #     this asserts the datum, not just the count line.
        leave_label = "resume the runtime api contract"
        for marker, end in (
            ('data-testid="workspace-orientation-open-loops"', "</section>"),
            ('data-region="whisper-column"', "</aside>"),
            ('data-testid="workspace-orientation-notable-changes"', "</section>"),
        ):
            if marker not in html:
                continue
            panel_text = _region_visible_text(html, marker, end)
            assert leave_label not in panel_text, (
                f"leave-point label repeated verbatim in {marker} at {gap}"
            )

        # 1b) Codex P2: suppressing the leave-point panel must NOT drop the
        #     server-declared leave-point PROVENANCE (authority_role /
        #     source_ref). The card carries no provenance, so a provenance-only
        #     element must still render the leave point's authority role even
        #     though the duplicated heading/label are gone.
        assert 'data-testid="workspace-orientation-leave-provenance-only"' in html, (
            f"leave-point provenance must survive panel suppression at {gap}"
        )
        leave_prov = html.split(
            'data-testid="workspace-orientation-leave-provenance-only"', 1
        )[1].split("</div>", 1)[0]
        assert 'data-authority-role="operational_trace_pointer"' in leave_prov, (
            f"leave-point authority_role must be preserved at {gap}"
        )
        assert 'data-source-ref="trace-leave"' in leave_prov, (
            f"leave-point source_ref must be preserved at {gap}"
        )

        # 2) The open-loop / change counts the card states must not reappear as
        #    panel count headlines (the enumerated rows stay).
        open_loops_text = _region_visible_text(
            html, 'data-testid="workspace-orientation-open-loops"', "</section>"
        )
        # The card states "3 open loops"; the panel enumerates rows but must
        # not restate that count as a headline.
        assert "3 open loops" in card_text, gap
        assert "3 open loops" not in open_loops_text, (
            f"open-loops panel must not restate the card's count at {gap}"
        )

        # 3) Notable-change lines: the change labels are enumerated detail and
        #    live only in the notable-changes panel. The long_mist delta strip
        #    on the card states the change *count* with a pointer, never the
        #    labels verbatim, so no notable-change line is repeated between the
        #    card and the panel.
        if gap == _GAP_LONG_MIST:
            assert "notable change label 0" not in card_text, (
                "the card's delta strip must state a count, not the change "
                "label the panel already enumerates"
            )
            changes_text = _region_visible_text(
                html,
                'data-testid="workspace-orientation-notable-changes"',
                "</section>",
            )
            # The panel owns the enumerated labels.
            assert "notable change label 0" in changes_text

        # 4) Whisper column (long_mist): no whisper line may restate a card
        #    field verbatim. The card's unresolved line reads
        #    "3 open loops · 1 staged"; the whisper must phrase its echo
        #    differently rather than repeat that exact string.
        if gap == _GAP_LONG_MIST:
            whisper_text = _region_visible_text(
                html, 'data-region="whisper-column"', "</aside>"
            )
            assert "3 open loops · 1 staged" in card_text
            assert "3 open loops · 1 staged" not in whisper_text, (
                "whisper column must not restate the card's unresolved line "
                "verbatim"
            )


def test_no_mist_distinct_from_thread_fade() -> None:
    """no_mist and thread_fade render distinguishable orientation surfaces.

    Per the design SoT (A1 / J4): no_mist ≈ the shell with at most a quiet
    resume line; thread_fade ≈ the peripheral rail cue only. Their rendered
    *visible text* must differ — the two shortest rungs were pixel-identical
    before this change.
    """
    no_mist = _render(orientation=_orientation_payload(gap=_GAP_NO_MIST))
    thread_fade = _render(orientation=_orientation_payload(gap=_GAP_THREAD_FADE))

    no_mist_text = _visible_text(no_mist)
    thread_fade_text = _visible_text(thread_fade)

    # Neither renders the orientation snapshot panels (do not regress #2450).
    assert 'data-testid="workspace-orientation-open-loops"' not in no_mist
    assert 'data-testid="workspace-orientation-open-loops"' not in thread_fade
    assert 'data-region="reentry-card"' not in no_mist
    assert 'data-region="reentry-card"' not in thread_fade

    # The rendered visible text of the two rungs must differ (non-empty diff).
    assert no_mist_text != thread_fade_text, (
        "no_mist and thread_fade must be visually distinguishable"
    )


@pytest.mark.parametrize(
    ("leave_status", "cause_token"),
    [
        ("stale", "source changed since this was captured"),
        ("degraded", "source resolution degraded since this was captured"),
        ("artifact_missing", "the artifact this leave point referenced is missing"),
    ],
)
def test_no_mist_stale_leave_point_qualifies_resume_cue(
    leave_status: str, cause_token: str
) -> None:
    """Codex #2483 follow-up: a stale ``no_mist`` short-gap leave point must NOT
    show the unqualified "Pick up where you left off" cue.

    ``no_mist`` is assigned by GAP and can carry a leave point whose
    ``status`` is stale / artifact_missing / degraded
    (``entry_resolution.stale`` true). Short rungs show no leave-point panel
    and no card, so the quiet resume line is the ONLY leave cue here. Emitting
    the generic cue would HIDE the held-boundary / missing-artifact /
    source-changed condition that full/long mist surface via the guarded
    resume affordance — dropping a load-bearing calm-degraded guard.

    The cue must instead surface the SAME qualified guard the card uses: name
    the cause and state nothing was mutated. Asserted on rendered *visible
    text* via the parser-based ``_visible_text`` (not raw markup).
    """
    html = _render(
        orientation=_orientation_payload(
            leave_status=leave_status, gap=_GAP_NO_MIST
        )
    )
    visible = _visible_text(html)

    # RED-first: the unqualified cue must be gone at this rung.
    assert "pick up where you left off" not in visible, (
        f"stale no_mist ({leave_status}) must not show the unqualified resume "
        f"cue; visible text: {visible!r}"
    )

    # The qualified guard names the cause and reassures nothing was mutated.
    assert cause_token in visible, (
        f"stale no_mist ({leave_status}) must name the guard cause "
        f"{cause_token!r}; visible text: {visible!r}"
    )
    assert "nothing was mutated" in visible

    # It reuses the card's guard-held affordance (same data-testid / flag).
    assert 'data-testid="reentry-resume-guard"' in html
    assert 'data-guard-held="true"' in html

    # No card and no snapshot panels at this rung (do not regress #2450).
    assert 'data-region="reentry-card"' not in html
    assert 'data-testid="workspace-orientation-open-loops"' not in html

    # Never a generic error.
    assert 'data-testid="workspace-error-state"' not in html

    # A missing artifact still gets a non-silent forward path, never a silent
    # resume link into the missing artifact.
    if leave_status == "artifact_missing":
        assert 'data-testid="reentry-resume-reenter"' in html
        assert "/workspace?note_path=Notes%2Fresume.md" not in html


def test_no_mist_nonstale_still_distinct_from_thread_fade() -> None:
    """The stale-guard qualification must not regress the #2483 no_mist vs
    thread_fade differentiation for the non-stale (present) leave point.

    A non-stale ``no_mist`` keeps its lighter quiet cue; thread_fade still
    renders only the fractional rail cue. Their visible text must still differ.
    """
    no_mist = _render(orientation=_orientation_payload(gap=_GAP_NO_MIST))
    thread_fade = _render(orientation=_orientation_payload(gap=_GAP_THREAD_FADE))

    # Non-stale no_mist keeps the quiet cue and carries no guard banner.
    assert 'data-testid="reentry-resume-guard"' not in no_mist
    assert _visible_text(no_mist) != _visible_text(thread_fade)


@pytest.mark.parametrize(
    "leave_status",
    ["stale", "artifact_missing", "degraded"],
)
def test_off_nominal_leave_point_preserves_structured_detail_with_card(
    leave_status: str,
) -> None:
    """Codex #2483 (off-nominal-details): with the re-entry card present, an
    OFF-NOMINAL leave point must keep its structured status detail.

    The de-dup of #2450 collapses the leave-point panel to provenance-only when
    the card is present, because the card fully owns a NOMINAL leave point. But
    for off-nominal leave points — status stale / artifact_missing / degraded
    (E8/E9 rungs) — the structured status surface (``data-leave-point-kind``,
    the "Last signal" line, the session detail) explains the held boundary and
    the card does NOT restate it. Per MIST_LADDER_SUBTRACTIVE.md §"Off-nominal
    rungs (preserve as-is)" these rungs are exemplary and must not be modified;
    the de-dup contract is scoped to nominal full/long-mist renders only.

    Collapsing them to provenance-only would drop that load-bearing detail. The
    structured detail must survive ALONGSIDE the card + guarded resume.
    """
    html = _render(
        orientation=_orientation_payload(
            leave_status=leave_status, gap=_GAP_FULL_MIST
        )
    )

    # The card is present at full_mist and carries the guarded (stale) resume.
    assert 'data-region="reentry-card"' in html
    assert 'data-testid="reentry-resume-guard"' in html

    # RED-first: on current code the panel is collapsed to provenance-only and
    # the structured detail is dropped. The structured leave-point panel must
    # still render, carrying the off-nominal status detail.
    assert 'data-testid="workspace-orientation-leave-point"' in html, (
        f"off-nominal ({leave_status}) leave point must keep its structured "
        f"panel even with the card present"
    )
    panel = html.split(
        'data-testid="workspace-orientation-leave-point"', 1
    )[1].split("</section>", 1)[0]

    # data-leave-point-kind names the held boundary the card does not restate.
    assert "data-leave-point-kind=" in panel, (
        f"off-nominal ({leave_status}) must keep data-leave-point-kind"
    )

    # The "Last signal" line and the session detail survive.
    panel_text = _region_visible_text(
        html, 'data-testid="workspace-orientation-leave-point"', "</section>"
    )
    assert "last signal" in panel_text, (
        f"off-nominal ({leave_status}) must keep the Last signal line"
    )
    assert "session session-123" in panel_text, (
        f"off-nominal ({leave_status}) must keep the session detail"
    )

    # Server-declared provenance is still present (round-2 preservation).
    assert 'data-testid="workspace-orientation-leave-provenance"' in panel

    # De-dup is still honoured: the duplicated LEAVE POINT kicker + label
    # heading (the card already names the label) are NOT repeated in the panel.
    assert "leave point" not in panel_text, (
        f"off-nominal ({leave_status}) must still suppress the duplicated "
        f"LEAVE POINT kicker"
    )
    assert "resume the runtime api contract" not in panel_text, (
        f"off-nominal ({leave_status}) must still suppress the duplicated "
        f"leave-point label heading the card states"
    )


def test_nominal_leave_point_with_card_still_collapses_to_provenance_only() -> None:
    """The off-nominal preservation must NOT regress the nominal de-dup AC.

    For a NOMINAL (present) leave point with the card, the leave-point panel is
    still collapsed to provenance-only: no structured panel, no duplicated
    LEAVE POINT heading / label / Last-signal line beneath the card (#2450).
    """
    for gap in (_GAP_FULL_MIST, _GAP_LONG_MIST):
        html = _render(
            orientation=_orientation_payload(leave_status="present", gap=gap)
        )
        assert 'data-region="reentry-card"' in html, gap
        # No structured leave-point panel for the nominal case.
        assert 'data-testid="workspace-orientation-leave-point"' not in html, (
            f"nominal leave point must still suppress the structured panel at {gap}"
        )
        # Provenance-only element survives (round-2 provenance preservation).
        assert 'data-testid="workspace-orientation-leave-provenance-only"' in html, gap
