"""Tests for the read-only retention assessor (#6716)."""

from __future__ import annotations

import ast
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.model_access.ollama_http import OllamaHttpAdapter
from app.retention import assessor as assessor_module
from app.retention.assessor import (
    AssessmentRequest,
    EvidenceItem,
    LocalModelBinding,
    UnknownProfileVersionError,
    assess_artifact,
    local_model_from_env,
)
from app.retention.policy_profile import load_policy_profile

FIXED_NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
SECRET_EXCERPT = "CONFIDENTIAL-EXCERPT-7f3a"


class FakeLocalModel:
    def __init__(self, response: dict[str, Any] | str | Exception) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    def complete(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        if isinstance(self.response, Exception):
            raise self.response
        if isinstance(self.response, str):
            return self.response
        return json.dumps(self.response)


def _binding(response: dict[str, Any] | str | Exception) -> LocalModelBinding:
    return LocalModelBinding(client=FakeLocalModel(response), model="llama3.1:8b")


def _request(*items: EvidenceItem, profile_version: int = 1) -> AssessmentRequest:
    return AssessmentRequest(
        artifact_ref={"artifact_id": "meeting-audio-42", "version": "sha256:abc"},
        artifact_class="meeting_raw_audio",
        evidence_bundle=items,
        profile_version=profile_version,
        trace_id="trace-1",
    )


def _audio_with_good_transcript() -> tuple[EvidenceItem, ...]:
    return (
        EvidenceItem(
            evidence_id="ev-transcript",
            signal="transcript_quality_and_raw_audio_value",
            value="complete transcript, high quality",
            excerpt=SECRET_EXCERPT,
        ),
        EvidenceItem(evidence_id="ev-access", signal="access_frequency_and_recent_use", value=0),
        EvidenceItem(
            evidence_id="ev-size", signal="file_size_and_available_storage", value=480_000_000
        ),
    )


def _judgment(**overrides: Any) -> dict[str, Any]:
    base = {
        "score": 0.2,
        "confidence": 0.9,
        "rationale": "A complete high-quality transcript makes the raw audio replaceable.",
        "evidence_ids": ["ev-transcript", "ev-access"],
        "evidence_conflict": False,
    }
    base.update(overrides)
    return base


def test_returns_full_typed_record() -> None:
    binding = _binding(_judgment())

    record = assess_artifact(
        _request(*_audio_with_good_transcript()),
        local_model=binding,
        clock=lambda: FIXED_NOW,
    )

    assert record.outcome == "assessed"
    assert record.score == pytest.approx(0.2)
    assert record.band == "low"
    assert record.confidence == pytest.approx(0.9)
    assert record.rationale
    assert record.evidence_ids == ("ev-transcript", "ev-access")
    assert record.profile_version == 1
    assert record.assessed_at == FIXED_NOW
    assert record.recommends_candidacy is True
    prov = record.provenance
    assert prov.capability == "artifact_retention_assessment"
    assert prov.provider == "ollama-local"
    assert prov.model == "llama3.1:8b"
    assert prov.artifact_ref.artifact_id == "meeting-audio-42"
    assert prov.trace_id == "trace-1"
    assert prov.evidence_ids == record.evidence_ids
    # The band comes from the profile cut-offs, not from the model.
    medium = assess_artifact(
        _request(*_audio_with_good_transcript()),
        local_model=_binding(_judgment(score=0.5)),
    )
    assert medium.band == "medium"
    assert medium.recommends_candidacy is False


def test_no_local_model_returns_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RETENTION_ASSESSOR_MODEL", raising=False)

    record = assess_artifact(_request(*_audio_with_good_transcript()))

    assert record.outcome == "unavailable"
    assert record.score is None and record.band is None and record.confidence is None
    assert record.recommends_candidacy is False


@pytest.mark.parametrize(
    "response",
    [
        "not json",
        json.dumps({"score": 0.1}),
        json.dumps(_judgment(evidence_ids=["ev-unknown"])),
        RuntimeError("boom"),
    ],
)
def test_invalid_or_failed_model_output_is_unavailable(response: Any) -> None:
    record = assess_artifact(
        _request(*_audio_with_good_transcript()), local_model=_binding(response)
    )

    assert record.outcome == "unavailable"
    assert record.band is None
    assert record.recommends_candidacy is False


def test_insufficient_evidence_no_candidacy() -> None:
    # Missing evidence: the model is not asked and nothing becomes a candidate.
    missing_model = FakeLocalModel(_judgment())
    missing = assess_artifact(
        _request(), local_model=LocalModelBinding(client=missing_model, model="m")
    )
    assert missing.outcome == "insufficient_evidence"
    assert missing.recommends_candidacy is False
    assert missing_model.calls == []

    # Conflicting evidence.
    conflicting = assess_artifact(
        _request(*_audio_with_good_transcript()),
        local_model=_binding(_judgment(evidence_conflict=True)),
    )
    assert conflicting.outcome == "insufficient_evidence"
    assert conflicting.band is None
    assert conflicting.recommends_candidacy is False

    # Low confidence: a Low band below candidacy.min_confidence is no candidacy signal.
    min_conf = load_policy_profile().candidacy.min_confidence
    low_conf = assess_artifact(
        _request(*_audio_with_good_transcript()),
        local_model=_binding(_judgment(confidence=min_conf - 0.05)),
    )
    assert low_conf.outcome == "assessed"
    assert low_conf.band == "low"
    assert low_conf.recommends_candidacy is False
    assert low_conf.reason == "below_min_confidence"


def test_size_or_age_alone_not_decisive() -> None:
    size = EvidenceItem(
        evidence_id="ev-size", signal="file_size_and_available_storage", value=9_000_000_000
    )
    age = EvidenceItem(evidence_id="ev-age", signal="artifact_age", value=900)

    # Only size/age evidence: refused before any model call.
    model = FakeLocalModel(_judgment(evidence_ids=["ev-size"]))
    only = assess_artifact(
        _request(size, age), local_model=LocalModelBinding(client=model, model="m")
    )
    assert only.outcome == "insufficient_evidence"
    assert only.band is None
    assert only.recommends_candidacy is False
    assert model.calls == []

    other = EvidenceItem(
        evidence_id="ev-effort", signal="human_effort_and_development", value="heavily edited"
    )
    # Model leans on size alone, or on age alone, to land below High: refused.
    for cited in (["ev-size"], ["ev-age"], ["ev-size", "ev-age"]):
        record = assess_artifact(
            _request(size, age, other),
            local_model=_binding(_judgment(score=0.1, evidence_ids=cited)),
        )
        assert record.outcome == "insufficient_evidence", cited
        assert record.band is None
        assert record.recommends_candidacy is False

    # Size/age alongside substantive evidence may inform the judgment.
    mixed = assess_artifact(
        _request(size, age, other),
        local_model=_binding(_judgment(score=0.1, evidence_ids=["ev-size", "ev-effort"])),
    )
    assert mixed.outcome == "assessed"
    assert mixed.band == "low"


_FORBIDDEN_IMPORT_PREFIXES = (
    "shutil",
    "sqlite3",
    "sqlalchemy",
    "psycopg",
    "app.db",
    "app.archival",
    "app.outbox",
    "app.storage",
    "app.llm.adapter",
    "openai",
    "anthropic",
    "requests",
)
_FORBIDDEN_CALLS = {
    "unlink",
    "remove",
    "rmdir",
    "rmtree",
    "rename",
    "replace",
    "move",
    "write_text",
    "write_bytes",
    "delete",
    "truncate",
    "execute",
    "commit",
}


def test_assessor_is_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = Path(assessor_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in _FORBIDDEN_CALLS, node.func.attr
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "open"
    for name in imported:
        assert not name.startswith(_FORBIDDEN_IMPORT_PREFIXES), name

    # Behavioral check: a full assessment leaves the filesystem untouched.
    artifact = tmp_path / "audio.wav"
    artifact.write_bytes(b"RIFF....")
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in tmp_path.rglob("*")}
    monkeypatch.chdir(tmp_path)
    record = assess_artifact(
        _request(*_audio_with_good_transcript()), local_model=_binding(_judgment())
    )
    after = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in tmp_path.rglob("*")}
    assert record.outcome == "assessed"
    assert before == after


