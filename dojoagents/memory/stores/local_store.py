"""Single-machine, personal KS2 store. One atomic pointer per scope."""

from __future__ import annotations

import json
import os
import re
from time import time
from dataclasses import asdict, dataclass
from pathlib import Path

import portalocker

from dojoagents.sessions.atomic import _atomic_write_json
from dojoagents.utils.async_runtime import run_sync_bounded

from ..interfaces.contracts import Scope
from ..interfaces.store import ChangeSet, Conflict, Pending, Selection, Snapshot, digest


def _path(parent, name):
    path = parent / name
    if path.is_symlink():
        raise PermissionError("memory symlink")
    return path


def _write(path, data):
    _atomic_write_json(path, data)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _object(root, directory, key):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("invalid content id")
    path = _path(_path(root, directory), key)
    data = json.loads(path.read_bytes())
    if digest(data) != key:
        raise Conflict("corrupt memory object")
    return data


def _put(root, directory, data):
    key = digest(data)
    path = _path(_path(root, directory), key)
    if not path.exists():
        _write(path, data)
    else:
        _object(root, directory, key)
    return key


@dataclass(frozen=True)
class LocalSnapshot(Snapshot):
    data: dict


def _selection(row):
    return Selection(*(row.get(k) for k in ("harness", "version", "purpose", "layer", "branch")))


