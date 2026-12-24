"""Public module boundaries and substitution contracts for issue #6873."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace

from app.context_bundles.schema import (
    AuthorityFlags,
    BundleScope,
    BundleTrigger,
    ContextBundle,
    ExpiryPosture,
)
from app.outbox.durable import payload_fingerprint
from scripts.package_registry import (
    MIGRATED_CONSUMER_PATHS,
    production_public_interface_violations,
    public_interface_violations,
)


def _write(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _make_boundary_fixture(root: Path) -> None:
    packages = {
        "knowledge": ("artifact_identity", "listing", "note_uuid"),
        "search": ("service",),
        "orientation": ("bundle_consumer",),
        "retrieval": ("capability", "evidence_reader", "hybrid"),
        "events": ("schema",),
        "outbox": ("claims", "diagnostics", "durable", "events", "producers"),
    }
    for package, public_modules in packages.items():
        _write(root, f"app/{package}/__init__.py", "")
        for module in (*public_modules, "private_impl"):
            _write(root, f"app/{package}/{module}.py", "")


def test_public_interfaces_only(tmp_path: Path) -> None:
    """Allowed imports pass; direct, local, and sibling-layer private imports fail."""

    _make_boundary_fixture(tmp_path)
    permitted = _write(
        tmp_path,
        "app/consumer.py",
        """\
from app.knowledge import make_note_locator
from app.search.service import search
from app.orientation.bundle_consumer import build_orientation_frame_from_bundle
from app.retrieval.evidence_reader import EvidenceRecord
from app.events.schema import OutboxEvent
from app.outbox.durable import write_outbox_event

def consume():
    from app.knowledge.listing import list_notes
    from app.outbox.claims import claim_next
    return (make_note_locator, search, build_orientation_frame_from_bundle,
            EvidenceRecord, OutboxEvent, write_outbox_event, list_notes, claim_next)
""",
    )
    assert public_interface_violations([permitted], repo_root=tmp_path) == ()

    cases = (
        ("direct", "import app.knowledge.private_impl as implementation\n", "app.knowledge"),
        (
            "local",
            "def consume():\n    from app.search import private_impl as implementation\n",
            "app.search",
        ),
        (
            "same-layer",
            "from app.orientation import private_impl as implementation\n",
            "app.orientation",
        ),
        (
            "from-package-alias",
            "from app.retrieval import private_impl as implementation\n",
            "app.retrieval",
        ),
        ("event-schema", "import app.events.private_impl as implementation\n", "app.events"),
        ("delivery", "from app.outbox import private_impl as implementation\n", "app.outbox"),
    )
    for name, source, contract_root in cases:
        injected = _write(tmp_path, f"app/sibling_layer_{name}.py", source)
        violations = public_interface_violations([injected], repo_root=tmp_path)
        assert len(violations) == 1
        violation = violations[0]
        assert violation.contract
        assert violation.source == f"app.sibling_layer_{name}"
        assert violation.target == f"{contract_root}.private_impl"
        assert violation.line == (1 if name != "local" else 2)
        assert violation.kind in {"import", "from"}
        assert violation.alias == "implementation"

    assert all(path.startswith("app/") and path.endswith(".py") for path in MIGRATED_CONSUMER_PATHS)
    assert production_public_interface_violations() == ()


def _load_consumer(path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _bundle() -> ContextBundle:
    return ContextBundle(
        id="bundle-1",
        created_at=datetime.now(timezone.utc),
        trigger=BundleTrigger(type="orientation"),
        intended_use=["orient"],
        scope=BundleScope(),
        authority=AuthorityFlags(may_answer=True, may_orient=True),
        expiry=ExpiryPosture(),
    )


def _consumer_source() -> str:
    return """\
from app.knowledge import make_note_locator
from app.search.service import search
from app.orientation.bundle_consumer import build_orientation_frame_from_bundle
from app.retrieval.evidence_reader import EvidenceRecord
from app.events.schema import make_outbox_event
from app.outbox.durable import payload_fingerprint

def consume(bundle):
    locator = make_note_locator("notes/example.md", vault="demo")
    hits = search("question", k=1)
    record = EvidenceRecord(
        artifact_ref="artifact-1", object_id="e-1", text="evidence",
        scope="demo", binding_id="binding-1",
    )
    event = make_outbox_event("test.event", source="contract-test")
    try:
        frame = build_orientation_frame_from_bundle(bundle)
        orientation = frame.bundle_id
    except Exception:
        orientation = "refused"
    return {
        "note": locator.path,
        "search": "ready" if hits else "degraded",
        "event": event.event,
        "evidence": record.object_id,
        "orientation": orientation,
        "fingerprint": payload_fingerprint({"content": "same"}),
    }
"""


def test_consumer_substitution_contracts(tmp_path: Path, monkeypatch) -> None:
    """The unchanged consumer accepts replacement implementations and preserves refusal/degradation."""

    consumer_path = _write(tmp_path, "consumer.py", _consumer_source())
    real = _load_consumer(consumer_path, "_module_contract_real_consumer")
    real_result = real.consume(_bundle())
    assert real_result["note"] == "notes/example.md"
    assert real_result["search"] == "degraded"
    assert real_result["event"] == "test.event"
    assert real_result["evidence"] == "e-1"
    assert real_result["orientation"] == "bundle-1"
    assert real_result["fingerprint"] == payload_fingerprint({"content": "same"})

    class ReplacementEvidenceRecord:
        def __init__(self, **_: object) -> None:
            self.object_id = "replacement-e-1"

    replacements = {
        "app.knowledge": ModuleType("app.knowledge"),
        "app.search.service": ModuleType("app.search.service"),
        "app.orientation.bundle_consumer": ModuleType("app.orientation.bundle_consumer"),
        "app.retrieval.evidence_reader": ModuleType("app.retrieval.evidence_reader"),
        "app.events.schema": ModuleType("app.events.schema"),
        "app.outbox.durable": ModuleType("app.outbox.durable"),
    }
    replacements["app.knowledge"].make_note_locator = lambda *_a, **_k: SimpleNamespace(
        path="replacement/note.md"
    )
    replacements["app.search.service"].search = lambda *_a, **_k: ["replacement-hit"]

    def refuse(_bundle):
        raise RuntimeError("replacement refuses unauthorized bundle")

    replacements["app.orientation.bundle_consumer"].build_orientation_frame_from_bundle = refuse
    replacements["app.retrieval.evidence_reader"].EvidenceRecord = ReplacementEvidenceRecord
    replacements["app.events.schema"].make_outbox_event = lambda event, **_: SimpleNamespace(
        event=f"replacement:{event}"
    )
    replacements["app.outbox.durable"].payload_fingerprint = lambda *_a, **_k: (
        "replacement-fingerprint"
    )

    with monkeypatch.context() as patch:
        for name, replacement in replacements.items():
            patch.setitem(sys.modules, name, replacement)
        substituted = _load_consumer(consumer_path, "_module_contract_substituted_consumer")
        result = substituted.consume(_bundle())

    assert result == {
        "note": "replacement/note.md",
        "search": "ready",
        "event": "replacement:test.event",
        "evidence": "replacement-e-1",
        "orientation": "refused",
        "fingerprint": "replacement-fingerprint",
    }
