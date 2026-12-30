"""Contract test for the structured claims extractor (YSNV2-05)."""

import json

import pytest

from app.knowledge_acquisition.extraction_registry import ExtractionError
from app.knowledge_acquisition.extractors.claims_extractor import run
from app.knowledge_acquisition.extractors.synthesis_extractor import run as run_synthesis


NORMALIZED = {
    "source_content_identity": "sha256:claims-fixture",
    "language": "fr",
    "segments": [{"start": 0.0, "end": 2.0, "text": "Le texte source."}],
}


def _completion(raw: str):
    def complete(*, system: str, user: str, trace_id=None, max_tokens=None) -> str:
        return raw

    return complete


def test_claim_wording_and_paraphrase_are_structurally_distinct() -> None:
    payload = {
        "claims": [{
            "source_wording": "Le texte source.",
            "system_paraphrase": "The source provides its text.",
            "anchors": [{"segment_index": 0, "start": 0.0, "end": 2.0}],
        }]
    }
    assert run(NORMALIZED, complete=_completion(json.dumps(payload))) == payload

    payload["claims"][0]["system_paraphrase"] = "Le texte source."
    with pytest.raises(ExtractionError, match="must remain distinct"):
        run(NORMALIZED, complete=_completion(json.dumps(payload)))


def test_non_swedish_paraphrase_language_is_rejected() -> None:
    payload = {
        "claims": [{
            "source_wording": "The source wording.",
            "system_paraphrase": "Le texte source est important.",
            "anchors": [{"segment_index": 0, "start": 0.0, "end": 2.0}],
        }]
    }

    with pytest.raises(ExtractionError, match="system_paraphrase language"):
        run(NORMALIZED, complete=_completion(json.dumps(payload)))


def test_synthesis_rejects_any_invalid_anchor_before_persistence() -> None:
    payload = {
        "synthesis_sentences": [{
            "text": "Cats sleep frequently.",
            "anchors": [
                {"segment_index": 0, "start": 0.0, "end": 2.0},
                {"segment_index": 0, "start": 2.0, "end": 3.0},
            ],
        }],
        "model_confidence": 0.8,
    }

    with pytest.raises(ExtractionError, match="synthesis anchor is not resolvable"):
        run_synthesis({**NORMALIZED, "language": "en"}, complete=_completion(json.dumps(payload)))


@pytest.mark.parametrize("extract", [run, run_synthesis])
def test_product_anchor_projection(monkeypatch, extract):
    from app.components.llm import fabric
    from app.model_access.codex_cli import _schema_tree_is_bounded

    class ProductClient:
        def chat(self, ref, pack, *, kind, response_format, **kwargs):
            assert kind == ("extract.claims" if extract is run else "extract.synthesis")
            assert _schema_tree_is_bounded(response_format)
            assert "segment_index" in pack["system"]
            item = {"anchors": [{"segment_index": 1}, {"segment_index": 0}]}
            if extract is run:
                item.update(source_wording="Le texte source.", system_paraphrase="The source provides its text.")
                return json.dumps({"claims": [item]})
            item["text"] = "The source provides its text."
            return json.dumps({"synthesis_sentences": [item], "model_confidence": 0.9})

    monkeypatch.setattr(fabric, "get_chat_client", lambda intent: ProductClient())
    normalized = dict(NORMALIZED, segments=[*NORMALIZED["segments"], {"start": 2.125, "end": 7.875, "text": "Suite."}])
    payload = extract(normalized)
    key = "claims" if extract is run else "synthesis_sentences"
    assert payload[key][0]["anchors"] == [
        {"segment_index": 1, "start": 2.125, "end": 7.875},
        {"segment_index": 0, "start": 0.0, "end": 2.0},
    ]


@pytest.mark.parametrize("index", [-1, True, 1, 0.5, 0.0, "0"])
def test_invalid_product_anchor(monkeypatch, index):
    from app.components.llm import fabric

    class ProductClient:
        def chat(self, *args, **kwargs):
            return json.dumps({"synthesis_sentences": [{
                "text": "The passage states a fact.",
                "anchors": [{"segment_index": 0}, {"segment_index": index}],
            }], "model_confidence": 0.9})

    monkeypatch.setattr(fabric, "get_chat_client", lambda intent: ProductClient())
    with pytest.raises(ExtractionError, match="schema violation|segment index"):
        run_synthesis(NORMALIZED)
