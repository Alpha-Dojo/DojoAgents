import anyio
import pytest

from dojoagents.memory.stores import local_store
from dojoagents.memory.stores.local_store import LocalMemoryStore
from dojoagents.memory.interfaces.contracts import Scope
from dojoagents.memory.interfaces.store import Conflict, digest

scope = Scope("tenant", "../alice")
change = {"put": [{"asset": "a", "dependencies": ["source"]}]}


@pytest.mark.asyncio
async def test_cas_recovery_and_revoke(tmp_path, monkeypatch):
    store = LocalMemoryStore(tmp_path)
    empty = await store.snapshot(scope)
    original = local_store._write

    def fail(path, data):
        if path.name == "current":
            raise OSError("crash before publish")
        original(path, data)

    monkeypatch.setattr(local_store, "_write", fail)
    with pytest.raises(OSError):
        await store.commit(empty, "op", change)
    assert not (await store.snapshot(scope)).head
    monkeypatch.setattr(local_store, "_write", original)
    receipt = await store.commit(empty, "op", change)
    store = LocalMemoryStore(tmp_path)
    assert await store.commit(empty, "op", change) == receipt
    assert await store.receipt(scope, "op", digest(change)) == receipt
    with pytest.raises(Conflict):
        await store.commit(empty, "op", {"revoke": "b"})
    before = await store.snapshot(scope)
    await store.revoke(before, "source", "revoke")
    with pytest.raises(Conflict):
        await store.commit(before, "late", change)
    with pytest.raises(PermissionError):
        await store.commit(await store.snapshot(scope), "late", change)
    with pytest.raises(PermissionError):
        await store.read(before, receipt["refs"][0])
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.asyncio
async def test_concurrent_commit_and_unsafe_path(tmp_path):
    store = LocalMemoryStore(tmp_path)
    snapshot = await store.snapshot(scope)
    outcomes = []

    async def attempt(op):
        try:
            await store.commit(snapshot, op, change)
            outcomes.append("ok")
        except Conflict:
            outcomes.append("stale")

    async with anyio.create_task_group() as tg:
        for op in ["a", "b"]:
            tg.start_soon(attempt, op)
    assert sorted(outcomes) == ["ok", "stale"]
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    with pytest.raises(PermissionError):
        await LocalMemoryStore(link).snapshot(scope)


@pytest.mark.asyncio
async def test_forgetting_one_preference_does_not_revoke_siblings_from_same_turn(tmp_path):
    store = LocalMemoryStore(tmp_path)
    base = await store.snapshot(scope)
    rows = []
    for key in ("language", "format"):
        rows.append({"asset": f"obs-{key}", "layer": "L1", "dependencies": ["turn"]})
        rows.append({"asset": key, "layer": "L2", "dependencies": ["turn", f"obs-{key}"]})
    receipt = await store.commit(base, "multi", {"put": rows})
    before = await store.snapshot(scope)
    await store.revoke(before, "language", "forget")
    after = await store.snapshot(scope)
    assert set(after.data["members"]) == {"format", "obs-format"}
    assert "turn" not in after.data["denied"]
    for ref in receipt["refs"][:2]:
        with pytest.raises(PermissionError):
            await store.read(after, ref)
    assert (await store.read(after, receipt["refs"][3]))["asset"] == "format"
    await store.revoke(after, "turn", "withdraw")
    assert not (await store.snapshot(scope)).data["members"]
