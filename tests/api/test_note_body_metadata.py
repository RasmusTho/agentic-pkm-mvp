"""Exercise the actual body writers on byte-sensitive temporary notes."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.app import app
from app.api.compatibility_mutation import HEADER_COMPATIBILITY_PRECONDITION
from app.chat.canvas_writer import CanvasWriter, GovernanceBearingMutationError
from app.chat.session_log import SessionLogWriter
from tests.api._vault_test_helpers import bind_initialized_vault


@pytest.fixture(
    params=["canvas", "workspace/update", "workspace/body", "note/save", "note/save/compatibility"]
)
def editor(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    route = request.param
    headers = {}
    root = tmp_path
    if route == "note/save/compatibility":
        # Obtain a real revision-bound write precondition for the selected vault.
        from tests.integration.test_multi_vault_partial_delivery import (
            _precondition,
            _session,
            _setup,
        )

        client, _, binding, _ = _setup(tmp_path, monkeypatch)
        root = Path(binding.path)
        headers[HEADER_COMPATIBILITY_PRECONDITION] = _precondition(
            client, _session(client, binding.vault_binding_id)
        )
    elif route != "canvas":
        bind_initialized_vault(monkeypatch, root)
        monkeypatch.setenv("CANVAS_ENABLED", "1")
        monkeypatch.setenv("COMPANION_WORKSPACE_UPDATE_ENABLED", "1")
        monkeypatch.setenv("WORKSPACE_UPDATE_FLOW_ENABLED", "1")
        client = TestClient(app)

    note = root / "note.md"

    def edit(source: str, replacement: str, *, refused: bool = False) -> bytes:
        if route == "canvas":
            log = SessionLogWriter(vault_root=root)
            # Session setup may provision a UUID. Exercise the exact snapshot
            # present at edit time, including changes made by another editor.
            note.write_bytes(b"---\nuuid: kept\n---\nInitial")
            session = log.open_session(note, "edit")
            note.write_bytes(source.encode())
            writer = CanvasWriter(vault_root=root, log_writer=log)
            if refused:
                before = session.log_path.read_bytes()
                with pytest.raises(GovernanceBearingMutationError):
                    writer.apply_edit(session, replacement, "edit")
                assert session.log_path.read_bytes() == before
            else:
                writer.apply_edit(session, replacement, "edit")
        else:
            note.write_bytes(source.encode())
            if route == "workspace/update":
                target = {"active_note_path": note.name, "target_note_path": note.name}
            else:
                target = {"note_path": note.name}
            response = client.post(
                "/api/companion/" + route, headers=headers, json={**target, "new_body": replacement}
            )
            expected = 422 if route == "workspace/update" else 400
            assert response.status_code == (expected if refused else 200), response.text
            if refused:
                error = (
                    "frontmatter_update_not_allowed" if expected == 422 else "frontmatter_in_body"
                )
                assert response.json()["detail"]["error"] == error
        return note.read_bytes()

    return edit


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("old", ["", "Original body"])
def test_body_edit_preserves_metadata(editor, newline, old):
    header = newline.join(
        [
            "---",
            "uuid: kept",
            "kind: note",
            "trust: human",
            "title: 'Å --- B'",
            "---" if old else "---  ",
        ]
    )
    source = header + (newline + old if old else "")
    assert editor(source, "New body") == (header + newline + "New body").encode()


@pytest.mark.parametrize(
    ("source", "replacement"),
    [
        ("---\nuuid: kept\n", "Unsafe"),
        ("---\nuuid: kept\n  ---\ntrust: human\n---\nOld", "Unsafe"),
        ("Old", "---\nuuid: forged\n---\nNew"),
        ("Old", "---\ruuid: forged\r---\rNew"),
        ("Old", "\ufeff---\r\nuuid: forged\r\n---\r\nNew"),
    ],
)
def test_unsafe_body_edit_leaves_source_untouched(editor, source, replacement):
    assert editor(source, replacement, refused=True) == source.encode()


def test_headerless_body_edit(editor):
    assert editor("Old", "New\n\n---\nSection") == b"New\n\n---\nSection\n"


@pytest.mark.parametrize("newline", ["\r\n", "\r"])
def test_workspace_version_survives_lossless_save(tmp_path, monkeypatch, newline):
    bind_initialized_vault(monkeypatch, tmp_path)
    monkeypatch.setenv("CANVAS_ENABLED", "1")
    monkeypatch.setenv("COMPANION_WORKSPACE_UPDATE_ENABLED", "1")
    client = TestClient(app)
    note = tmp_path / "note.md"
    header = newline.join(["---", "uuid: kept", "trust: human", "---", ""])
    note.write_bytes((header + "Old").encode())
    workspace = client.get("/api/companion/workspace", params={"note_path": note.name})
    token = workspace.json()["artifact"]["content_hash"]
    first = client.post(
        "/api/companion/workspace/update",
        json={
            "active_note_path": note.name,
            "target_note_path": note.name,
            "new_body": "First",
            "content_hash": token,
        },
    )
    assert first.status_code == 200, first.text
    assert first.json()["content_hash_before"] == token
    assert note.read_bytes() == (header + "First").encode()

    payload = {"note_path": note.name, "new_body": "Second", "expected_content_hash": token}
    stale = client.post("/api/companion/note/save", json=payload)
    assert stale.status_code == 409
    assert note.read_bytes() == (header + "First").encode()
    payload["expected_content_hash"] = first.json()["content_hash_after"]
    second = client.post("/api/companion/note/save", json=payload)
    assert second.status_code == 200, second.text
    assert note.read_bytes() == (header + "Second").encode()


def test_empty_edit_keeps_metadata_only_file(editor):
    source = "\ufeff---\r\nuuid: kept\ntrust: human\r\n---"
    assert editor(source, "") == source.encode()
