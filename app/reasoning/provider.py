from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any, Dict, List, Tuple
from uuid import UUID

from app.components.llm.fabric import (
    ChatClient,
    LLMBackendTimeout,
    get_chat_client_for_route,
)
from app.components.llm.router import LLMRoute, LLMTaskIntent
from app.settings.models import LLMRoutingSettings, SettingsBundle
from app.settings.reasoning_route import resolve_effective_reasoning_route
from app.llm.trace import log_llm_call
from app.reasoning.prompts import SYSTEM_PROMPT, build_user_prompt
from app.reasoning.schema import ReasoningInput, ReasoningOutput, ReasoningValidationError, validate_output
from app.reasoning.models import ReasoningMode, ReasoningRun
from app.stores import get_object_store, resolve_object_store_port

_FIXTURE_PATH = Path("data") / "golden" / "reasoning_samples.jsonl"


class ReasoningRouteExecutionError(RuntimeError):
    """Execution failure carrying the immutable route selected for that call."""

    def __init__(self, route: LLMRoute, cause: Exception) -> None:
        self.route = route
        super().__init__(str(cause))


class ReasoningModelNotConfigured(RuntimeError):
    """PROD has no real model for the task, so there is no answer to give (#7212)."""


def mock_answers_forbidden() -> bool:
    # Only an explicitly selected PROD channel; ``active_environment`` also
    # defaults to prod when nothing is set, as in local runs and tests.
    return os.getenv("PKM_ENVIRONMENT", "").strip().lower() == "prod"


def _log_route_failure(
    route: LLMRoute, *, agent: str | None, kind: str | None, trace_id: str | None
) -> None:
    log_llm_call(
        provider=route.provider,
        model=route.model,
        agent=agent or "reasoning",
        kind=kind or "reasoning",
        messages=[],
        response={"outcome": "provider_failure"},
        response_text="provider_failure",
        trace_id=trace_id,
        status="failed",
    )


def _call_chat(
    *,
    task_kind: str,
    pack: Dict[str, Any],
    agent: str | None,
    kind: str | None,
    trace_id: str | None,
    llm_routing: LLMRoutingSettings | None = None,
) -> str:
    try:
        response, _ = _call_chat_with_route(
            task_kind=task_kind,
            pack=pack,
            agent=agent,
            kind=kind,
            trace_id=trace_id,
            llm_routing=llm_routing,
        )
    except ReasoningRouteExecutionError as exc:
        # Every provider-neutral reasoning caller, not only CLAIMS, records
        # the immutable route selected before its failed execution.
        _log_route_failure(exc.route, agent=agent, kind=kind or task_kind, trace_id=trace_id)
        raise
    return response


def _route_payload(route: LLMRoute) -> dict[str, object]:
    return {
        "provider": route.provider,
        "model": route.model,
        "mode": route.mode,
        "reason": route.reason,
        "degraded": route.degraded,
    }


def _call_chat_with_route(
    *,
    task_kind: str,
    pack: Dict[str, Any],
    agent: str | None,
    kind: str | None,
    trace_id: str | None,
    llm_routing: LLMRoutingSettings | None = None,
) -> tuple[str, dict[str, object]]:
    # All provider-neutral reasoning paths use the same effective resolver as
    # settings-explain and failure tracing.
    settings = SettingsBundle(llm_routing=llm_routing) if llm_routing is not None else None
    route = resolve_effective_reasoning_route(settings=settings)
    client = get_chat_client_for_route(
        LLMTaskIntent(task_kind=task_kind), selected_route=route
    )
    try:
        response = client.chat(
            task_kind,
            pack,
            agent=agent,
            kind=kind,
            trace_id=trace_id,
        )
    except Exception as exc:
        raise ReasoningRouteExecutionError(client.route, exc) from exc
    return response, _route_payload(client.route)


class BaseDeliberationAgent:
    def reason(self, reasoning_input: ReasoningInput) -> ReasoningOutput:  # pragma: no cover - interface
        raise NotImplementedError


