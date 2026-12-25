from __future__ import annotations

from typing import Any, Generic, Protocol, TypeVar


class PlanMetadata(Protocol):
    @property
    def source_object_uuid(self) -> str: ...


class PlanTrigger(Protocol):
    @property
    def event_id(self) -> str: ...


class StoredPlan(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def meta(self) -> PlanMetadata: ...

    @property
    def trigger(self) -> PlanTrigger | None: ...


PlanT = TypeVar("PlanT", bound=StoredPlan)


class PlanStore(Generic[PlanT]):
    def save(self, plan: PlanT) -> None:
        raise NotImplementedError

    def get(self, plan_id: str) -> PlanT | None:
        raise NotImplementedError

    def list_by_event(self, event_id: str) -> list[PlanT]:
        raise NotImplementedError

    def list_by_object(self, object_uuid: str) -> list[PlanT]:
        raise NotImplementedError


class MemoryPlanStore(PlanStore[PlanT]):
    def __init__(self) -> None:
        self._plans: dict[str, PlanT] = {}
        self._by_event: dict[str, list[str]] = {}
        self._event_by_plan: dict[str, str] = {}

    def save(self, plan: PlanT) -> None:
        # Validate every indexed field before changing either index.
        try:
            plan_id = plan.id
            object_id = plan.meta.source_object_uuid
            trigger = plan.trigger
            event_id = trigger.event_id if trigger is not None else None
        except AttributeError as exc:
            raise ValueError("plan is missing persistence metadata") from exc
        if not isinstance(plan_id, str) or not plan_id:
            raise ValueError("plan identifier must be a nonempty string")
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("plan source object identifier must be a nonempty string")
        if event_id is not None and not isinstance(event_id, str):
            raise ValueError("plan event identifier must be a string")

        previous_event = self._event_by_plan.get(plan_id)
        if previous_event and previous_event != event_id:
            slots = self._by_event[previous_event]
            slots.remove(plan_id)
            if not slots:
                del self._by_event[previous_event]
            del self._event_by_plan[plan_id]
        self._plans[plan_id] = plan
        if event_id:
            slots = self._by_event.setdefault(event_id, [])
            if plan_id not in slots:
                slots.append(plan_id)
            self._event_by_plan[plan_id] = event_id

    def get(self, plan_id: str) -> PlanT | None:
        return self._plans.get(plan_id)

    def list_by_event(self, event_id: str) -> list[PlanT]:
        return [self._plans[pid] for pid in self._by_event.get(event_id, [])]

    def list_by_object(self, object_uuid: str) -> list[PlanT]:
        return [
            plan for plan in self._plans.values() if plan.meta.source_object_uuid == object_uuid
        ]


# The application composition retains the existing shared in-process store.
# Its callers may use different implementations of the indexed contract.
_PLAN_STORE: MemoryPlanStore[Any] | None = None


def get_plan_store() -> PlanStore[Any]:
    global _PLAN_STORE
    if _PLAN_STORE is None:
        _PLAN_STORE = MemoryPlanStore()
    return _PLAN_STORE


def reset_plan_store() -> None:
    global _PLAN_STORE
    _PLAN_STORE = MemoryPlanStore()


__all__ = [
    "StoredPlan",
    "PlanStore",
    "MemoryPlanStore",
    "get_plan_store",
    "reset_plan_store",
]
