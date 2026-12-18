from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from dojoagents.agent.models import ChatRequest
from dojoagents.config.models import MemoryConfig
from dojoagents.dashboard.routers.memory import router
from dojoagents.memory.interfaces.contracts import MemoryPolicySpec, Source
from dojoagents.memory.jobs import ScopedWorker
from dojoagents.memory.stores.local_store import LocalMemoryStore
from dojoagents.harnesses.built_in.financial.memory.providers import PreferencePolicy
from dojoagents.sessions.models import SessionPrincipal, TurnPage, TurnRecord


@pytest.mark.asyncio
async def test_dashboard_scoped_personal_writes(tmp_path):
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    service.get_checkpoint.return_value = None
    service.put_checkpoint.return_value = SimpleNamespace(version=1)
    principal = SessionPrincipal("local")
    policy = MemoryPolicySpec("financial", "1", PreferencePolicy())
    worker = ScopedWorker(service, LocalMemoryStore(tmp_path), policy, MemoryConfig(mode="scoped", extract=True))
    request = ChatRequest("偏好：简洁", principal=principal, session_id="s", memory_source=Source("local", "user"))
    service.turns.return_value = TurnPage((TurnRecord("uid", "s", "r", "t", 1, {"message": request.message}, "ok", memory_source=worker.describe(request)),))
    await worker.sync_pending(principal, "s")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
        assert (await client.get("/memory")).status_code == 404
        assert (await client.get("/memory", headers={"origin": "https://other.example"})).status_code == 403
        app.state.runtime = SimpleNamespace(agent=SimpleNamespace(memory_sync_worker=worker))
        (row,) = (await client.get("/memory")).json()
        body = dict(action="correct", value="详细", asset=row["asset"], revision=row["revision"], operation="a")
        receipt = await client.post("/memory", json=body)
        assert receipt.status_code == 200
        assert (await client.post("/memory", json=body)).json() == receipt.json()
        assert (await client.post("/memory", json=dict(body, operation="b"))).status_code == 409
        (row,) = (await client.get("/memory")).json()
        assert row["value"] == "详细"
        assert (await client.post("/memory", json=dict(action="forget", asset=row["asset"], revision=row["revision"], operation="c"))).status_code == 200
        assert not (await client.get("/memory")).json()