class MockDeliberationAgent(BaseDeliberationAgent):
    def __init__(self) -> None:
        self._fixtures = self._load_fixtures()

    def _load_fixtures(self) -> Dict[str, ReasoningOutput]:
        outputs: Dict[str, ReasoningOutput] = {}
        if not _FIXTURE_PATH.exists():
            return outputs
        with _FIXTURE_PATH.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                data = json.loads(line)
                text = data.get("text", "")
                payload = {
                    "claims": data.get("claims") or [],
                    "evidence": data.get("evidence") or [],
                    "inferences": data.get("inferences") or [],
                }
                outputs[text] = ReasoningOutput.model_validate(payload)
        return outputs

    def reason(self, reasoning_input: ReasoningInput) -> ReasoningOutput:
        return self._fixtures.get(reasoning_input.text, ReasoningOutput())


class OllamaDeliberationAgent(BaseDeliberationAgent):
    def __init__(self, *, model: str | None = None) -> None:
        self.model = model or os.getenv("REASONING_MODEL", "llama3.1:8b")

    def reason(self, reasoning_input: ReasoningInput) -> ReasoningOutput:
        prompt = build_user_prompt(reasoning_input.text, [rel.model_dump() for rel in reasoning_input.relations])
        metadata = reasoning_input.metadata if isinstance(reasoning_input.metadata, dict) else {}
        trace_id = metadata.get("trace_id")
        agent = metadata.get("agent") or "reasoning"
        kind = metadata.get("kind") or metadata.get("reasoning_kind") or "reasoning.claims"

        response = _call_chat(
            task_kind="reasoning",
            pack={
                "system": SYSTEM_PROMPT,
                "user": prompt,
            },
            agent=agent,
            kind=kind,
            trace_id=trace_id,
        )
        try:
            payload = json.loads(response)
        except json.JSONDecodeError as exc:  # pragma: no cover - network path not run in CI
            raise ReasoningValidationError("reasoning output was not JSON") from exc
        return validate_output(payload)


# Backward-compatible aliases for legacy Reasoner naming.
BaseReasoner = BaseDeliberationAgent
MockReasoner = MockDeliberationAgent
OllamaReasoner = OllamaDeliberationAgent


def get_deliberation_agent() -> BaseDeliberationAgent:
    backend = os.getenv("REASONING_PROVIDER", "").strip().lower()
    llm_provider = os.getenv("LLM_PROVIDER", "").strip().lower()
    ci = os.getenv("CI", "") == "1"

    if backend in {"mock", "golden"} or (ci and backend == ""):
        return MockDeliberationAgent()

    if backend == "":
        backend = "llm"

    if backend in {"llm", "ollama"}:
        if llm_provider == "mock":
            return MockDeliberationAgent()
        return OllamaDeliberationAgent()

    return MockDeliberationAgent()


def get_reasoner() -> BaseDeliberationAgent:
    # Backward-compatible alias for DeliberationAgent provider.
    return get_deliberation_agent()


def _load_object_text(object_id: str, *, vault_binding_id: str | None = None) -> Tuple[str, dict]:
    store = resolve_object_store_port(vault_binding_id=vault_binding_id).store if vault_binding_id is not None else get_object_store()
    try:
        obj = store.get(UUID(str(object_id)))
    except Exception:
        obj = None
    payload = obj.get("payload") if obj else {}
    text = ""
    if isinstance(payload, dict):
        text = payload.get("text") or payload.get("content") or ""
    return text, payload if isinstance(payload, dict) else {}


def _reasoning_backend() -> str:
    backend = os.getenv("REASONING_PROVIDER", "").strip().lower()
    ci = os.getenv("CI", "") == "1"
    if backend in {"mock", "golden"} or (ci and backend == ""):
        return "mock"
    if backend == "":
        return "llm"
    return backend


def _reasoning_uses_mock_route() -> bool:
    if _reasoning_backend() == "mock":
        return True
    try:
        route = resolve_effective_reasoning_route()
    except Exception:
        return False
    return route.provider == "mock"


def _simple_preview(text: str, limit: int = 120) -> str:
    text = text or ""
    return text[:limit] + ("..." if len(text) > limit else "")


