"""Management surface for the authenticated personal scope only."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from dojoagents.dashboard.auth import LegacyLocalPrincipalProvider, get_session_principal
from dojoagents.memory.admin import PersonalMemory
from dojoagents.memory.jobs import ScopedWorker
from dojoagents.memory.interfaces.store import Conflict
from dojoagents.sessions.models import SessionPrincipal

router = APIRouter(prefix="/memory", tags=["memory"])


def personal_memory(request: Request, principal: SessionPrincipal = Depends(get_session_principal)):
    provider = getattr(request.app.state, "principal_provider", None)
    if provider is None or isinstance(provider, LegacyLocalPrincipalProvider):
        if not request.client or request.client.host not in ("127.0.0.1", "::1") or request.url.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise HTTPException(403, "Local memory requires loopback")
    if request.headers.get("origin", str(request.base_url).rstrip("/")) != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "Cross-origin memory access denied")
    runtime = getattr(request.app.state, "runtime", None)
    worker = getattr(getattr(runtime, "agent", None), "memory_sync_worker", None)
    if not isinstance(worker, ScopedWorker):
        raise HTTPException(404, "Scoped personal memory unavailable")
    return PersonalMemory(worker, principal)


class Change(BaseModel):
    action: Literal["forget", "correct"]
    asset: str = Field(min_length=1, max_length=128)
    revision: str = Field(min_length=1, max_length=128)
    operation: str = Field(min_length=1, max_length=128)
    value: str | None = None


@router.get("")
async def preferences(service: PersonalMemory = Depends(personal_memory)):
    return await service.list()


@router.post("")
async def change_preference(body: Change, service: PersonalMemory = Depends(personal_memory)):
    if (body.action == "correct") != (body.value is not None):
        raise HTTPException(422, "Only corrections require a value")
    try:
        return await service.change(body.asset, body.revision, body.operation, body.value)
    except Conflict as exc:
        raise HTTPException(409, "Memory changed. Refresh and retry.") from exc
    except (PermissionError, ValueError) as exc:
        raise HTTPException(403, "Change unavailable for this preference") from exc


@router.post("/consume")
async def consume(service: PersonalMemory = Depends(personal_memory)):
    return await service.consume()


@router.get("/knowledge")
async def current_knowledge(purpose: str = "research", service: PersonalMemory = Depends(personal_memory)):
    try:
        return await service.knowledge(purpose)
    except PermissionError as exc:
        raise HTTPException(403, "Inspection not authorized") from exc
