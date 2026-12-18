from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dojoagents.agent.models import ChatRequest
from dojoagents.config.models import MemoryConfig
from dojoagents.memory.jobs import ScopedWorker, scope_for
from dojoagents.memory.interfaces.contracts import Source, MemoryPolicySpec
from dojoagents.memory.stores.local_store import LocalMemoryStore
from dojoagents.harnesses.built_in.financial.memory.providers import PreferencePolicy
from dojoagents.memory.admin import PersonalMemory
from dojoagents.sessions.models import TurnRecord, TurnPage, SessionPrincipal


@pytest.mark.asyncio
async def test_page_10001_checkpoint_loss_and_admin(tmp_path):
    service = AsyncMock()
    service.get_checkpoint.return_value = None
    store = LocalMemoryStore(tmp_path)
    worker = ScopedWorker(service, store, MemoryPolicySpec("a", "1", PreferencePolicy()), MemoryConfig(extract=True))
    principal = SessionPrincipal("u")
    req = ChatRequest("偏好：简洁", session_id="s", principal=principal, memory_source=Source("u", "user"))
    turn = TurnRecord("uid", "s", "r", "t", 10001, {"message": req.message}, "", memory_source=worker.describe(req))

    async def page(p, s, q):
        offset = int(q.cursor or 0)
        end = min(offset + q.limit, 10001)
        return TurnPage(
            tuple(SimpleNamespace(sequence=i, memory_source=None) if i < 10001 else turn for i in range(offset + 1, end + 1)),
            str(end) if end < 10001 else None,
        )

    service.turns.side_effect = page

    async def checkpoint(p, write, version):
        if write.payload["sequence"] == 10001:
            raise OSError("lost")
        return SimpleNamespace(version=1)

    service.put_checkpoint.side_effect = checkpoint
    with pytest.raises(OSError):
        await worker.sync_pending(principal, "s")
    assert len((await store.snapshot(scope_for(principal))).data["jobs"]) == 1
    service.put_checkpoint.side_effect = None
    service.put_checkpoint.return_value = SimpleNamespace(version=1)
    assert await worker.sync_pending(principal, "s") == 1
    assert await worker.sync_pending(principal, "s") == 0
    admin = PersonalMemory(worker, principal)
    (row,) = await admin.list()
    args = (row["asset"], row["revision"], "correction", "详细")
    receipt = await admin.change(*args)
    assert await admin.change(*args) == receipt
    (updated,) = await admin.list()
    assert updated["value"] == "详细"
    await admin.change(updated["asset"], updated["revision"], "forget")
    assert not await admin.list()
    assert not await worker.sync_pending(principal, "s")
