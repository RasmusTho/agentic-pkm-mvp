"""Server-owned Product profile, dev gate and MARR-only credential boundary."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
from threading import Lock
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from llm_contract import SystemOneJudgmentRequest

from app.model_access.product_judgment_contract import (
    PRODUCT_JUDGMENT_PROFILE,
    JudgmentSelection,
    ProductJudgmentResult,
    validate_product_request,
)
from app.model_access.typesafe_adapter import (
    TYPESAFE_SDK_VERSION,
    TypeSafeAdapter,
    TypeSafeAdapterError,
    strict_json_object,
)
from app.model_access.typesafe_acceptance_marker import (
    acceptance_state_directory_from_environment,
)
from app.model_access.typesafe_host_secret_port import TypeSafeHostSecretOperations


PRODUCT_TYPESAFE_PROFILE_PATH = (
    Path(__file__).resolve().parents[2] / "config/model_access/product_typesafe_profile.json"
)
_PINNED_MODEL = re.compile(r"^jev-[0-9]+\.[0-9]+\.[0-9]+$")


class _PinnedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    provider: Literal["typesafe"]
    model: str = Field(pattern=r"^jev-[0-9]+\.[0-9]+\.[0-9]+$")


class _ProductProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    version: Literal[1]
    owner: Literal["product"]
    selected_profile: Literal["product.canvas_intent.v1"]
    profiles: dict[str, _PinnedModel]
    supported_models: list[str] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def _supported_pinned_profile(self) -> "_ProductProfile":
        if set(self.profiles) != {PRODUCT_JUDGMENT_PROFILE}:
            raise ValueError("unknown profile")
        if (
            len(set(self.supported_models)) != len(self.supported_models)
            or any(_PINNED_MODEL.fullmatch(model) is None for model in self.supported_models)
            or self.profiles[self.selected_profile].model not in self.supported_models
        ):
            raise ValueError("unsupported pinned model")
        return self


def resolve_product_typesafe_profile(
    path: Path = PRODUCT_TYPESAFE_PROFILE_PATH,
) -> JudgmentSelection:
    raw = path.read_bytes()
    if len(raw) > 8192:
        raise ValueError("profile invalid")
    policy = _ProductProfile.model_validate(json.loads(raw, object_pairs_hook=strict_json_object))
    return JudgmentSelection(
        model=policy.profiles[policy.selected_profile].model, sdk_version=TYPESAFE_SDK_VERSION
    )


class ProductTypeSafeExecutor:
    """Every request is terminal. A one-call acceptance server has no restart/replay promise."""

    def __init__(
        self,
        *,
        mode: str = "disabled",
        runtime_channel: str = "dev",
        profile_path: Path = PRODUCT_TYPESAFE_PROFILE_PATH,
        adapter: TypeSafeAdapter | None = None,
        host_secret_operations: TypeSafeHostSecretOperations | None = None,
        acceptance_state_directory: Path | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self._mode = mode
        self._runtime_channel = runtime_channel
        self._profile_path = profile_path
        self._adapter = adapter or TypeSafeAdapter()
        self._host_secret_operations = host_secret_operations
        self._environment = os.environ if environment is None else dict(environment)
        self._acceptance_state_directory = (
            acceptance_state_directory
            if acceptance_state_directory is not None
            else acceptance_state_directory_from_environment(self._environment)
        )
        self._lock = Lock()

    @classmethod
    def from_host_environment(
        cls,
        environment: Mapping[str, str] | None = None,
        *,
        host_secret_operations: TypeSafeHostSecretOperations | None = None,
    ) -> "ProductTypeSafeExecutor":
        env = os.environ if environment is None else environment
        # Existing bootstrap attests the dedicated process identity. Mode changes
        # are operator-owned; no checked-in configuration enables runtime calls.
        valid_server = (
            env.get("HOST_SECRET_BOOTSTRAP_CONSUMER") == "marr-server-dev"
            and env.get("HOST_SECRET_BOOTSTRAP_CHANNEL") == "dev"
        )
        return cls(
            mode=env.get("MODEL_ACCESS_PRODUCT_TYPESAFE_MODE", "disabled")
            if valid_server
            else "disabled",
            runtime_channel=env.get("HOST_SECRET_BOOTSTRAP_CHANNEL", ""),
            environment=env,
            host_secret_operations=host_secret_operations,
        )

    def execute(self, request: SystemOneJudgmentRequest) -> ProductJudgmentResult:
        unavailable = ProductJudgmentResult(outcome="unavailable_before_send")
        selection = None
        try:
            request = validate_product_request(request)
            if self._runtime_channel != "dev" or self._mode not in {
                "acceptance_once",
                "accepted_dev",
            }:
                return unavailable
            host_secret_operations = self._host_secret_operations
            if host_secret_operations is None:
                return unavailable
            selection = resolve_product_typesafe_profile(self._profile_path)
            with self._lock:
                if self._mode == "acceptance_once":
                    if not host_secret_operations.consume_acceptance_once(
                        "product", self._acceptance_state_directory
                    ):
                        return unavailable
            api_key = host_secret_operations.resolve_typesafe_provider_key()
        except Exception:
            return unavailable
        try:
            judgment, usage = self._adapter.judge(request, model=selection.model, api_key=api_key)
        except TypeSafeAdapterError as exc:
            return ProductJudgmentResult(outcome=exc.outcome, selection=selection)
        except Exception:
            return ProductJudgmentResult(
                outcome="outcome_unknown_after_dispatch", selection=selection
            )
        try:
            return ProductJudgmentResult(
                outcome="success", selection=selection, judgment=judgment, usage=usage
            )
        except Exception:
            return ProductJudgmentResult(outcome="response_invalid", selection=selection)
