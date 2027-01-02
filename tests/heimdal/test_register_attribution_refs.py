"""HEIM-11: real register redirects and IDs survive the observation boundary."""

from pathlib import Path

import pytest

from app.heimdal.attribution_stage import AttributionStageError, run_attribution_stage
from app.heimdal.observation_log import read_observations_from
from app.heimdal.publish import assemble_observation_payload, read_published_observation
from tests.heimdal.test_attribution import KIND_PERSON, TRANSCRIPT_TEXT, _register, _stub_completion
from tests.heimdal.test_publish import (
    _build_payload,
    _publish,
    _reset_heimdal_stores,  # noqa: F401
)


def test_unknown_operator_rejected(tmp_path: Path) -> None:
    with pytest.raises(AttributionStageError, match="operator"):
        run_attribution_stage(
            TRANSCRIPT_TEXT,
            operator_entity_id="ent:missing",
            register=_register(tmp_path),
            complete=_stub_completion('{"mentions": []}'),
        )


def assert_registered_refs_survive_publication(tmp_path: Path) -> None:
    register = _register(tmp_path)
    old = register.mint_canonical("Former operator", kind=KIND_PERSON)
    current = register.mint_canonical("Current operator", kind=KIND_PERSON)
    register.merge(old, current)
    actor = register.mint_canonical("Anna", kind=KIND_PERSON)
    result = run_attribution_stage(
        TRANSCRIPT_TEXT,
        operator_entity_id=old,
        register=register,
        complete=_stub_completion(
            '{"mentions": [{"surface_form": "Anna", "kind_hint": "person"},'
            ' {"surface_form": "Unknown", "kind_hint": "person"}]}'
        ),
    )
    template = _build_payload(observation_id="obs-register")
    template.update(attributions=result.attributions, entity_mentions=result.entity_mentions)
    payload = assemble_observation_payload(**template)
    assert _publish(payload) is not None
    envelope = read_observations_from(0)[0].envelope
    stored = envelope["payload"]
    assert stored["attributions"][0]["entity_id"] == current
    resolved, provisional = stored["entity_mentions"]
    assert resolved["entity_id"] == actor
    assert provisional["resolution"] == "unresolved"
    assert register.get_entry(provisional["entity_id"]) is not None
    # Historical observations retain their original reference after a later merge.
    successor = register.mint_canonical("Anna's current identity", kind=KIND_PERSON)
    register.merge(actor, successor)
    view = read_published_observation(envelope, register=register)
    assert view.payload["entity_mentions"][0]["entity_id"] == successor
    assert resolved["entity_id"] == actor
    for mention in stored["attributions"] + stored["entity_mentions"]:
        assert register.get_entry(register.resolve_redirects(mention["entity_id"])) is not None

def test_repeated_provisional_match_keeps_uncertainty(tmp_path: Path) -> None:
    from app.heimdal.attribution_stage import resolve_extracted_mentions

    register = _register(tmp_path)
    raw = [{"surface_form": "Unconfirmed", "kind_hint": "person"}]
    (first,) = resolve_extracted_mentions(raw, register=register)
    (again,) = resolve_extracted_mentions(raw, register=register)
    assert first.entity_id == again.entity_id
    assert first.resolution == again.resolution == "unresolved"


@pytest.mark.parametrize("bad_ref", ["", "  ", 0, False, None, "ent:unknown"])
def test_explicit_bad_reference_fails_closed(tmp_path: Path, bad_ref: object) -> None:
    from app.heimdal.entity_register import EntityRegisterError

    register = _register(tmp_path)
    row = _publish(_build_payload(observation_id="obs-malformed"))
    assert row is not None
    envelope = row.envelope
    # Preserve compatibility for pre-reference observations.
    read_published_observation(envelope, register=register)
    envelope["payload"]["attributions"][0]["entity_id"] = bad_ref
    with pytest.raises((ValueError, EntityRegisterError)):
        read_published_observation(envelope, register=register)
