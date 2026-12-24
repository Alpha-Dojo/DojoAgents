"""Run the same host contract without a local snapshot, session service or scheduler."""

from dataclasses import asdict, replace
from time import time

import pytest

from dojoagents.config.models import MemoryConfig
from dojoagents.memory import (
    Candidate,
    Conflict,
    DispatchStore,
    Evidence,
    MemoryIndex,
    MemoryPolicySpec,
    MemoryStore,
    PersonalLayers,
    Scope,
    Selection,
    Snapshot,
    Source,
)
from dojoagents.memory.admin import MemoryAdmin
from dojoagents.memory.stores.local_store import LocalMemoryStore
from dojoagents.harnesses.built_in.financial.memory.providers import PreferencePolicy
from dojoagents.memory.reader import KnowledgeReader


class Rows:
    """Independent test double with opaque integer-backed heads and no file manifest."""

    def __init__(self, scope):
        self.scope = scope
        self.epoch = 0
        self.receipts = {}
        self.rows = {}
        self.assets = {}

    async def snapshot(self, scope):
        if scope != self.scope:
            raise PermissionError
        return Snapshot(scope, str(len(self.receipts)), self.epoch)

    async def read(self, base, revision):
        if base.epoch != self.epoch:
            raise PermissionError
        return self.rows[revision]

    async def current(self, base, asset):
        return self.assets.get(asset)

    async def suppressed(self, base, asset, known):
        return False

    async def operation(self, base, operation):
        return self.receipts.get(operation)

    async def search(self, base, selection, *, indexed=True):
        return tuple(r for r in self.assets.values() if all(self.rows[r][k] == v for k, v in asdict(selection).items()))

    async def apply(self, base, operation, change):
        if base != await self.snapshot(base.scope):
            raise Conflict
        refs = []
        for row in change.revisions:
            ref = str(len(self.rows))
            self.rows[ref] = dict(row, previous=self.assets.get(row["asset"]))
            self.assets[row["asset"]] = ref
            refs.append(ref)
        if change.revoke:
            self.assets.pop(change.revoke)
            self.epoch += 1
        receipt = dict(operation=operation, hash=change.request, request=change.request, epoch=self.epoch, refs=refs)
        self.receipts[operation] = receipt
        return receipt

    async def revoke(self, base, target, operation):
        from dojoagents.memory import ChangeSet

        return await self.apply(base, operation, ChangeSet(revoke=target))


class SourceDB:
    async def load(self, scope, source_id):
        return Evidence(scope, Source(scope.owner, "user"), source_id, "session", "turn", "run", time(), "偏好：简洁")


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
async def test_portable_layer_contract(local, tmp_path):
    scope = Scope("org", "alice")
    store = LocalMemoryStore(tmp_path) if local else Rows(scope)
    assert isinstance(store, MemoryStore)
    assert isinstance(store, DispatchStore) == local
    spec = MemoryPolicySpec("example", "1", PreferencePolicy())
    config = MemoryConfig(recall=True)
    process = PersonalLayers().process
    args = (store, SourceDB(), scope, "origin", spec, "op")
    receipt = await process(*args)
    assert await process(*args) == receipt
    with pytest.raises(Conflict):
        await process(store, SourceDB(), scope, "another", spec, "op")
    base = await store.snapshot(scope)
    assert len(await store.search(base, Selection("example", "1", "presentation", "L1"))) == 1
    if local:
        assert isinstance(store, MemoryIndex)
        assert await store.rebuild(scope) == 2
    admin = MemoryAdmin(store, scope, spec, config)
    (row,) = await admin.list()
    assert row["value"] == "简洁"
    assert await MemoryAdmin(store, scope, spec, replace(config, indexed=False)).list() == (row,)
    await admin.change(row["asset"], row["revision"], "edit", "详细")
    (updated,) = await admin.list()
    assert updated["value"] == "详细"
    reader = KnowledgeReader(store, spec, config)
    pin = await reader.open_snapshot(scope, "presentation")
    await admin.change(row["asset"], updated["revision"], "forget")
    assert not await admin.list()
    with pytest.raises(PermissionError):
        await reader.select(pin)


@pytest.mark.asyncio
async def test_custom_layers_can_defer_l2(tmp_path):
    class Extractor:
        async def observe(self, evidence, policy):
            return (Candidate("topic", "pending"),)

    class Defer:
        async def consolidate(self, observation, previous):
            return None

    scope = Scope("tenant", "actor")
    store = LocalMemoryStore(tmp_path, indexed=False)
    spec = MemoryPolicySpec("example", "1", PreferencePolicy())
    await PersonalLayers(Extractor(), Defer()).process(store, SourceDB(), scope, "e", spec, "o")
    base = await store.snapshot(scope)
    assert "index" not in base.data
    assert len(await store.search(base, Selection("example", "1", "presentation", "L1"))) == 1
    assert not await MemoryAdmin(store, scope, spec, MemoryConfig()).list()


@pytest.mark.asyncio
async def test_managed_runtime_reads_injected_store_without_local_queue(tmp_path):
    from dojoagents.agent.models import ChatRequest, LLMResult
    from dojoagents.agent.runtime import Runtime
    from dojoagents.agent.providers import StaticLLMProvider
    from dojoagents.config.models import AgentsConfig, SessionsConfig, StoreProviderConfig
    from dojoagents.harnesses.capabilities import MemoryProviderSpec
    from dojoagents.memory import MemoryDispatch
    from tests.test_runtime_multi_agent_plan import _make_store

    cfg = AgentsConfig(
        memory=MemoryConfig(mode="scoped", dispatch="managed", recall=True, root=str(tmp_path / "unused")),
        sessions=SessionsConfig(
            store=StoreProviderConfig(options={"root": str(tmp_path / "sessions")}),
            blob_store=StoreProviderConfig(options={"root": str(tmp_path / "blobs")}),
        ),
    )
    runtime = Runtime.compose(_make_store(cfg))
    scope = Scope("default", "alice")
    store = Rows(scope)
    await PersonalLayers().process(store, SourceDB(), scope, "e", runtime.capabilities.memory_policy, "job")
    runtime.capabilities = replace(runtime.capabilities, memories=(MemoryProviderSpec("host", "test", provider=store),))
    await runtime.startup()
    try:
        assert isinstance(runtime.agent.memory_sync_worker, MemoryDispatch)
        runtime.agent.llm_provider = StaticLLMProvider([LLMResult("ok")])
        await runtime.agent.run(ChatRequest("hello", user_id="alice", session_id="s", memory_source=Source("alice", "user")))
        assert "简洁" in str(runtime.agent.llm_provider.calls[0]["messages"])
        assert len(store.receipts) == 1 and not (tmp_path / "unused").exists()
    finally:
        await runtime.shutdown()


def test_local_bundle_implements_public_ports(tmp_path):
    from dojoagents.memory import CurrentItems, KnowledgeReview
    from dojoagents.memory.stores.local import LocalBackend

    local = LocalBackend(tmp_path, authorize=lambda context, operation: False)
    assert isinstance(local, DispatchStore)
    assert isinstance(local, MemoryIndex)
    knowledge = local.current_items(Scope("t", "alice"))
    assert isinstance(knowledge, CurrentItems) and isinstance(knowledge, KnowledgeReview)
