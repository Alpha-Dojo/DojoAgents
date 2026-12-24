from time import time

import pytest

from dojoagents.config.models import MemoryConfig
from dojoagents.memory.interfaces.contracts import MemoryPolicySpec, Scope
from dojoagents.memory.stores.local_store import LocalMemoryStore
from dojoagents.harnesses.built_in.financial.memory.providers import PreferencePolicy
from dojoagents.memory.reader import KnowledgeReader


@pytest.mark.asyncio
async def test_cutoff_budget_and_revocation_between_selection_and_send(tmp_path):
    scope = Scope("org", "alice")
    store = LocalMemoryStore(tmp_path)
    reader = KnowledgeReader(store, MemoryPolicySpec("a", "1", PreferencePolicy()), MemoryConfig(recall=True))

    def revision(value, known):
        return dict(
            asset="metric",
            key="metric",
            value=value,
            category="preference",
            dependencies=["s"],
            harness="a",
            version="1",
            purpose="presentation",
            layer="L2",
            branch="user",
            known=known,
        )

    for known, value in [(1, "25%"), (2, "15%")]:
        await store.commit(await store.snapshot(scope), str(known), {"put": [revision(value, known)]})
    with pytest.raises(ValueError):
        await reader.open_snapshot(scope, "presentation", cutoff=time() + 500)
    pin = await reader.open_snapshot(scope, "presentation", cutoff=1.99)
    assert not await reader.select(pin, budget=1)
    assert [r["value"] for r in await reader.select(pin)] == ["25%"]
    current = await reader.open_snapshot(scope, "presentation", cutoff=2)
    projection = await reader.select(current)
    assert [r["value"] for r in projection] == ["15%"]
    with pytest.raises(PermissionError):
        await reader.open_snapshot(scope, "other", original=pin)
    await store.revoke(current.snapshot, "s", "deny")
    with pytest.raises(PermissionError):
        await reader.validate(current, projection)
