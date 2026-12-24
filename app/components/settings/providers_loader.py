"""Strict loader for the declared model-provider census.

The running Product paths deliberately retain their compiled local provider
sets, so for Product this module remains an authoring and verification surface
rather than a routing dependency. The Builder Model Access resolver
(`app/builderops/model_access_resolver.py`, ADR-0064 / MAS-05) consumes the
Builder-owned inquiry, CKM, and design-agent mappings: it selects provider,
model, effective identity, and the declared credential identifier from these
exact mappings.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal, TypeAlias

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


DEFAULT_PROVIDER_CENSUS_PATH = Path("docs/settings/models/providers.yaml")

BuilderReasoningEffort: TypeAlias = Literal[
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
]
ProviderReasoningEffort: TypeAlias = Literal[
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
]
BuilderSelectionIntent: TypeAlias = Literal[
    "coordination",
    "general_delivery",
    "strong_reasoning",
    "verification",
]
_BUILDER_SELECTION_INTENTS = frozenset(
    {"coordination", "general_delivery", "strong_reasoning", "verification"}
)


class ProviderCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    structured_output: bool = False
    native_tools: bool = False
    system_prompt_channel: bool = False
    deterministic_execution: bool = False
    embedding_dimensions: int | None = Field(default=None, ge=1, le=4096)


class DeclaredModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    effective_identity: str = Field(min_length=1)
    capabilities: ProviderCapabilities
    # None means unknown; an empty list explicitly declares no reasoning effort.
    reasoning_efforts: list[ProviderReasoningEffort] | None = None

    @model_validator(mode="after")
    def _validate_reasoning_efforts(self) -> "DeclaredModel":
        if (
            self.reasoning_efforts is not None
            and len(self.reasoning_efforts) != len(set(self.reasoning_efforts))
        ):
            raise ValueError("declared model reasoning efforts must be unique")
        return self


class ProviderEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    kinds: set[Literal["chat", "embedding"]] = Field(min_length=1)
    tier: Literal["local", "paid", "test"]
    capabilities: ProviderCapabilities
    # Declared provider API endpoint. It is provider-owned census data, never
    # caller configuration; a runtime resolver reads it and no caller may supply
    # or override it.
    api_endpoint: str | None = None
    paid_eligible_task_kinds: list[str] = Field(default_factory=list)
    credential_identifiers: list[str] = Field(default_factory=list)
    excluded_model_families: list[str] = Field(default_factory=list)
    models: list[DeclaredModel] = Field(default_factory=list)


class ProviderProjection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    site: str = Field(min_length=1)
    providers: set[str] = Field(default_factory=set)


class KnownDivergence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    site: str = Field(min_length=1)
    divergent_members: set[str] = Field(min_length=1)
    declared_on: str = Field(min_length=1)
    issue: str = Field(pattern=r"^https://github\.com/[^/]+/[^/]+/issues/\d+$")


class TierMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    requires: set[Literal["structured_output", "native_tools", "system_prompt_channel", "deterministic_execution"]] = Field(default_factory=set)


class BuilderExecutionProfile(TierMapping):
    """Configured provider/model binding for one Builder capability tier."""

    model_config = ConfigDict(extra="forbid")

    capability_tier: Literal["spark", "luna", "terra", "sol"]
    reasoning_effort: BuilderReasoningEffort
    selectable_models: list[str] = Field(default_factory=list)
    model_reasoning_efforts: dict[str, BuilderReasoningEffort] = Field(
        default_factory=dict
    )
    selection_intents: list[BuilderSelectionIntent] = Field(default_factory=list)
    selection_intent_reasoning_efforts: dict[
        BuilderSelectionIntent, BuilderReasoningEffort
    ] = Field(default_factory=dict)
    selection_intent_models: dict[BuilderSelectionIntent, str] = Field(
        default_factory=dict
    )


class ModelInquiryProfile(BaseModel):
    """Provider-free acceptance and capability binding for Model Inquiry."""

    model_config = ConfigDict(extra="forbid")

    acceptance_mode: Literal["single_target"]
    capability_tier: str = Field(min_length=1)
    perspectives: list[Literal["synthesis", "verification"]]
    operational_transport: str = Field(min_length=1)
    target_intent: "ModelInquiryTargetIntent"


class ModelInquiryTargetIntent(BaseModel):
    """Declared neutral request policy for one Model Inquiry capability."""

    model_config = ConfigDict(extra="forbid")

    capability_tier: Literal["economy", "standard", "frontier"]
    reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh"]
    determinism_required: bool
    output_schema_ref: str = Field(min_length=1)
    independence: Literal["none"]
    fallback_requirement: Literal["fallback_forbidden"]
    side_effect_class: Literal["advisory_review"]


class DesignAgentProfile(TierMapping):
    model_config = ConfigDict(extra="forbid")

    design_agent_id: str = Field(min_length=1)
    role: str = Field(min_length=1)
    capability_tier: str = Field(min_length=1)
    credential_identifier: str = Field(min_length=1)


class RuntimeChannelMappings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product: dict[str, dict[str, TierMapping]] = Field(default_factory=dict)
    builder: dict[str, dict[str, TierMapping]] = Field(default_factory=dict)
    builder_execution: dict[str, dict[str, BuilderExecutionProfile]] = Field(
        default_factory=dict
    )
    model_inquiry: dict[str, ModelInquiryProfile] = Field(default_factory=dict)
    design_agent_profiles: dict[str, list[DesignAgentProfile]] = Field(
        default_factory=dict
    )


class ProviderCensus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    providers: list[ProviderEntry] = Field(min_length=1)
    projections: list[ProviderProjection] = Field(default_factory=list)
    known_divergences: list[KnownDivergence] = Field(default_factory=list)
    runtime_channels: RuntimeChannelMappings

    @model_validator(mode="after")
    def _validate_unique_provider_and_model_ids(self) -> "ProviderCensus":
        provider_ids = [provider.id for provider in self.providers]
        if len(provider_ids) != len(set(provider_ids)):
            raise ValueError("Provider census contains duplicate provider ids")
        for provider in self.providers:
            model_ids = [model.id for model in provider.models]
            if len(model_ids) != len(set(model_ids)):
                raise ValueError(f"Provider census contains duplicate models for {provider.id}")
        mappings: list[TierMapping] = []
        for runtime in (self.runtime_channels.product, self.runtime_channels.builder):
            mappings.extend(mapping for channel in runtime.values() for mapping in channel.values())
        mappings.extend(
            profile
            for profiles in self.runtime_channels.builder_execution.values()
            for profile in profiles.values()
        )
        mappings.extend(
            profile
            for profiles in self.runtime_channels.design_agent_profiles.values()
            for profile in profiles
        )
        for mapping in mappings:
            provider = self.provider(mapping.provider)
            model = next((item for item in provider.models if item.id == mapping.model), None)
            if model is None:
                raise ValueError(f"Provider census mapping references undeclared model {mapping.provider}/{mapping.model}")
            for capability in mapping.requires:
                if not getattr(model.capabilities, capability) and not getattr(provider.capabilities, capability):
                    raise ValueError(
                        f"Provider census mapping {mapping.provider}/{mapping.model} lacks {capability}"
                    )
            if (
                isinstance(mapping, DesignAgentProfile)
                and mapping.credential_identifier not in provider.credential_identifiers
            ):
                raise ValueError(
                    f"Provider census role profile {mapping.role} uses undeclared credential "
                    f"{mapping.credential_identifier}"
                )
            if isinstance(mapping, BuilderExecutionProfile):
                selectable_models = mapping.selectable_models or [mapping.model]
                if mapping.model not in selectable_models:
                    raise ValueError(
                        "Builder execution profile default model must be selectable"
                    )
                if len(selectable_models) != len(set(selectable_models)):
                    raise ValueError(
                        f"Builder execution profile contains duplicate selectable models "
                        f"for {mapping.provider}/{mapping.capability_tier}"
                    )
                unmapped_models = set(mapping.model_reasoning_efforts) - set(
                    selectable_models
                )
                if unmapped_models:
                    raise ValueError(
                        "Builder execution profile maps reasoning effort for a non-selectable model "
                        f"{mapping.provider}/{sorted(unmapped_models)[0]}"
                    )
                for selectable_model_id in selectable_models:
                    selectable_model = next(
                        (
                            item
                            for item in provider.models
                            if item.id == selectable_model_id
                        ),
                        None,
                    )
                    if selectable_model is None:
                        raise ValueError(
                            "Builder execution profile references an undeclared selectable model "
                            f"{mapping.provider}/{selectable_model_id}"
                        )
                    for capability in mapping.requires:
                        if not getattr(selectable_model.capabilities, capability) and not getattr(
                            provider.capabilities, capability
                        ):
                            raise ValueError(
                                "Builder execution selectable model "
                                f"{mapping.provider}/{selectable_model_id} lacks {capability}"
                            )
                if len(mapping.selection_intents) != len(set(mapping.selection_intents)):
                    raise ValueError(
                        "Builder execution profile contains duplicate selection intents "
                        f"for {mapping.provider}/{mapping.capability_tier}"
                    )
                if not set(mapping.selection_intent_reasoning_efforts) <= set(
                    mapping.selection_intents
                ):
                    raise ValueError(
                        "Builder execution profile maps reasoning effort for an unassigned "
                        "selection intent"
                    )
                if not set(mapping.selection_intent_models) <= set(mapping.selection_intents):
                    raise ValueError(
                        "Builder execution profile maps a model for an unassigned "
                        "selection intent"
                    )
                invalid_intent_models = set(mapping.selection_intent_models.values()) - set(
                    selectable_models
                )
                if invalid_intent_models:
                    raise ValueError(
                        "Builder execution profile maps a selection intent to a "
                        "non-selectable model "
                        f"{mapping.provider}/{sorted(invalid_intent_models)[0]}"
                    )
        if set(self.runtime_channels.model_inquiry) != set(
            self.runtime_channels.builder_execution
        ):
            raise ValueError(
                "Model Inquiry profiles must cover every Builder execution channel"
            )
        for channel, profile in self.runtime_channels.model_inquiry.items():
            if profile.perspectives != ["synthesis", "verification"]:
                raise ValueError(
                    "Model Inquiry must declare the ordered neutral perspectives"
                )
            execution_profile = self.runtime_channels.builder_execution[channel].get(
                profile.capability_tier
            )
            if execution_profile is None:
                raise ValueError(
                    "Model Inquiry capability has no Builder execution profile"
                )
        expected_design_roles = {
            "claude-design-via-claude-code": "design.claude",
            "codex": "design.codex",
            "fable": "design.fable",
        }
        if set(self.runtime_channels.design_agent_profiles) != set(
            self.runtime_channels.builder
        ):
            raise ValueError(
                "Design-agent profiles must cover every declared Builder channel"
            )
        if set(self.runtime_channels.builder_execution) != set(
            self.runtime_channels.builder
        ):
            raise ValueError(
                "Builder execution profiles must cover every declared Builder channel"
            )
        expected_execution_tiers = {"spark", "luna", "terra", "sol"}
        for channel, profiles in self.runtime_channels.builder_execution.items():
            if set(profiles) != expected_execution_tiers:
                raise ValueError(
                    "Builder execution profiles must declare exactly spark, luna, terra, and sol"
                )
            if any(
                profile.capability_tier != capability
                for capability, profile in profiles.items()
            ):
                raise ValueError(
                    "Builder execution profile key must match capability_tier"
                )
            assignments = {
                intent: [
                    capability
                    for capability, profile in profiles.items()
                    if intent in profile.selection_intents
                ]
                for intent in _BUILDER_SELECTION_INTENTS
            }
            for intent, capabilities in assignments.items():
                if len(capabilities) != 1:
                    raise ValueError(
                        "Builder execution channel must assign each selection intent "
                        f"exactly once: {channel}/{intent} -> {capabilities}"
                    )
        for profiles in self.runtime_channels.design_agent_profiles.values():
            actual = {
                profile.design_agent_id: profile.role
                for profile in profiles
            }
            if actual != expected_design_roles or len(profiles) != len(actual):
                raise ValueError(
                    "Design-agent profiles must declare exactly the supported domain roles"
                )
        return self

    def provider(self, provider_id: str) -> ProviderEntry:
        for provider in self.providers:
            if provider.id == provider_id:
                return provider
        raise KeyError(provider_id)

    def projection(self, site: str) -> set[str]:
        for projection in self.projections:
            if projection.site == site:
                return set(projection.providers)
        raise KeyError(site)


class ProviderProjectionDriftError(ValueError):
    """A live allowlist differs from its census projection without a receipt."""


def assert_provider_projection(census: ProviderCensus, site: str, actual: set[str]) -> None:
    """Fail closed unless the exact projection difference has a dated issue receipt."""
    expected = census.projection(site)
    difference = actual ^ expected
    if not difference:
        return
    declared = set().union(
        *(item.divergent_members for item in census.known_divergences if item.site == site)
    )
    if difference <= declared:
        return
    raise ProviderProjectionDriftError(
        f"provider allowlist drift at {site}: actual={actual}, expected={expected}, "
        f"undeclared={difference - declared}"
    )


# Same safe schema through libyaml when available. The resolver re-reads the
# census on every use, and the pure-Python parser costs ~0.3 s per read.
_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _read_yaml(path: Path) -> dict[str, object]:
    payload = yaml.load(path.read_text(encoding="utf-8"), Loader=_SAFE_LOADER) or {}  # noqa: S506 - safe loader
    if not isinstance(payload, dict):
        raise ValueError(f"Provider census at {path} must be a mapping")
    return payload


def load_provider_census(path: Path | None = None) -> ProviderCensus:
    raw_path = os.getenv("PROVIDER_CENSUS_PATH")
    # An explicit path is an authority-bearing dependency injection seam.  It
    # must win over ambient process state; otherwise a caller can replace a
    # resolver's pinned census (including provider endpoints) after the
    # resolver has selected its trusted source.  Callers that intentionally
    # retain the legacy environment-configured settings path omit ``path``.
    census_path = path or (Path(raw_path) if raw_path else DEFAULT_PROVIDER_CENSUS_PATH)
    try:
        return ProviderCensus(**_read_yaml(census_path))
    except ValidationError as exc:
        raise ValueError(f"Invalid provider census at {census_path}: {exc}") from exc
