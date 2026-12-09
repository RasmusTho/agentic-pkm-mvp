"""Private meeting sidecar cards on the Companion shell and Chat (#6708).

Every acceptance criterion is checked on both hosts through their production routes:
``GET /api/companion/meeting-sidecar/{meeting_id}`` (Companion shell) and
``GET /api/canvas/sessions/{session_id}/meeting-sidecar/{meeting_id}`` (canvas Chat).
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from app.api.routes import canvas as canvas_routes
from app.api.routes import companion as companion_routes
from app.heimdal import meeting_ledger
from app.meeting_context import sidecar_cards
from app.meeting_context.sidecar_cards import (
    INTERPRETATION_LABEL,
    SIDECAR_BOARD,
    SidecarCard,
    SourceLink,
)
from companion_ui.workspace.meeting_sidecar_view import MEETING_SIDECAR_ENDPOINT_PREFIX
from companion_ui.workspace.serve_dev_page import make_handler, render_index_html
from tests.companion_ui.test_calibration_revisit_card import _fields

pytestmark = pytest.mark.not_pg

MEETING = "desk-meeting-6708"
CHAT_SESSION = "canvas-session-1"


class _Client:
    pass


@pytest.fixture(autouse=True)
def _hosts_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("STORE_BACKEND", "memory")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DB_DSN", raising=False)
    monkeypatch.setenv("INDEX_OUTBOX_PATH", str(tmp_path / "outbox.jsonl"))
    monkeypatch.setenv("HEIMDAL_MEETING_LEDGER_PATH", str(tmp_path / "meeting-ledger.sqlite3"))
    monkeypatch.setenv("CANVAS_ENABLED", "1")
    monkeypatch.setitem(canvas_routes._sessions, CHAT_SESSION, object())
    SIDECAR_BOARD.clear()
    yield
    SIDECAR_BOARD.clear()


def _gaps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    received: list[int],
    missing: list[int] | None = None,
    needs_attention: list[int] | None = None,
) -> None:
    report = {
        "session_id": MEETING,
        "received": received,
        "missing": missing or [],
        "needs_attention": [{"seq": seq} for seq in needs_attention or []],
    }
    monkeypatch.setattr(meeting_ledger, "build_gap_report", lambda _session_id: report)


def _card(card_id: str, **overrides: Any) -> SidecarCard:
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "card_id": card_id,
        "meeting_id": MEETING,
        "headline": f"Card {card_id}",
        "body": "The budget line was last discussed in the Q3 review.",
        "kind": "source",
        "sources": (SourceLink(label="Q3 review", ref="Projects/Budget/Q3 review.md"),),
        "confidence": 0.95,
        "relevance": 0.9,
        "utterance_ended_at": now - timedelta(seconds=10),
        "available_at": now - timedelta(seconds=2),
        "bundle_stale_after": now + timedelta(seconds=100),
        "segment_seqs": (0, 1),
    }
    fields.update(overrides)
    return SidecarCard(**fields)


def _both_hosts() -> dict[str, dict[str, Any]]:
    companion = companion_routes.read_companion_meeting_sidecar(MEETING)
    chat = canvas_routes.read_meeting_sidecar(CHAT_SESSION, MEETING)
    assert chat["message"]["read_only"] is True
    return {"companion_shell": companion, "chat": chat["view"], "chat_text": chat["message"]}


def _shown(view: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {card["card_id"]: card for card in view["cards"]}


def _withheld(view: dict[str, Any]) -> dict[str, str]:
    return {item["card_id"]: item["reason"] for item in view["withheld"]}


def _shell_html() -> str:
    return render_index_html(
        api_base_url="http://127.0.0.1:18001", note_path="Notes/note.md", fields=_fields(None)
    )


def _shell_card(html: str) -> str:
    return html.split('data-testid="meeting-sidecar"')[1].split("</section>")[0]


def _shell_controller(html: str) -> str:
    return html.split("meeting-sidecar-controller")[1].split("</script>")[0]


def test_stale_card_withheld(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    _gaps(monkeypatch, received=[0, 1, 2])
    for card in (
        _card("live"),
        # Available 30 s after its utterance: past the 20 s card limit.
        _card(
            "late",
            utterance_ended_at=now - timedelta(seconds=40),
            available_at=now - timedelta(seconds=10),
        ),
        # Its context bundle expired 5 s ago.
        _card("expired-bundle", bundle_stale_after=now - timedelta(seconds=5)),
        # Discussion moved on 61 s ago: withheld, not merely marked.
        _card("moved-on", topic_moved_on_at=now - timedelta(seconds=61)),
        # Moved on 10 s ago: still inside the 60 s window.
        _card("recently-moved", topic_moved_on_at=now - timedelta(seconds=10)),
    ):
        SIDECAR_BOARD.publish(card)

    hosts = _both_hosts()
    for host in ("companion_shell", "chat"):
        view = hosts[host]
        assert view["host"] == host
        shown = _shown(view)
        assert shown["live"]["state"] == "live"
        assert shown["recently-moved"]["state"] == "live"
        assert shown["late"]["state"] == "stale"
        assert "late_card" in shown["late"]["stale_reasons"]
        assert shown["expired-bundle"]["state"] == "stale"
        assert "context_stale" in shown["expired-bundle"]["stale_reasons"]
        assert _withheld(view) == {"moved-on": "topic_moved_on"}
        # Live cards are listed before stale ones; a stale card is never presented as live.
        states = [card["state"] for card in view["cards"]]
        assert states == sorted(states, key=lambda state: state != "live")
    chat_text = hosts["chat_text"]["text"]
    assert "**Stale — Card late**" in chat_text
    assert "**Stale — Card expired-bundle**" in chat_text
    assert "Card moved-on" not in chat_text
    assert "**Card live**" in chat_text

    # The shell marks every non-live card as Stale.
    controller = _shell_controller(_shell_html())
    assert "card.state !== 'live'" in controller
    assert "'Stale'" in controller

    # A card without bundle freshness can never be live.
    SIDECAR_BOARD.clear()
    SIDECAR_BOARD.publish(_card("no-bundle", bundle_stale_after=None))
    for host in ("companion_shell", "chat"):
        assert _shown(_both_hosts()[host])["no-bundle"]["state"] == "stale"


def test_cards_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _gaps(monkeypatch, received=[0, 1])
    SIDECAR_BOARD.publish(_card("one"))
    # Only high-confidence, relevant cards are shown at all.
    SIDECAR_BOARD.publish(_card("unsure", confidence=0.5))
    SIDECAR_BOARD.publish(_card("off-topic", relevance=0.3))
    hosts = _both_hosts()
    for host in ("companion_shell", "chat"):
        assert _withheld(hosts[host]) == {
            "unsure": "below_confidence",
            "off-topic": "below_relevance",
        }
        assert hosts[host]["read_only"] is True
        assert hosts[host]["actions"] == []

    # Both host routes are GET-only.
    def methods(router: Any, suffix: str) -> set[str]:
        return {
            method
            for route in router.routes
            if isinstance(route, APIRoute) and route.path.endswith(suffix)
            for method in route.methods
        }

    assert methods(companion_routes.router, "/meeting-sidecar/{meeting_id}") == {"GET"}
    assert methods(canvas_routes.router, "/meeting-sidecar/{meeting_id}") == {"GET"}

    # Cards declare no action: the shell card's only form is the user's own question box (#6763),
    # its controller reads the sidecar and POSTs only the question, and no card gets a button.
    html = _shell_html()
    card = _shell_card(html)
    controller = _shell_controller(html)
    assert card.count("<button") == 2  # the opener and the question box's submit
    assert card.count("<form") == 1 and 'data-testid="meeting-sidecar-ask"' in card
    assert card.count("<input") == 1 and 'data-testid="meeting-sidecar-question"' in card
    assert 'data-read-only="true"' in card
    assert sorted(re.findall(r"method: '([A-Z]+)'", controller)) == ["GET", "POST"]
    assert "'/questions'" in controller
    assert "createElement('button')" not in controller
    handler_cls = make_handler(client=_Client(), api_base_url="http://runtime")
    path = MEETING_SIDECAR_ENDPOINT_PREFIX + MEETING
    assert handler_cls.route_allowed("GET", path)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert not handler_cls.route_allowed(method, path)

    # The Chat host is reachable only inside an open canvas Chat session, and only when enabled.
    with pytest.raises(HTTPException) as missing:
        canvas_routes.read_meeting_sidecar("no-such-session", MEETING)
    assert missing.value.status_code == 404
    monkeypatch.setenv("CANVAS_ENABLED", "0")
    with pytest.raises(HTTPException) as disabled:
        canvas_routes.read_meeting_sidecar(CHAT_SESSION, MEETING)
    assert disabled.value.status_code == 403


def test_no_meeting_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _gaps(monkeypatch, received=[0, 1])
    SIDECAR_BOARD.publish(_card("one"))
    hosts = _both_hosts()
    for host in ("companion_shell", "chat"):
        assert hosts[host]["audience"] == "private"
    # Reading the sidecar on both hosts emitted no event to the outbox.
    assert not (tmp_path / "outbox.jsonl").exists()

    # The sidecar module has no speech, meeting, outbox, vault-write or network path.
    source = Path(sidecar_cards.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    forbidden = ("tts", "voice", "outbox", "write", "httpx", "requests", "socket", "urllib")
    assert not [name for name in imported if any(part in name for part in forbidden)]

    # The shell card speaks nothing and only fetches the sidecar read.
    html = _shell_html()
    controller = _shell_controller(html)
    assert "speechSynthesis" not in controller and "Audio(" not in controller
    assert controller.count("fetch(") == 2  # the sidecar read and the user's own question
    assert 'data-audience="private"' in _shell_card(html)


def test_card_source_and_interpretation_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    _gaps(monkeypatch, received=[0, 1])
    SIDECAR_BOARD.publish(_card("fact"))
    SIDECAR_BOARD.publish(
        _card(
            "guess",
            kind="interpretation",
            headline="Anna may be waiting on the budget sign-off",
            sources=(
                SourceLink(label="Budget thread", ref="Projects/Budget/Thread.md"),
                SourceLink(label="Anna", ref="People/Anna.md"),
            ),
        )
    )
    hosts = _both_hosts()
    for host in ("companion_shell", "chat"):
        shown = _shown(hosts[host])
        assert shown["guess"]["is_interpretation"] is True
        assert shown["guess"]["kind_label"] == INTERPRETATION_LABEL
        assert shown["fact"]["is_interpretation"] is False
        assert [s["ref"] for s in shown["guess"]["sources"]] == [
            "Projects/Budget/Thread.md",
            "People/Anna.md",
        ]
        assert all(card["sources"] for card in shown.values())
    text = hosts["chat_text"]["text"]
    assert f"**Anna may be waiting on the budget sign-off** _({INTERPRETATION_LABEL})_" in text
    # Vault paths are shown as escaped text in Chat; only allowed absolute URLs become links.
    assert "Budget thread (Projects/Budget/Thread.md)" in text
    assert "Q3 review (Projects/Budget/Q3 review.md)" in text

    # The shell renders the label and every source link.
    controller = _shell_controller(_shell_html())
    assert "card.kind_label" in controller
    assert "data-source-ref" in controller

    # A card without a source, or with an unsafe link, cannot be built.
    with pytest.raises(ValueError):
        _card("no-source", sources=())
    # Browser URL parsing strips leading whitespace/controls and inner tabs/newlines, so every
    # such variant of an executable scheme is refused, not just the literal one.
    for unsafe in (
        "javascript:alert(1)",
        " javascript:alert(1)",
        "java\tscript:alert(1)",
        "\njavascript:alert(1)",
        "javascript:alert(1) ",
        "data:text/html,x",
        "vbscript:x",
    ):
        with pytest.raises(ValueError):
            SourceLink(label="x", ref=unsafe)
    assert SourceLink(label="web", ref="https://example.org/doc").is_absolute_url


def test_shell_source_links_never_take_a_raw_reference() -> None:
    """The shell resolves each source through sourceHref; vault paths open in the workspace."""
    controller = _shell_controller(_shell_html())
    assert "link.setAttribute('href', href)" in controller
    assert "setAttribute('href', source.ref)" not in controller
    helper = controller.split("function sourceHref(ref) {")[1].split("function render")[0]
    node = shutil.which("node")
    if node is None:
        assert "/workspace?note_path=" in helper and "encodeURIComponent(value)" in helper
        return
    cases = {
        "Projects/Budget/Q3 review.md": "/workspace?note_path=Projects%2FBudget%2FQ3%20review.md",
        "//evil.example/x": "/workspace?note_path=%2F%2Fevil.example%2Fx",
        "https://example.org/doc": "https://example.org/doc",
        "obsidian://open?vault=v": "obsidian://open?vault=v",
        "javascript:alert(1)": "",
        " javascript:alert(1)": "",
        "java\tscript:alert(1)": "",
        "data:text/html,x": "",
    }
    script = (
        "function sourceHref(ref) {"
        + helper.replace("{{", "{").replace("}}", "}")
        + "\nprocess.stdout.write(JSON.stringify("
        + json.dumps(list(cases))
        + ".map(sourceHref)));"
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == list(cases.values())


def test_no_card_over_ledger_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    # Real ledger: an open session with no admitted segment has nothing transcribed yet.
    meeting_ledger.open_meeting_session(
        session_id=MEETING, device_id="desk-1", ingress_source=meeting_ledger.SOURCE_DESKTOP
    )
    SIDECAR_BOARD.publish(_card("early", segment_seqs=(0,)))
    for host in ("companion_shell", "chat"):
        assert _withheld(_both_hosts()[host]) == {"early": "capture_gap"}

    # An unknown meeting (unreadable gap state) withholds every card: fail closed.
    SIDECAR_BOARD.clear()
    SIDECAR_BOARD.publish(_card("orphan", meeting_id="never-opened"))
    companion = companion_routes.read_companion_meeting_sidecar("never-opened")
    chat = canvas_routes.read_meeting_sidecar(CHAT_SESSION, "never-opened")["view"]
    for view in (companion, chat):
        assert view["cards"] == []
        assert _withheld(view) == {"orphan": "gap_state_unknown"}

    # Missing and conflicted segments withhold the cards resting on them.
    SIDECAR_BOARD.clear()
    _gaps(monkeypatch, received=[0, 1, 3, 4], missing=[2], needs_attention=[4])
    SIDECAR_BOARD.publish(_card("before-gap", segment_seqs=(0, 1)))
    SIDECAR_BOARD.publish(_card("over-gap", segment_seqs=(1, 2, 3)))
    SIDECAR_BOARD.publish(_card("conflicted", segment_seqs=(4,)))
    SIDECAR_BOARD.publish(_card("not-yet-received", segment_seqs=(5,)))
    hosts = _both_hosts()
    for host in ("companion_shell", "chat"):
        assert set(_shown(hosts[host])) == {"before-gap"}
        assert _withheld(hosts[host]) == {
            "over-gap": "capture_gap",
            "conflicted": "capture_gap",
            "not-yet-received": "capture_gap",
        }
    assert "Card over-gap" not in hosts["chat_text"]["text"]
