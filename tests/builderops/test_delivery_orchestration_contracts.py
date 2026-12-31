from __future__ import annotations

import hashlib
from typing import ClassVar

import pytest
from pydantic import ValidationError

from app.builderops.delivery_orchestration_contracts import (
    CanonicalDeliveryContract,
    NonEmptyStr,
    RepositoryId,
    Sha256,
    UtcTimestamp,
    canonical_hash,
    canonical_json,
)


class _Contract(CanonicalDeliveryContract):
    contract_family: ClassVar[str] = "test"

    name: NonEmptyStr
    repository: RepositoryId
    digest: Sha256
    observed_at: UtcTimestamp


def _payload(**overrides: object) -> dict[str, object]:
    return {
        "name": "exempel å",
        "repository": "RasmusTho/Agentic-PKM-MVP",
        "digest": "a" * 64,
        "observed_at": "2026-12-31T08:00:00Z",
    } | overrides


def test_canonical_json_has_one_stable_representation() -> None:
    assert canonical_json({"b": [1, None], "a": "å"}) == '{"a":"å","b":[1,null]}'
    # Stored receipts depend on this exact digest.
    assert canonical_hash({"b": 1, "a": 2}) == (
        "d3626ac30a87e6f7a6428233b3c68299976865fa5508e4267c5415c76af7a772"
    )
    with pytest.raises(ValueError):
        canonical_json({"value": float("nan")})


def test_contract_hash_matches_its_canonical_bytes() -> None:
    contract = _Contract(**_payload())
    assert contract.repository == "rasmustho/agentic-pkm-mvp"
    assert contract.canonical_bytes() == canonical_json(contract).encode("utf-8")
    assert contract.content_hash == hashlib.sha256(contract.canonical_bytes()).hexdigest()
    assert contract.content_hash == canonical_hash(contract)
    assert _Contract.model_validate_json(contract.canonical_bytes()) == contract


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": "  "},
        {"name": 1},
        {"repository": "no-owner"},
        {"digest": "A" * 64},
        {"observed_at": "2026-12-31T08:00:00+00:00"},
        {"observed_at": "2026-02-30T08:00:00Z"},
        {"unexpected": "field"},
    ],
)
def test_contract_rejects_invalid_values(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _Contract(**_payload(**overrides))


def test_contract_is_immutable() -> None:
    contract = _Contract(**_payload())
    with pytest.raises(ValidationError):
        contract.name = "changed"  # type: ignore[misc]