class LocalMemoryStore:
    def __init__(self, root="~/.dojo/memory/v1", *, indexed=True):
        self.indexed = indexed
        self.root = Path(root).expanduser().absolute()

    def _directory(self, scope):
        for parent in (*self.root.parents, self.root):
            if parent.is_symlink():
                raise PermissionError("unsafe memory root")
        root = _path(self.root, digest(asdict(scope)))
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        for name in ("heads", "manifests", "revisions"):
            _path(root, name).mkdir(exist_ok=True, mode=0o700)
        return root

    def _snapshot(self, scope):
        root = self._directory(scope)
        pointer = _path(_path(root, "heads"), "current")
        if not pointer.exists():
            return LocalSnapshot(scope, "", 0, dict(epoch=0, members={}, receipts={}, denied=[], jobs={}, history={}))
        head = json.loads(pointer.read_bytes())
        data = _object(root, "manifests", head)
        if data["scope"] != digest(asdict(scope)):
            raise Conflict("wrong scope")
        return LocalSnapshot(scope, head, data["epoch"], data)

    async def snapshot(self, scope: Scope):
        return await run_sync_bounded(self._snapshot, scope)

    async def current(self, snapshot, asset):
        return snapshot.data["members"].get(asset)

    async def suppressed(self, base, asset, known):
        return asset in base.data["denied"] or known <= base.data.get("forgotten", {}).get(asset, 0)

    async def operation(self, base, operation):
        return base.data["receipts"].get(operation)

    async def pending(self, base, namespace, session=None):
        return tuple(
            Pending(op, namespace, row["source"], row["session"], row["turn"], row.get("sequence", 1), row["action"])
            for op, row in base.data["jobs"].items()
            if row.get("namespace", namespace) == namespace and (session is None or row["session"] == session)
        )

    async def apply(self, base, operation, change: ChangeSet):
        payload = {}
        if change.enqueue:
            payload["enqueue"] = {job.operation: {k: v for k, v in asdict(job).items() if k != "operation"} for job in change.enqueue}
        if change.complete:
            payload["done"] = change.complete
        if change.revisions or change.complete:
            payload["put"] = list(change.revisions)
        if change.revoke:
            payload["revoke"] = change.revoke
        if change.request:
            payload["request"] = change.request
        return await self.commit(base, operation, payload)

    def _index(self, root, data):
        index = {}
        for ref in data["members"].values():
            meta = data["history"][ref]
            if "selection" not in meta:
                meta["selection"] = digest(asdict(_selection(_object(root, "revisions", ref))))
            index.setdefault(meta["selection"], []).append(ref)
        return index

    async def rebuild(self, scope):
        def build():
            root = self._directory(scope)
            with portalocker.Lock(str(_path(root, "write.lock")), timeout=10):
                snapshot = self._snapshot(scope)
                if not snapshot.head:
                    return 0
                data = snapshot.data
                data["index"] = self._index(root, data)
                if digest(data) != snapshot.head:
                    data["parent"] = snapshot.head
                    _write(_path(_path(root, "heads"), "current"), _put(root, "manifests", data))
                return len(data["members"])

        return await run_sync_bounded(build)

    async def search(self, snapshot, selection, *, indexed=True):
        def query():
            current = self._snapshot(snapshot.scope)
            if current.epoch != snapshot.epoch:
                raise PermissionError("stale snapshot")
            data = snapshot.data
            if self.indexed and indexed and "index" in data:
                return tuple(data["index"].get(digest(asdict(selection)), ()))
            root = self._directory(snapshot.scope)
            return tuple(ref for ref in data["members"].values() if _selection(_object(root, "revisions", ref)) == selection)

        return await run_sync_bounded(query)

    async def read(self, snapshot, revision):
        def resolve():
            current = self._snapshot(snapshot.scope)
            if current.epoch != snapshot.epoch or revision not in snapshot.data["history"] or revision not in current.data["history"]:
                raise PermissionError("unavailable revision")
            data = _object(self._directory(snapshot.scope), "revisions", revision)
            if set(current.data["denied"]).intersection([revision, *data["dependencies"]]):
                raise PermissionError("revoked")
            return data

        return await run_sync_bounded(resolve)

    async def receipt(self, scope, operation, request_hash):
        receipt = (await self.snapshot(scope)).data["receipts"].get(operation)
        if receipt and receipt["hash"] != request_hash:
            raise Conflict("operation reused")
        return receipt

    async def commit(self, base, operation, change):
        if not operation or not change or change.keys() - {"put", "enqueue", "done", "revoke", "request"}:
            raise ValueError("invalid memory operation")
        return await run_sync_bounded(self._commit, base, operation, change)

    async def revoke(self, base, target, operation):
        return await self.commit(base, operation, {"revoke": target})

    def _commit(self, base, operation, change):
        root = self._directory(base.scope)
        with portalocker.Lock(str(_path(root, "write.lock")), timeout=10):
            current = self._snapshot(base.scope)
            data = current.data
            request_hash = digest(change)
            receipt = data["receipts"].get(operation)
            if receipt:
                if receipt["hash"] != request_hash:
                    raise Conflict("operation reused")
                return receipt
            if (base.head, base.epoch) != (current.head, current.epoch):
                raise Conflict("stale head")
            old_members = set(data["members"].values())
            denied = set(data["denied"])
            if "revoke" in change:
                target = change["revoke"]
                if target in data["members"]:
                    data.setdefault("forgotten", {})[target] = time()
                else:
                    denied.add(target)
                # Forget the item's revisions and linked observations only. A single
                # source Turn can also support independent sibling preferences.
                observations = {meta["asset"] for meta in data["history"].values() if meta.get("layer") == "L1"}
                for ref, meta in data["history"].items():
                    if meta["asset"] == target:
                        denied.add(ref)
                        if meta.get("layer") == "L2":
                            denied.update(observations.intersection(meta["dependencies"]))
                for ref, meta in data["history"].items():
                    if meta["asset"] in denied:
                        denied.add(ref)
                while True:
                    affected = {ref for ref, meta in data["history"].items() if denied.intersection(meta["dependencies"])}
                    if affected <= denied:
                        break
                    denied.update(affected)
                data["members"] = {k: v for k, v in data["members"].items() if v not in denied}
                data["jobs"] = {k: v for k, v in data["jobs"].items() if v["source"] not in denied}
                data["denied"] = sorted(denied)
                data["epoch"] += 1
            for key, job in change.get("enqueue", {}).items():
                if job["source"] not in denied and key not in data["receipts"]:
                    data["jobs"].setdefault(key, job)
            if "done" in change:
                del data["jobs"][change["done"]]
            refs = []
            for item in change.get("put", ()):
                asset = item["asset"]
                if asset in data.get("forgotten", {}) and item.get("known", 0) <= data["forgotten"][asset]:
                    raise PermissionError("stale evidence")
                if denied.intersection([asset, *item["dependencies"]]):
                    raise PermissionError("suppressed evidence")
                revision = _put(root, "revisions", dict(item, previous=data["members"].get(asset), scope=digest(asdict(base.scope))))
                data["history"][revision] = {"asset": asset, "dependencies": item["dependencies"], "layer": item.get("layer")}
                data["members"][asset] = revision
                refs.append(revision)
            receipt = {"operation": operation, "hash": request_hash, "epoch": data["epoch"], "refs": refs}
            if "request" in change:
                receipt["request"] = change["request"]
            receipt["invalidations"] = sorted(old_members - set(data["members"].values()))
            data["receipts"][operation] = receipt
            if not self.indexed:
                data.pop("index", None)
            elif refs or "revoke" in change:
                data["index"] = self._index(root, data)
            data.update(parent=current.head, scope=digest(asdict(base.scope)))
            head = _put(root, "manifests", data)
            _write(_path(_path(root, "heads"), "current"), head)
            return receipt