def run_reasoning(
    mode: ReasoningMode,
    object_ids: List[str],
    trace_id: str | None = None,
    *,
    question: str | None = None,
    context: str | None = None,
    system_prompt: str | None = None,
    answer_style: str | None = None,
    agent: str | None = None,
    kind: str | None = None,
    llm_routing: LLMRoutingSettings | None = None,
    vault_binding_id: str | None = None,
) -> ReasoningRun:
    agent_name = agent or "reasoning"
    kind_name = kind or f"reasoning.{mode.value}"
    if mode == ReasoningMode.ASK_ANSWER and kind is None:
        kind_name = "ask.answer"
    if mode == ReasoningMode.CLAIMS:
        if not object_ids:
            output = ReasoningOutput(
                outcome="missing_input", degraded_reason="missing_input"
            )
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=[],
                status="failed",
                error="no object ids provided",
                result=output.model_dump(),
            )
        object_id = object_ids[0]
        text, metadata = _load_object_text(object_id, vault_binding_id=vault_binding_id) if vault_binding_id is not None else _load_object_text(object_id)
        if not text:
            output = ReasoningOutput(
                outcome="missing_input", degraded_reason="missing_input"
            )
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=[object_id],
                status="failed",
                error="object missing or has no text",
                result=output.model_dump(),
            )
        reasoning_input = ReasoningInput(
            object_uuid=str(object_id),
            text=text,
            metadata={**metadata, "trace_id": trace_id, "agent": agent_name, "kind": kind_name},
            relations=[],
        )
        try:
            output = validate_output(get_deliberation_agent().reason(reasoning_input))
        except Exception as exc:  # pragma: no cover - defensive
            output = ReasoningOutput(
                outcome="provider_failure", degraded_reason="provider_failure"
            )
            trace_payload = {
                "outcome": output.outcome,
                "degraded_reason": output.degraded_reason,
            }
            if not isinstance(exc, ReasoningRouteExecutionError):
                failed_route = resolve_effective_reasoning_route()
                log_llm_call(
                    provider=failed_route.provider,
                    model=failed_route.model,
                    agent=agent_name,
                    kind=kind_name,
                    messages=[],
                    response=trace_payload,
                    response_text=json.dumps(trace_payload, sort_keys=True),
                    trace_id=trace_id,
                    status="failed",
                )
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=[object_id],
                status="failed",
                error=str(exc),
                result=output.model_dump(),
            )
        has_content = bool(output.claims or output.evidence or output.inferences)
        if not has_content:
            output = output.model_copy(
                update={
                    "outcome": "empty_output",
                    "degraded_reason": "empty_provider_output",
                }
            )
        result = output.model_dump()
        status_val = "ok" if has_content else "failed"
        err_val = None if has_content else "no claims or evidence produced"
        return ReasoningRun(
            mode=mode,
            trace_id=trace_id,
            object_uuids=[object_id],
            result=result,
            status=status_val,
            error=err_val,
        )
    if mode == ReasoningMode.REVIEW:
        if not object_ids:
            return ReasoningRun(mode=mode, trace_id=trace_id, object_uuids=[], status="failed", error="no object ids provided")
        object_id = object_ids[0]
        text, _ = _load_object_text(object_id, vault_binding_id=vault_binding_id) if vault_binding_id is not None else _load_object_text(object_id)
        if not text:
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=[object_id],
                status="failed",
                error="object missing or has no text",
                result={"summary": "", "issues": [], "suggestions": []},
            )
        if _reasoning_uses_mock_route():
            summary = f"Summary: {_simple_preview(text, 90)}"
            issues = ["needs review for clarity"]
            suggestions = ["Clarify objectives", "Add sources"]
            result = {"summary": summary, "issues": issues, "suggestions": suggestions}
            return ReasoningRun(mode=mode, trace_id=trace_id, object_uuids=[object_id], result=result, status="ok")
        prompt = f"NOTE:\n{text}\n\nReturn JSON with summary, issues (list), suggestions (list)."
        try:
            raw = _call_chat(
                task_kind="reasoning",
                pack={"system": "You are a reviewer that summarizes and critiques notes. Respond with JSON.", "user": prompt},
                agent=agent_name,
                kind=kind_name,
                trace_id=trace_id,
            )
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("review output was not a JSON object")
        except Exception as exc:
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=[object_id],
                status="failed",
                error=str(exc),
                result={"summary": "", "issues": [], "suggestions": []},
            )
        summary = str(data.get("summary") or "").strip()
        issues = data.get("issues") or []
        suggestions = data.get("suggestions") or []
        ok = bool(summary or issues or suggestions)
        return ReasoningRun(
            mode=mode,
            trace_id=trace_id,
            object_uuids=[object_id],
            result={"summary": summary, "issues": issues, "suggestions": suggestions},
            status="ok" if ok else "failed",
            error=None if ok else "empty review result",
        )
    if mode == ReasoningMode.RANKING:
        texts: List[Tuple[str, str]] = []
        for oid in object_ids:
            text, _ = _load_object_text(oid, vault_binding_id=vault_binding_id) if vault_binding_id is not None else _load_object_text(oid)
            if text:
                texts.append((oid, text))
        if not texts:
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=list(object_ids),
                status="failed",
                error="no candidate texts found",
                result={"ranking": []},
            )
        if _reasoning_uses_mock_route():
            ranking = []
            for idx, (oid, text) in enumerate(texts):
                score = max(0.0, 1.0 - 0.05 * idx)
                ranking.append({"object_uuid": oid, "score": score, "reason": _simple_preview(text, 80)})
            status_val = "ok" if any((entry.get("reason") or "").strip() for entry in ranking) else "failed"
            error_val = None if status_val == "ok" else "ranking has no reasons"
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=list(object_ids),
                result={"ranking": ranking},
                status=status_val,
                error=error_val,
            )
        prompt_lines = ["You rank candidate notes for the given question. Return JSON {\"ranking\": [{\"object_uuid\":\"...\",\"score\":0-1,\"reason\":\"...\"}]}." ]
        if question:
            prompt_lines.append(f"Question: {question}")
        prompt_lines.append("Candidates:")
        for oid, text in texts:
            prompt_lines.append(f"- {oid}: {_simple_preview(text, 180)}")
        prompt = "\n".join(prompt_lines)
        try:
            raw = _call_chat(
                task_kind="reasoning",
                pack={"system": "You are a ranking agent. Respond with JSON ranking.", "user": prompt},
                agent=agent_name,
                kind=kind_name,
                trace_id=trace_id,
            )
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("ranking output was not a JSON object")
        except Exception as exc:
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=list(object_ids),
                status="failed",
                error=str(exc),
                result={"ranking": []},
            )
        ranking = data.get("ranking") or []
        ok = bool(ranking) and any((entry.get("reason") or "").strip() for entry in ranking)
        return ReasoningRun(
            mode=mode,
            trace_id=trace_id,
            object_uuids=list(object_ids),
            result={"ranking": ranking},
            status="ok" if ok else "failed",
            error=None if ok else "ranking has no reasons" if ranking else "no ranking produced",
        )
    if mode == ReasoningMode.PLANNING:
        goal = (question or "").strip()
        if not goal:
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=list(object_ids),
                status="failed",
                error="goal is required for planning mode",
                result={"plan": "", "steps": []},
            )
        context_lines: List[str] = []
        for oid in object_ids:
            text, _ = _load_object_text(oid, vault_binding_id=vault_binding_id) if vault_binding_id is not None else _load_object_text(oid)
            if text:
                context_lines.append(f"- {oid}: {_simple_preview(text, 180)}")
        backend = _reasoning_backend()
        provider = (os.getenv("LLM_PROVIDER") or "mock").strip().lower()
        provider = "mock" if provider in {"", "fake"} else provider
        if backend == "mock" or provider == "mock":
            result = {
                "plan": f"MOCK_PLAN: {goal}",
                "steps": [
                    "Clarify the goal and its constraints.",
                    "Identify the relevant context and assumptions.",
                    "Outline the concrete steps that reach the goal.",
                ],
            }
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=list(object_ids),
                result=result,
                status="ok",
            )
        user_lines = [f"Goal: {goal}"]
        if context_lines:
            user_lines.append("")
            user_lines.append("Context:")
            user_lines.extend(context_lines)
        sys_prompt = system_prompt or (
            "You are a planning assistant. Return JSON with plan (str) and steps (list of str)."
        )
        try:
            raw = _call_chat(
                task_kind="plan",
                pack={"system": sys_prompt, "user": "\n".join(user_lines)},
                agent=agent_name,
                kind=kind_name,
                trace_id=trace_id,
            )
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("planning output was not a JSON object")
            plan_text = str(data.get("plan") or "").strip()
            raw_steps = data.get("steps") or []
            # Keep the documented {"plan": str, "steps": list[str]} contract even
            # when the model returns a scalar or a list of non-strings.
            steps = [str(step) for step in raw_steps] if isinstance(raw_steps, list) else []
        except Exception as exc:
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=list(object_ids),
                status="failed",
                error=str(exc),
                result={"plan": "", "steps": []},
            )
        ok = bool(plan_text or steps)
        return ReasoningRun(
            mode=mode,
            trace_id=trace_id,
            object_uuids=list(object_ids),
            result={"plan": plan_text, "steps": steps},
            status="ok" if ok else "failed",
            error=None if ok else "empty planning result",
        )
    if mode == ReasoningMode.ASK_ANSWER:
        backend = _reasoning_backend()
        scoped_settings = (
            SettingsBundle(llm_routing=llm_routing) if llm_routing is not None else None
        )
        route = resolve_effective_reasoning_route(settings=scoped_settings)
        is_mock_provider = route.provider == "mock"
        if not question:
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=list(object_ids),
                status="failed",
                error="question is required for ask_answer mode",
                result={"answer": ""},
            )
        if backend == "mock" or is_mock_provider:
            if mock_answers_forbidden():
                raise ReasoningModelNotConfigured(
                    "No model is configured for questions. Set default_reasoning in settings/llm_routing.md."
                )
            preview = _simple_preview(context or "", 160)
            answer_text = f"MOCK_ASK_ANSWER: {question}"
            if preview:
                answer_text = f"{answer_text} | context: {preview}"
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=list(object_ids),
                result={"answer": answer_text},
                llm_route=_route_payload(route),
                status="ok",
            )
        user_lines = [f"Question: {question}"]
        if context:
            user_lines.append("")
            user_lines.append("Sources:")
            user_lines.append(context)
        user_prompt = "\n".join(user_lines).strip()
        sys_prompt = system_prompt or (
            "You answer questions using only the provided sources. Prefer vault-origin and hot-zone items when present."
        )
        route_payload: dict[str, object] | None = None
        try:
            raw, route_payload = _call_chat_with_route(
                task_kind="ask",
                pack={"system": sys_prompt, "user": user_prompt},
                agent=agent_name,
                kind=kind_name,
                trace_id=trace_id,
                llm_routing=llm_routing,
            )
            answer_text = (raw or "").strip()
        except LLMBackendTimeout:
            raise
        except Exception as exc:
            if isinstance(exc, ReasoningRouteExecutionError):
                route_payload = _route_payload(exc.route)
                _log_route_failure(exc.route, agent=agent_name, kind=kind_name, trace_id=trace_id)
            return ReasoningRun(
                mode=mode,
                trace_id=trace_id,
                object_uuids=list(object_ids),
                status="failed",
                error=str(exc),
                result={"answer": ""},
                llm_route=route_payload,
            )
        status_val = "ok" if answer_text else "failed"
        err_val = None if status_val == "ok" else "empty answer"
        return ReasoningRun(
            mode=mode,
            trace_id=trace_id,
            object_uuids=list(object_ids),
            result={"answer": answer_text},
            status=status_val,
            error=err_val,
            llm_route=route_payload,
        )
    return ReasoningRun(
        mode=mode,
        trace_id=trace_id,
        object_uuids=list(object_ids),
        status="failed",
        error=f"mode {mode.value} not implemented",
    )


def run_reasoning_claims_for_object(object_id: str, trace_id: str | None = None, *, vault_binding_id: str | None = None) -> ReasoningOutput:
    run = (run_reasoning(ReasoningMode.CLAIMS, [object_id], trace_id=trace_id, vault_binding_id=vault_binding_id)
           if vault_binding_id is not None else run_reasoning(ReasoningMode.CLAIMS, [object_id], trace_id=trace_id))
    if isinstance(run.result, dict):
        try:
            return ReasoningOutput.model_validate(run.result)
        except Exception:
            return ReasoningOutput()
    return ReasoningOutput()


__all__ = [
    "get_deliberation_agent",
    "get_reasoner",
    "BaseDeliberationAgent",
    "BaseReasoner",
    "MockDeliberationAgent",
    "OllamaDeliberationAgent",
    "MockReasoner",
    "OllamaReasoner",
    "run_reasoning",
    "ReasoningMode",
    "ReasoningRun",
    "run_reasoning_claims_for_object",
]
