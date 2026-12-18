from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dojoagents.agent.models import ChatRequest
from dojoagents.config.models import MemoryConfig
from dojoagents.memory.interfaces.contracts import Candidate, MemoryPolicySpec, Source
from dojoagents.memory.jobs import ScopedWorker, scope_for
from dojoagents.memory.stores.local_store import LocalMemoryStore
from dojoagents.harnesses.built_in.financial.memory.providers import PreferencePolicy
from dojoagents.memory.reader import KnowledgeReader
from dojoagents.sessions.models import SessionPrincipal, TurnPage, TurnRecord


class LicensedPolicy:
    def extract(self, source, text):
        assert not source.author and not source.project
        assert text == "receipt-v1"
        return (Candidate("source", "observation"),)


@pytest.mark.asyncio
async def test_authority_and_reference_only_branches(tmp_path):
    service = AsyncMock()
    service.get_checkpoint.return_value = None
    service.put_checkpoint.return_value = SimpleNamespace(version=1)
    principal = SessionPrincipal("u")
    store = LocalMemoryStore(tmp_path)
    policy = MemoryPolicySpec("analyst", "1", PreferencePolicy(), LicensedPolicy())
    worker = ScopedWorker(service, store, policy, MemoryConfig(extract=True, recall=True))

    def request(source):
        return ChatRequest("private text", principal=principal, session_id="s", metadata={"author": "u"}, memory_source=source)

    for source in [
        None,
        Source("v", "user"),
        Source("u", "template"),
        Source("u", "tool", licensed=True, holdout=True, verified_ref="receipt-v1"),
    ]:
        assert not worker.describe(request(source))

    def turn(index, source):
        return TurnRecord("uid", "s", str(index), str(index), index, {"message": "private text"}, "", memory_source=worker.describe(request(source)))

    tool = turn(1, Source("u", "tool", licensed=True, verified_ref="receipt-v1"))
    service.turns.return_value = TurnPage((tool,))
    assert await worker.sync_pending(principal, "s") == 1
    worker = ScopedWorker(service, store, policy, MemoryConfig())
    assert not worker.describe(request(Source("u", "user")))
    assert not worker.describe(request(Source("u", "saved")))
    saved = turn(2, Source("u", "saved", verified_ref="saved-v1"))
    service.turns.return_value = TurnPage((tool, saved))
    assert await worker.sync_pending(principal, "s") == 1
    scope = scope_for(principal)
    snapshot = await store.snapshot(scope)
    rows = [await store.read(snapshot, r) for r in snapshot.data["members"].values()]
    assert {row["layer"] for row in rows} == {"reference", "L1"}
    assert "private text" not in str(rows)
    reader = KnowledgeReader(store, policy, MemoryConfig(recall=True))
    assert not await reader.select(await reader.open_snapshot(scope, "presentation"))
