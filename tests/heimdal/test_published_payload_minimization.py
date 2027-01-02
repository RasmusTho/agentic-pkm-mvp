"""HEIM-4: opaque references may cross the publication seam, raw capture may not."""

import pytest

from app.events.topic_schema_registry import TopicSchemaViolation
from app.events.types import HEIMDAL_OBSERVATION_PUBLISHED
from app.heimdal.observation_log import count_observations
from app.heimdal.publish import publish_observation
from tests.heimdal.test_publish import _build_payload, _publish, _reset_heimdal_stores  # noqa: F401


@pytest.mark.parametrize("field", ["raw_payload", "raw_bytes", "audio_bytes", "raw_data"])
def test_raw_payload_rejected(field: str) -> None:
    payload = _build_payload(observation_id="obs-minimized")
    payload[field] = [0, 1, 160, 91]
    with pytest.raises(TopicSchemaViolation):
        _publish(payload)
    assert count_observations() == 0

    del payload[field]
    assert _publish(payload) is not None
    assert count_observations() == 1


@pytest.mark.parametrize("container", ["content_structure", "meta", "content"])
def test_nested_capture_cannot_bypass_full_publish(container: str) -> None:
    payload = _build_payload(observation_id="obs-nested")
    meta = {}
    target = meta if container == "meta" else payload[container]
    if container == "content":
        payload["content"] = b"capture"
    else:
        target["segments"] = [{"raw": {"frame": "capture"}}]
    with pytest.raises(TopicSchemaViolation):
        publish_observation(
            topic=HEIMDAL_OBSERVATION_PUBLISHED,
            observation_id=payload["observation_id"],
            source="heimdal.capture",
            payload=payload,
            meta=meta,
        )
    assert count_observations() == 0
