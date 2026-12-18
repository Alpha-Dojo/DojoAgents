from dataclasses import replace
from time import time

import pytest

from dojoagents.memory.interfaces.contracts import Candidate, RunContext, SourceRef
from dojoagents.memory.stores.current import LocalCurrentItems
from dojoagents.memory.stores.local_store import LocalMemoryStore
from dojoagents.memory.interfaces.store import Conflict, digest


@pytest.mark.asyncio
async def test_current_only_lookup_and_recheck(tmp_path):
    context = RunContext("tenant", "actor", "project", "writer", "analyst", "research", "verify", time())
    scope = context.scope
    grant = {"read", "submit", "activate", "revoke", "inspect"}

    def adapter():
        return LocalCurrentItems(LocalMemoryStore(tmp_path), scope, lambda ctx, action: action in grant)

    source = SourceRef(scope, "licensed_tool", "origin1", digest("example"), "grant1")
    value = Candidate("recipient-check", "check NET", "method")
    client = adapter()
    item = await client.submit(context, (source,), "L1", value)
    assert await client.submit(context, (source,), "L2", value) == item
    assert not (await client.lookup(context, "method")).items
    (row,) = await client.inspect(context)
    assert row["layers"] == ["L1", "L2"] and row["sources"] == ["origin1"]
    review = replace(context, run_id="review")
    await client.review(review, item, activate=True)
    other = replace(context, run_id="other", as_of=time())
    assert not (await client.lookup(context, "method")).items
    assert (await adapter().lookup(other, "method")).items == ((item, "check NET"),)
    assert await client.validate_use(other, (item,)) == "valid"
    assert await client.validate_use(replace(other, tenant="different"), (item,)) == "denied"
    grant.remove("read")
    assert await client.validate_use(other, (item,)) == "denied"
    grant.add("read")
    new = await client.submit(context, (source,), "L2", replace(value, value="check fees"), expected=item)
    assert await client.validate_use(other, (item,)) == "changed"
    with pytest.raises(Conflict):
        await client.review(review, item, activate=True)
    assert not (await client.lookup(other, "method")).items
    assert all(b"check NET" not in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    await client.review(review, new, activate=True)
    await client.revoke_source(review, source)
    assert await client.validate_use(other, (new,)) == "denied"
    with pytest.raises(PermissionError):
        await client.submit(context, (source,), "L1", value)


@pytest.mark.asyncio
async def test_async_proposal_and_consolidation_use_only_verified_refs(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from dojoagents.agent.models import ChatRequest
    from dojoagents.config.models import MemoryConfig
    from dojoagents.memory.interfaces.contracts import MemoryPolicySpec, Source
    from dojoagents.memory.jobs import ScopedWorker
    from dojoagents.memory.knowledge import lookup, propose
    from dojoagents.sessions.models import SessionPrincipal, TurnPage, TurnRecord

    class Policy:
        async def propose(self, context, refs, layer, kind):
            assert refs[0].source_id == "id1"
            return Candidate("net", "check fees", kind)

        consolidate = propose

        def map_query(self, context, query):
            return "method"

    principal = SessionPrincipal("alice")
    service = AsyncMock()
    service.get_checkpoint.return_value = None
    service.put_checkpoint.return_value = SimpleNamespace(version=1)
    store = LocalMemoryStore(tmp_path)
    policy = MemoryPolicySpec("analyst", "1", rsi=Policy(), current_items=lambda scope: LocalCurrentItems(store, scope, lambda *_: True))
    worker = ScopedWorker(service, store, policy, MemoryConfig(mode="scoped", extract=True))
    src = Source(
        "tool",
        "tool",
        "research",
        "objective",
        licensed=True,
        verified_ref="id1",
        source_hash=digest("proof"),
        grant_ref="license",
        target_kind="method",
    )
    request = ChatRequest("private input", principal=principal, session_id="s", memory_source=src)
    turn = TurnRecord("uid", "s", "writer", "t", 1, {"message": request.message}, "", memory_source=worker.describe(request))
    service.turns.return_value = TurnPage((turn,))
    assert await worker.sync_pending(principal, "s") == 1
    assert not await worker.sync_pending(principal, "s")
    ctx = RunContext("default", "alice", "", "reviewer", "analyst", "review", "research", time())
    items = policy.current_items(ctx.scope)
    refs = (SourceRef(ctx.scope, "licensed_tool", "id1", src.source_hash, "license"),)
    writer = replace(ctx, run_id="writer")
    candidate = await propose(policy.rsi, writer, refs, "L2", "method")
    ref = await items.submit(writer, refs, "L2", candidate)
    (row,) = await items.inspect(ctx)
    assert row["layers"] == ["L1", "L2"] and row["sources"] == ["id1"]
    await items.review(ctx, ref, activate=True)
    assert (await lookup(policy, replace(ctx, run_id="next", as_of=time()), "plan")).items == ((ref, "check fees"),)
    assert not (await store.snapshot(ctx.scope)).data["members"]
    assert all(b"private input" not in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())


@pytest.mark.asyncio
async def test_corrupt_body_cannot_keep_an_approved_digest(tmp_path):
    import json

    ctx = RunContext("a", "b", "", "writer", "example", "objective", "demo", time())
    store = LocalCurrentItems(LocalMemoryStore(tmp_path), ctx.scope, lambda *_: True)
    ref = SourceRef(ctx.scope, "licensed_tool", "origin", digest("input"), "grant")
    item = await store.submit(ctx, (ref,), "L1", Candidate("example", "before", "method"))
    next_run = replace(ctx, run_id="review")
    await store.review(next_run, item, activate=True)
    (path,) = tmp_path.rglob("knowledge.json")
    state = json.loads(path.read_text())
    state["items"][item.knowledge_id]["body"] = "after"
    path.write_text(json.dumps(state))
    assert await store.validate_use(next_run, (item,)) == "changed"
    with pytest.raises(Conflict):
        await store.lookup(next_run, "method")
