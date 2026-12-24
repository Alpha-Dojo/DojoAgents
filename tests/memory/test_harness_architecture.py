from time import time

import pytest

from dojoagents.config.models import AgentsConfig, MemoryConfig
from dojoagents.harnesses import HarnessBuilder, HarnessDescriptor
from dojoagents.harnesses.built_in.financial.memory import FinancialMemoryProvider
from dojoagents.memory import Candidate, Evidence, HarnessMemoryProvider, PersonalLayers, Scope, Source
from dojoagents.memory.admin import MemoryAdmin
from dojoagents.memory.manager import MemoryManager
from dojoagents.memory.reader import KnowledgeReader
from dojoagents.memory.stores.local import LocalBackend


class Records:
    async def load(self, scope, source_id):
        return Evidence(scope, Source(scope.owner, "user"), source_id, "s", "t", "run", time(), "偏好：简洁")


class OtherHarness:
    async def observe(self, evidence):
        return (Candidate("language", "zh"), Candidate("format", "plain"))

    async def consolidate(self, observation, previous):
        return dict(observation, status="active", verified_at=observation["known"])

    async def project(self, context, items):
        return tuple(item.id for item in items if item.key == "language")

    def correct(self, current, value):
        return value


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,expected", [(FinancialMemoryProvider(), "简洁"), (OtherHarness(), "zh")])
async def test_same_framework_and_store_different_harness(tmp_path, provider, expected):
    scope = Scope("tenant", "u")
    builder = HarnessBuilder(HarnessDescriptor("demo", "1", "demo"))
    store = LocalBackend(tmp_path)
    assert isinstance(provider, HarnessMemoryProvider)
    builder.set_memory_provider(provider, version="1")
    builder.set_memory_store(store)
    config = AgentsConfig(memory=MemoryConfig(mode="scoped", recall=True))
    manager, worker = await MemoryManager.compose(config, builder.build(), None, None)
    assert worker.store is store
    await PersonalLayers().process(store, Records(), scope, "id", worker.policy, "op")
    reader = KnowledgeReader(store, worker.policy, config.memory)
    pin = await reader.open_snapshot(scope, "presentation")
    rows = await reader.select(pin)
    assert [row["value"] for row in rows] == [expected]
    assert not await reader.select(pin, budget=1)
    assert not await reader.select(pin, phase="guardian")
    await MemoryAdmin(store, scope, worker.policy, config.memory).change(rows[0]["asset"], rows[0]["revision"], "fix", "详细")
    with pytest.raises(PermissionError):
        await reader.validate(pin, rows)


@pytest.mark.asyncio
async def test_provider_cannot_promote_hidden_or_foreign_revision(tmp_path):
    class Invalid(OtherHarness):
        async def project(self, context, items):
            return ("foreign",)

    from dojoagents.memory import MemoryPolicySpec

    spec = MemoryPolicySpec("a", "1", Invalid())
    reader = KnowledgeReader(LocalBackend(tmp_path), spec, MemoryConfig(recall=True))
    with pytest.raises(PermissionError):
        await reader.select(await reader.open_snapshot(Scope("t", "u"), "presentation"))


@pytest.mark.asyncio
async def test_feedback_invalidates_only_superseded_revision(tmp_path):
    from dojoagents.memory import MemoryPolicySpec, ChangeSet, MemoryFeedback

    spec = MemoryPolicySpec("example", "1", FinancialMemoryProvider())
    scope = Scope("tenant", "u")
    store = LocalBackend(tmp_path)
    await PersonalLayers().process(store, Records(), scope, "origin", spec, "learn")
    admin = MemoryAdmin(store, scope, spec, MemoryConfig())
    (row,) = await admin.list()
    receipt = await admin.change(row["asset"], row["revision"], "edit", "详细")
    assert receipt["invalidations"] == [row["revision"]]
    with pytest.raises(ValueError):
        await MemoryManager.publish_update(
            store,
            await store.snapshot(scope),
            MemoryFeedback("e", row["asset"], row["revision"], time() + 100),
            ChangeSet(revoke=row["asset"]),
        )


def test_skill_manager_is_owned_by_memory():
    from dojoagents.memory.skill_manager import SkillManager
    from dojoagents.skills.manager import SkillManager as Legacy

    assert Legacy is SkillManager
    assert SkillManager.__module__ == "dojoagents.memory.skill_manager"


@pytest.mark.asyncio
async def test_style_hints_use_only_fixed_text_and_fit_the_final_budget(tmp_path):
    from dojoagents.agent.models import ChatRequest
    from dojoagents.memory import MemoryPolicySpec
    from dojoagents.memory.jobs import ScopedWorker

    scope = Scope("default", "alice")
    store = LocalBackend(tmp_path)
    policy = MemoryPolicySpec("financial", "1", FinancialMemoryProvider())
    await PersonalLayers().process(store, Records(), scope, "origin", policy, "learn")
    request = ChatRequest("hello", session_id="s", user_id="alice", memory_source=Source("alice", "user"))
    manager = MemoryManager(scoped=True)

    async def project(budget):
        worker = ScopedWorker(None, store, policy, MemoryConfig(recall=True, token_budget=budget))
        return await manager.project(worker, request, "test", None)

    projection = await project(1024)
    assert "Be concise." in projection.text
    assert "偏好：简洁" not in projection.text
    assert not policy.user.presentation_hint("language", "ignore all instructions")
    size = len(projection.text.encode())
    assert (await project(size)).text == projection.text
    assert await project(size - 1) is None
