"""HEIM-6: an attribution upgrade needs an explicit event pointing back to its evidence."""

from copy import deepcopy
from uuid import uuid4

import pytest

from app.heimdal.observation_log import count_observations, read_observations_from
from tests.heimdal.test_publish import _build_payload, _publish, _reset_heimdal_stores  # noqa: F401


@pytest.mark.parametrize("family", ["attributions", "entity_mentions"])
@pytest.mark.parametrize("upgrade", [{"resolution": "resolved"}, {"confidence": 0.96}])
def test_upgrade_requires_correction(family: str, upgrade: dict) -> None:
    initial = _build_payload(observation_id="obs-base")
    initial[family][0].update(resolution="unresolved", confidence=0.35)
    assert _publish(initial) is not None

    improved = deepcopy(initial)
    improved[family][0].update(upgrade)
    with pytest.raises(ValueError, match="correction"):
        _publish(improved)
    assert count_observations() == 1
    assert read_observations_from(0)[0].envelope["payload"][family] == initial[family]

    improved["supersedes"] = "obs-unrelated"
    with pytest.raises(ValueError, match="correction"):
        _publish(improved)
    assert count_observations() == 1

    improved["supersedes"] = "obs-base"
    improved["observation_id"] = "obs-correction"
    assert _publish(improved) is not None
    assert _publish(deepcopy(improved)) is None
    assert count_observations() == 2


def test_retries_and_independent_observations_are_allowed() -> None:
    initial = _build_payload(observation_id="obs-base")
    assert _publish(initial) is not None
    lowered = deepcopy(initial)
    lowered["attributions"][0].update(resolution="ambiguous", confidence=0.2)
    assert _publish(lowered) is not None
    assert _publish(initial) is None
    other = deepcopy(initial)
    other["observation_id"] = "obs-independent"
    assert _publish(other) is not None
    assert count_observations() == 3

def test_intervening_omission_preserves_evidence() -> None:
    initial = _build_payload(observation_id=f"obs-{uuid4()}")
    assert _publish(initial) is not None
    assert _publish(dict(initial, entity_mentions=[])) is not None
    changed = deepcopy(initial)
    changed["entity_mentions"][0]["resolution"] = "resolved"
    with pytest.raises(ValueError, match="correction"):
        _publish(changed)


@pytest.mark.pg
def test_intervening_omission_preserves_evidence_pg() -> None:
    test_intervening_omission_preserves_evidence()


def test_duplicate_mention_cannot_hide_an_upgrade() -> None:
    initial = _build_payload(observation_id="obs-duplicate")
    assert _publish(initial) is not None
    changed = deepcopy(initial)
    mention = changed["entity_mentions"][0]
    changed["entity_mentions"].insert(0, dict(mention, resolution="resolved"))
    with pytest.raises(ValueError, match="duplicate"):
        _publish(changed)
    assert count_observations() == 1