def test_logs_carry_no_content(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="app.retention.assessor")
    record = assess_artifact(
        _request(*_audio_with_good_transcript()), local_model=_binding(_judgment())
    )
    assert caplog.records
    for log in caplog.records:
        rendered = json.dumps(log.__dict__, default=str)
        assert SECRET_EXCERPT not in rendered
        assert record.rationale not in rendered


def test_unknown_profile_version_is_refused() -> None:
    with pytest.raises(UnknownProfileVersionError):
        assess_artifact(
            _request(*_audio_with_good_transcript(), profile_version=2),
            local_model=_binding(_judgment()),
        )


def test_no_remote_call_in_local_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    # A remote provider is configured in the generic env; the assessor must not touch it.
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.example.invalid/v1")
    monkeypatch.setenv("RETENTION_ASSESSOR_MODEL", "llama3.1:8b")
    for key in ("OLLAMA_BASE_URL", "OLLAMA_URL", "OLLAMA_HOST"):
        monkeypatch.delenv(key, raising=False)

    def _no_remote(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("remote provider called")

    import app.llm.adapter as llm_adapter

    monkeypatch.setattr(llm_adapter, "generate", _no_remote)
    monkeypatch.setattr("requests.post", _no_remote)
    monkeypatch.setattr("requests.Session.request", _no_remote)

    # The OpenAI-compatible base URL is never used as a local fallback.
    assert local_model_from_env() is None
    unconfigured = assess_artifact(_request(*_audio_with_good_transcript()))
    assert unconfigured.outcome == "unavailable"

    # A non-loopback "local" endpoint is refused rather than dialled.
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://models.example.invalid:11434")
    assert local_model_from_env() is None
    assert assess_artifact(_request(*_audio_with_good_transcript())).outcome == "unavailable"

    # A loopback endpoint is the only destination ever dialled.
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        body = {"message": {"role": "assistant", "content": json.dumps(_judgment())}}
        return httpx.Response(200, json=body)

    adapter = OllamaHttpAdapter(
        base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(handler)
    )
    record = assess_artifact(
        _request(*_audio_with_good_transcript()),
        local_model=LocalModelBinding(client=adapter, model="llama3.1:8b"),
    )
    assert record.outcome == "assessed"
    assert seen == ["http://127.0.0.1:11434/api/chat"]
    assert not hasattr(assessor_module, "generate")


def test_contentless_evidence_is_insufficient() -> None:
    """KD-FB87598956B3: an id plus a signal, with no value or excerpt, is not evidence."""
    contentless = (
        EvidenceItem(evidence_id="ev-transcript", signal="transcript_quality_and_raw_audio_value"),
        EvidenceItem(
            evidence_id="ev-access", signal="access_frequency_and_recent_use", value="  ", excerpt=""
        ),
    )
    model = FakeLocalModel(_judgment())
    record = assess_artifact(
        _request(*contentless), local_model=LocalModelBinding(client=model, model="m")
    )
    assert record.outcome == "insufficient_evidence"
    assert record.reason == "no_evidence"
    assert record.recommends_candidacy is False
    assert record.band is None
    assert model.calls == []

    # Alongside substantive evidence, a contentless item is never shown to or citable by the model.
    effort = EvidenceItem(
        evidence_id="ev-effort", signal="human_effort_and_development", value="heavily edited"
    )
    model = FakeLocalModel(_judgment(evidence_ids=["ev-transcript"]))
    record = assess_artifact(
        _request(*contentless, effort), local_model=LocalModelBinding(client=model, model="m")
    )
    sent = json.loads(model.calls[0]["user_input"])["evidence"]
    assert [item["evidence_id"] for item in sent] == ["ev-effort"]
    assert record.outcome == "unavailable"
    assert record.reason == "model_output_invalid"
    assert record.recommends_candidacy is False

    # Falsy but real values (0, False) still count as content.
    zero = EvidenceItem(evidence_id="ev-zero", signal="access_frequency_and_recent_use", value=0)
    no = EvidenceItem(evidence_id="ev-no", signal="human_effort_and_development", value=False)
    assert zero.has_content and no.has_content
    assert not contentless[0].has_content and not contentless[1].has_content


def test_post_inference_size_or_age_only_keeps_provenance() -> None:
    """KD-E88AE37A0EF0: a record produced after the model ran names that model."""
    size = EvidenceItem(
        evidence_id="ev-size", signal="file_size_and_available_storage", value=9_000_000_000
    )
    age = EvidenceItem(evidence_id="ev-age", signal="artifact_age", value=900)
    other = EvidenceItem(
        evidence_id="ev-effort", signal="human_effort_and_development", value="heavily edited"
    )

    post = assess_artifact(
        _request(size, age, other),
        local_model=_binding(_judgment(score=0.1, evidence_ids=["ev-size"])),
    )
    assert post.outcome == "insufficient_evidence" and post.reason == "size_or_age_only"
    assert post.provenance.provider == assessor_module.LOCAL_PROVIDER
    assert post.provenance.model == "llama3.1:8b"

    model = FakeLocalModel(_judgment())
    pre = assess_artifact(
        _request(size, age), local_model=LocalModelBinding(client=model, model="m")
    )
    assert pre.reason == "size_or_age_only" and model.calls == []
    assert pre.provenance.provider is None and pre.provenance.model is None

    empty = assess_artifact(_request(), local_model=_binding(_judgment()))
    assert empty.reason == "no_evidence"
    assert empty.provenance.provider is None and empty.provenance.model is None


def test_declared_host_local_ollama_host(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("OLLAMA_URL", "OLLAMA_HOST", "OPENAI_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RETENTION_ASSESSOR_MODEL", "qwen2.5:3b")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434")

    # Undeclared, the Compose hostname is refused.
    monkeypatch.delenv("RETENTION_ASSESSOR_HOST_LOCAL_HOSTS", raising=False)
    assert local_model_from_env() is None

    # Declared exactly, it is accepted; other names, credentials and paths still are not.
    monkeypatch.setenv("RETENTION_ASSESSOR_HOST_LOCAL_HOSTS", " Ollama ,")
    binding = local_model_from_env()
    assert binding is not None and binding.model == "qwen2.5:3b"
    for refused in (
        "http://ollama.example.com:11434",
        "https://ollama:11434",
        "http://user:pw@ollama:11434",
        "http://ollama:11434/proxy",
    ):
        monkeypatch.setenv("OLLAMA_BASE_URL", refused)
        assert local_model_from_env() is None, refused

    # Other adapter callers keep the loopback-only default.
    with pytest.raises(ValueError):
        OllamaHttpAdapter(base_url="http://ollama:11434")


def test_dev_overlay_binds_assessor() -> None:
    import yaml

    class Loader(yaml.SafeLoader):
        pass

    # Compose merge tags (`!override`, `!reset`): only the plain value matters here.
    def _plain(loader: yaml.SafeLoader, _suffix: str, node: yaml.Node) -> object:
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node)
        if isinstance(node, yaml.MappingNode):
            return loader.construct_mapping(node)
        return loader.construct_scalar(node)  # type: ignore[arg-type]

    Loader.add_multi_constructor("!", _plain)
    text = (Path(__file__).resolve().parents[2] / "docker-compose.dev.yml").read_text()
    overlay = yaml.load(text, Loader=Loader)  # noqa: S506 - SafeLoader subclass
    for service in ("api", "worker"):
        env = overlay["services"][service]["environment"]
        assert env["RETENTION_ASSESSOR_HOST_LOCAL_HOSTS"] == "ollama"
        assert env["RETENTION_ASSESSOR_MODEL"]
