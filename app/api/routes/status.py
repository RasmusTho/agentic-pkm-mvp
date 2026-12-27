from __future__ import annotations

from fastapi import APIRouter

from app.observability.status_model import SystemStatus
from app.observability.status_service import get_system_status

router = APIRouter()


@router.get("/status", response_model=SystemStatus)
async def status() -> SystemStatus:
    from app.ops.host_secret_bootstrap import load_runtime_secret_values

    return get_system_status(runtime_secret_lookup=load_runtime_secret_values)


__all__ = ["router"]
