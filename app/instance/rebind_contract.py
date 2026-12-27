"""Dependency-light wire contract for durable settings-rebind receipts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from app.instance.errors import RegistryError


SETTINGS_REBIND_WATCHER_SCHEMA = "settings_rebind_watcher.v1"
SETTINGS_REBIND_WATCHER_FILENAME_TEMPLATE = "settings-rebind-watcher-r{revision}.json"
_STAGES = {"acknowledged", "drained", "completed"}
_SCAN_KINDS = {"pre_commit", "post_commit", "recovery"}
_EVIDENCE_KINDS = {"transaction", "first_adoption_recovery"}

def _checksum(payload: Mapping[str, object]) -> str:
    encoded = json.dumps(
        dict(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _required_text(value: object, *, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise RegistryError(f"settings rebind watcher {name} is invalid")
    return value


def _optional_text(value: object, *, name: str) -> str | None:
    if value is None:
        return None
    return _required_text(value, name=name)


def _revision(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise RegistryError("settings rebind watcher desired revision is invalid")
    return value


def _mtime(value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise RegistryError("settings rebind watcher observation mtime is invalid")
    return float(value)


def settings_rebind_watcher_receipt_path(
    state_dir: Path,
    desired_revision: int,
) -> Path:
    revision = _revision(desired_revision)
    return state_dir / SETTINGS_REBIND_WATCHER_FILENAME_TEMPLATE.format(
        revision=revision
    )


@dataclass(frozen=True)
class BufferedObservation:
    watcher: str
    relative_path: str
    content_hash: str
    mtime: float
    trace_id: str | None

    def as_payload(self) -> dict[str, object]:
        return {
            "watcher": self.watcher,
            "relativePath": self.relative_path,
            "contentHash": self.content_hash,
            "mtime": self.mtime,
            "traceId": self.trace_id,
        }

    @classmethod
    def from_payload(cls, value: object) -> BufferedObservation:
        if not isinstance(value, dict) or set(value) != {
            "watcher",
            "relativePath",
            "contentHash",
            "mtime",
            "traceId",
        }:
            raise RegistryError("settings rebind watcher buffer entry is invalid")
        mtime = value["mtime"]
        return cls(
            watcher=_required_text(value["watcher"], name="observation watcher"),
            relative_path=_required_text(
                value["relativePath"], name="observation relative path"
            ),
            content_hash=_required_text(
                value["contentHash"], name="observation content hash"
            ),
            mtime=_mtime(mtime),
            trace_id=_optional_text(value["traceId"], name="observation trace id"),
        )


@dataclass(frozen=True)
class RebindScanReceipt:
    scan_kind: str
    desired_revision: int
    observed_at: str
    watcher_ticks: dict[str, int]

    def as_payload(self) -> dict[str, object]:
        return {
            "scanKind": self.scan_kind,
            "desiredRevision": self.desired_revision,
            "observedAt": self.observed_at,
            "watcherTicks": dict(sorted(self.watcher_ticks.items())),
        }

    @classmethod
    def from_payload(cls, value: object) -> RebindScanReceipt:
        if not isinstance(value, dict) or set(value) != {
            "scanKind",
            "desiredRevision",
            "observedAt",
            "watcherTicks",
        }:
            raise RegistryError("settings rebind watcher scan receipt is invalid")
        scan_kind = value["scanKind"]
        if scan_kind not in _SCAN_KINDS:
            raise RegistryError("settings rebind watcher scan kind is invalid")
        raw_ticks = value["watcherTicks"]
        if not isinstance(raw_ticks, dict):
            raise RegistryError("settings rebind watcher tick receipt is invalid")
        ticks: dict[str, int] = {}
        for name, count in raw_ticks.items():
            if (
                not isinstance(name, str)
                or not name
                or not isinstance(count, int)
                or isinstance(count, bool)
                or count < 0
            ):
                raise RegistryError("settings rebind watcher tick receipt is invalid")
            ticks[name] = count
        return cls(
            scan_kind=scan_kind,
            desired_revision=_revision(value["desiredRevision"]),
            observed_at=_required_text(value["observedAt"], name="scan timestamp"),
            watcher_ticks=ticks,
        )


@dataclass(frozen=True)
class SettingsRebindWatcherReceipt:
    desired_revision: int
    # ``None`` only for a first adoption: the env-root watcher already scans
    # the candidate root, which then serves as its own old root (#5644).
    prior_binding_id: str | None
    candidate_binding_id: str | None
    stage: str
    buffer: tuple[BufferedObservation, ...]
    acknowledgement: RebindScanReceipt | None
    drain_receipt: RebindScanReceipt | None
    resume_ready_at: str | None
    evidence_kind: str = "transaction"
    recovery_scan: RebindScanReceipt | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema": SETTINGS_REBIND_WATCHER_SCHEMA,
            "desiredRevision": self.desired_revision,
            "priorBindingId": self.prior_binding_id,
            "candidateBindingId": self.candidate_binding_id,
            "stage": self.stage,
            "buffer": [item.as_payload() for item in self.buffer],
            "acknowledgement": (
                self.acknowledgement.as_payload()
                if self.acknowledgement is not None
                else None
            ),
            "drainReceipt": (
                self.drain_receipt.as_payload()
                if self.drain_receipt is not None
                else None
            ),
            "resumeReadyAt": self.resume_ready_at,
        }
        if self.evidence_kind != "transaction" or self.recovery_scan is not None:
            payload["evidenceKind"] = self.evidence_kind
            payload["recoveryScan"] = (
                self.recovery_scan.as_payload()
                if self.recovery_scan is not None
                else None
            )
        payload["checksum"] = _checksum(payload)
        return payload

    @classmethod
    def from_payload(cls, value: object) -> SettingsRebindWatcherReceipt:
        fields = {
            "schema",
            "desiredRevision",
            "priorBindingId",
            "candidateBindingId",
            "stage",
            "buffer",
            "acknowledgement",
            "drainReceipt",
            "resumeReadyAt",
            "checksum",
        }
        optional_fields = {"evidenceKind", "recoveryScan"}
        if not isinstance(value, dict) or set(value) not in (
            fields,
            fields | optional_fields,
        ):
            raise RegistryError("settings rebind watcher receipt shape is invalid")
        if value["schema"] != SETTINGS_REBIND_WATCHER_SCHEMA:
            raise RegistryError("settings rebind watcher receipt schema is invalid")
        checksum = value["checksum"]
        expected = _checksum({key: item for key, item in value.items() if key != "checksum"})
        if not isinstance(checksum, str) or checksum != expected:
            raise RegistryError("settings rebind watcher receipt checksum is invalid")
        stage = value["stage"]
        if stage not in _STAGES:
            raise RegistryError("settings rebind watcher receipt stage is invalid")
        raw_buffer = value["buffer"]
        if not isinstance(raw_buffer, list):
            raise RegistryError("settings rebind watcher buffer is invalid")
        acknowledgement = (
            RebindScanReceipt.from_payload(value["acknowledgement"])
            if value["acknowledgement"] is not None
            else None
        )
        drain_receipt = (
            RebindScanReceipt.from_payload(value["drainReceipt"])
            if value["drainReceipt"] is not None
            else None
        )
        evidence_kind = value.get("evidenceKind", "transaction")
        if evidence_kind not in _EVIDENCE_KINDS:
            raise RegistryError("settings rebind watcher evidence kind is invalid")
        recovery_scan = (
            RebindScanReceipt.from_payload(value["recoveryScan"])
            if value.get("recoveryScan") is not None
            else None
        )
        if evidence_kind == "transaction":
            if acknowledgement is None:
                raise RegistryError("settings rebind watcher acknowledgement is missing")
            if acknowledgement.scan_kind != "pre_commit":
                raise RegistryError("settings rebind watcher acknowledgement is invalid")
            if stage in {"drained", "completed"} and drain_receipt is None:
                raise RegistryError("settings rebind watcher drain receipt is missing")
            if drain_receipt is not None and drain_receipt.scan_kind != "post_commit":
                raise RegistryError("settings rebind watcher drain receipt is invalid")
            if recovery_scan is not None:
                raise RegistryError("transaction watcher receipt has recovery evidence")
        else:
            if (
                stage != "completed"
                or value["priorBindingId"] is not None
                or acknowledgement is not None
                or drain_receipt is not None
                or raw_buffer
                or recovery_scan is None
                or recovery_scan.scan_kind != "recovery"
            ):
                raise RegistryError(
                    "first-adoption recovery evidence is incomplete or ambiguous"
                )
        resume_ready_at = _optional_text(
            value["resumeReadyAt"], name="resume-ready timestamp"
        )
        if stage == "completed" and resume_ready_at is None:
            raise RegistryError("settings rebind watcher resume receipt is missing")
        desired_revision = _revision(value["desiredRevision"])
        for scan in (acknowledgement, drain_receipt):
            if scan is not None and scan.desired_revision != desired_revision:
                raise RegistryError("settings rebind watcher receipt revisions disagree")
        if recovery_scan is not None and recovery_scan.desired_revision != desired_revision:
            raise RegistryError("settings rebind watcher recovery revision disagrees")
        return cls(
            desired_revision=desired_revision,
            prior_binding_id=_optional_text(
                value["priorBindingId"], name="prior binding"
            ),
            candidate_binding_id=_required_text(
                value["candidateBindingId"], name="candidate binding"
            ) if value["candidateBindingId"] is not None else None,
            stage=stage,
            buffer=tuple(BufferedObservation.from_payload(item) for item in raw_buffer),
            acknowledgement=acknowledgement,
            drain_receipt=drain_receipt,
            resume_ready_at=resume_ready_at,
            evidence_kind=evidence_kind,
            recovery_scan=recovery_scan,
        )


def load_settings_rebind_watcher_receipt(path: Path) -> SettingsRebindWatcherReceipt:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except Exception as exc:
        raise RegistryError("settings rebind watcher receipt is unreadable") from exc
    return SettingsRebindWatcherReceipt.from_payload(payload)
