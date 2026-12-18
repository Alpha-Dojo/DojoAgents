"""Local single-machine SkillStore. Tenant lock + immutable resources + atomic catalog."""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import uuid4

import portalocker

from dojoagents.sessions.atomic import _atomic_write_text
from dojoagents.utils.async_runtime import run_sync_bounded
from ..interfaces.skill import (
    SkillAsset,
    SkillBinding,
    SkillGrant,
    SkillJob,
    SkillOrigin,
    SkillOwner,
    SkillPackage,
    SkillResource,
    SkillSelection,
    SkillVersion,
    validate_package,
)
from ..interfaces.store import Conflict, digest
from .local_store import _path, _write
from ..telemetry import skill_call, context_fields, SkillRef


def _asset(row):
    return SkillAsset(**{**row, "owner": SkillOwner(**row["owner"])})


def _job(row):
    return SkillJob(**{**row, "owner": SkillOwner(**row["owner"]), "origins": tuple(SkillOrigin(**r) for r in row["origins"])})


def _version(row):
    return SkillVersion(**{**row, "origins": tuple(SkillOrigin(**r) for r in row["origins"])})


def _grant(row):
    b = row["binding"]
    return SkillGrant(**{**row, "binding": SkillBinding(**{**b, "phases": tuple(b["phases"])})})


def _token(ctx, operation):
    return digest([ctx.tenant, ctx.actor, ctx.harness, ctx.project, operation])


def _directory(parent, name):
    path = _path(parent, name)
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def _file(root, version_id, resource_id):
    if not re.fullmatch("[0-9a-f]{32}", version_id):
        raise ValueError("invalid version")
    folder = _path(_path(root, "versions"), version_id)
    return _path(folder, "SKILL.md" if resource_id == "main" else digest(resource_id) + ".txt")


def _read(root, version_id, resource_id, entry):
    path = _file(root, version_id, resource_id)
    if not path.is_file() or path.stat().st_size > 65536:
        raise Conflict("missing or oversized resource")
    content = path.read_bytes()
    if sha256(content).hexdigest() != entry["hash"]:
        raise Conflict("skill resource changed")
    return content.decode()


def _manifest(state, version):
    manifest = state["manifests"][version.version_id]
    if digest([version.skill_id, version.parent, [asdict(r) for r in version.origins], manifest]) != version.content_hash:
        raise Conflict("skill manifest changed")
    return manifest


def _package(root, state, version):
    m = _manifest(state, version)
    resources = m["resources"]
    return SkillPackage(
        m["description"],
        _read(root, version.version_id, "main", resources["main"]),
        tuple(SkillResource(k, _read(root, version.version_id, k, v), tuple(v["phases"])) for k, v in resources.items() if k != "main"),
        tuple(m["tools"]),
        tuple(m["roles"]),
    )


class LocalSkillStore:
    """Shared administration needs a trusted authorization policy and verification of evaluation receipts."""

    def __init__(self, root, *, authorize=None, verify_review=None):
        self.root = Path(root).expanduser().absolute()
        self.authorize = authorize
        self.verify_review = verify_review

    def _allowed(self, ctx, action, owner):
        if owner.kind == "user":
            return owner.id == ctx.actor and ctx.phase == "private" and (self.authorize is None or self.authorize(ctx, action, owner) is True)
        return self.authorize is not None and self.authorize(ctx, action, owner) is True

    def _get(self, state, ctx, skill_id, action="manage"):
        row = state["assets"].get(skill_id)
        if row:
            asset = _asset(row)
            if asset.tenant == ctx.tenant and asset.producer_harness == ctx.harness and asset.project == ctx.project and self._allowed(ctx, action, asset.owner):
                return asset
        raise PermissionError("skill unavailable")

    def _run(self, ctx, change, fn):
        if any(p.is_symlink() for p in (self.root, *self.root.parents)):
            raise PermissionError("unsafe skill directory")
        root = _path(self.root, digest(ctx.tenant))
        if not change and not root.exists():
            return fn(root, self._empty())
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with portalocker.Lock(str(_path(root, "catalog.lock")), timeout=10):
            path = _path(root, "catalog.json")
            state = json.loads(path.read_bytes()) if path.exists() else self._empty()
            result = fn(root, state)
            if change:
                _write(path, state)
            return result

    @staticmethod
    def _empty():
        return dict(assets={}, versions={}, manifests={}, grants={}, jobs={}, results={}, reviews=[])

    async def _tx(self, ctx, fn, *, write=False):
        return await run_sync_bounded(self._run, ctx, write, fn)

    def _request(self, state, ctx, job):
        owner = job.owner
        if (
            not job.operation.strip()
            or not re.fullmatch("[a-z0-9][a-z0-9-]{0,63}", job.name)
            or not owner.id
            or owner.kind not in ("user", "harness", "organization", "system")
            or not 1 <= len(job.origins) <= 32
            or len(set(job.origins)) != len(job.origins)
        ):
            raise ValueError("invalid skill job")
        if owner.kind == "harness" and owner.id != ctx.harness:
            raise PermissionError("producer mismatch")
        if not self._allowed(ctx, "create", owner):
            raise PermissionError("skill creation denied")
        permitted = ("memory", "turn") if owner.kind == "user" else ("licensed", "knowledge")
        if any(r.kind not in permitted or not r.id or not re.fullmatch("[a-f0-9]{64}", r.sha256) for r in job.origins):
            raise PermissionError("ineligible skill origin")
        token = _token(ctx, job.operation)
        for table in ("jobs", "results"):
            prior = state[table].get(token)
            if prior and prior["hash"] != digest(asdict(job)):
                raise Conflict("skill operation reused")
        if token in state["results"]:
            return token
        if job.skill_id:
            asset = self._get(state, ctx, job.skill_id)
            if asset.status != "active" or asset.name != job.name or asset.owner != owner or (asset.current_version, asset.generation) != (job.parent, job.generation):
                raise Conflict("skill changed")
        elif job.parent or job.generation:
            raise Conflict("unexpected parent")
        elif any(
            row["owner"] == asdict(owner) and row["name"] == job.name and row["project"] == ctx.project and row["producer_harness"] == ctx.harness
            for row in state["assets"].values()
        ):
            raise Conflict("skill already exists")
        return token

    async def enqueue(self, context, job):
        def add(root, state):
            key = self._request(state, context, job)
            if key not in state["results"]:
                state["jobs"][key] = dict(hash=digest(asdict(job)), request=asdict(job))

        await self._tx(context, add, write=True)

    async def pending_jobs(self, context):
        def pending(root, state):
            return tuple(
                job for key, row in state["jobs"].items() if (job := _job(row["request"])) and _token(context, job.operation) == key and self._allowed(context, "create", job.owner)
            )

        return await self._tx(context, pending)

    async def cancel_job(self, context, operation):
        def cancel(root, state):
            key = _token(context, operation)
            if key in state["jobs"]:
                row = state["jobs"].pop(key)
                state["results"][key] = dict(hash=row["hash"], version=None)

        await self._tx(context, cancel, write=True)

    async def result(self, context, job):
        def result(root, state):
            key = self._request(state, context, job)
            prior = state["results"].get(key)
            if prior:
                if not prior["version"]:
                    raise Conflict("job cancelled")
                return _version(state["versions"][prior["version"]])

        return await self._tx(context, result)

    async def create_version(self, context, job, package, evaluation):
        validate_package(package)

        def create(root, state):
            key = self._request(state, context, job)
            if key in state["results"]:
                prior = state["results"][key]["version"]
                if not prior:
                    raise Conflict("job cancelled")
                return _version(state["versions"][prior])
            skill_id = job.skill_id or uuid4().hex
            if not job.skill_id:
                state["assets"][skill_id] = asdict(SkillAsset(skill_id, context.tenant, job.name, job.owner, context.harness, context.project))
            version_id = uuid4().hex
            _directory(_directory(root, "versions"), version_id)
            manifest = dict(description=package.description, roles=package.roles, tools=package.required_tools, resources={})
            for resource in (SkillResource("main", package.instructions, ()), *package.resources):
                _atomic_write_text(_file(root, version_id, resource.id), resource.text)
                manifest["resources"][resource.id] = dict(hash=sha256(resource.text.encode()).hexdigest(), phases=resource.phases)
            checksum = digest([skill_id, job.parent, [asdict(r) for r in job.origins], manifest])
            number = 1 + sum(v["skill_id"] == skill_id for v in state["versions"].values())
            version = SkillVersion(skill_id, version_id, number, job.parent, checksum, context.actor, job.origins, job.operation, "pending", time(), evaluation)
            state["versions"][version_id] = asdict(version)
            state["manifests"][version_id] = manifest
            state["results"][key] = dict(hash=digest(asdict(job)), version=version_id)
            state["jobs"].pop(key, None)
            return version

        return await self._tx(context, create, write=True)

    async def list_assets(self, context):
        def assets(root, state):
            return tuple(
                a
                for a in map(_asset, state["assets"].values())
                if a.tenant == context.tenant and a.producer_harness == context.harness and a.project == context.project and self._allowed(context, "manage", a.owner)
            )

        return await self._tx(context, assets)

    async def versions(self, context, skill_id):
        def versions(root, state):
            self._get(state, context, skill_id, "inspect")
            return tuple(_version(v) for v in state["versions"].values() if v["skill_id"] == skill_id)

        return await self._tx(context, versions)

    async def get_version(self, context, version_id):
        def read(root, state):
            if version_id not in state["versions"]:
                raise PermissionError("version unavailable")
            version = _version(state["versions"][version_id])
            asset = self._get(state, context, version.skill_id, "inspect")
            if asset.status != "active" or version.status == "revoked":
                raise PermissionError("skill revoked")
            return version, _package(root, state, version)

        return await self._tx(context, read)

    async def _activate(self, context, version_id, review, expected_generation):
        def activate(root, state):
            row = state["versions"].get(version_id)
            if not row:
                raise PermissionError("version unavailable")
            v = _version(row)
            asset = self._get(state, context, v.skill_id, "review")
            if asset.status != "active" or asset.generation != expected_generation:
                raise Conflict("stale skill generation")
            _package(root, state, v)
            if review is not None:
                if v.status != "pending" or review.content_hash != v.content_hash or type(review.approved) is not bool or not review.reason.strip():
                    raise Conflict("invalid review")
                if asset.owner.kind != "user":
                    if v.author == context.actor:
                        raise PermissionError("independent reviewer required")
                    if review.approved and (
                        not all((review.replay_ref, review.benchmark_ref, review.guardian_ref)) or not self.verify_review or self.verify_review(context, v, review) is not True
                    ):
                        raise PermissionError("missing verified evaluation")
                if review.approved and v.parent != asset.current_version:
                    raise Conflict("parent changed")
                row.update(status="published" if review.approved else "rejected", reviewer=context.actor, reviewed_at=time())
            elif v.status != "published":
                raise Conflict("only approved versions can be restored")
            state["reviews"].append(dict(version=version_id, actor=context.actor, time=time(), decision=asdict(review) if review else "rollback"))
            current = state["assets"][asset.skill_id]
            if review is None or review.approved:
                current.update(current_version=version_id, generation=asset.generation + 1)
            return _asset(current)

        return await self._tx(context, activate, write=True)

    async def publish(self, context, version_id, review, expected_generation):
        return await self._activate(context, version_id, review, expected_generation)

    async def rollback(self, context, version_id, expected_generation):
        return await self._activate(context, version_id, None, expected_generation)

    async def bind(self, context, skill_id, binding):
        def bind(root, state):
            asset = self._get(state, context, skill_id, "bind")
            if (
                asset.status != "active"
                or not binding.target_id
                or not binding.harness
                or not binding.phases
                or binding.target_type not in ("user", "project", "organization", "harness", "system")
                or (binding.expires_at is not None and (not math.isfinite(binding.expires_at) or binding.expires_at <= time()))
            ):
                raise ValueError("invalid binding")
            if asset.owner.kind == "user" and (binding.target_type != "user" or binding.target_id != context.actor or set(binding.phases) != {"private"}):
                raise PermissionError("private asset cannot be shared")
            if binding.target_type == "project" and asset.project and binding.target_id != asset.project:
                raise PermissionError("project boundary")
            if binding.target_type == "harness" and binding.harness != binding.target_id:
                raise ValueError("conflicting harness")
            if asset.owner.kind == "organization" and (binding.target_type != "organization" or binding.target_id != asset.owner.id):
                raise PermissionError("organization boundary")
            if binding.target_type == "system" and (asset.owner.kind != "system" or binding.target_id != context.tenant):
                raise PermissionError("invalid platform binding")
            v = state["versions"].get(binding.version_id or asset.current_version)
            if not v or v["skill_id"] != skill_id or v["status"] != "published":
                raise Conflict("unpublished binding target")
            for row in state["grants"].values():
                g = _grant(row)
                if g.skill_id == skill_id and g.binding == binding and g.enabled:
                    return g
            grant = SkillGrant(uuid4().hex, skill_id, binding, True)
            state["grants"][grant.binding_id] = asdict(grant)
            return grant

        with skill_call("bind", **context_fields(context)) as metric:
            grant = await self._tx(context, bind, write=True)
            metric["skills"] = (SkillRef(skill_id, binding.version_id or "", grant.binding_id),)
            return grant

    async def bindings(self, context, skill_id):
        def bindings(root, state):
            self._get(state, context, skill_id, "bind")
            return tuple(_grant(row) for row in state["grants"].values() if row["skill_id"] == skill_id)

        return await self._tx(context, bindings)

    async def unbind(self, context, binding_id):
        def disable(root, state):
            row = state["grants"].get(binding_id)
            if not row:
                raise PermissionError("unknown binding")
            self._get(state, context, row["skill_id"], "bind")
            row["enabled"] = False
            return row["skill_id"]

        with skill_call("unbind", **context_fields(context)) as metric:
            target = await self._tx(context, disable, write=True)
            metric["skills"] = (SkillRef(target, binding_id=binding_id),)

    async def revoke(self, context, skill_id, version_id=None):
        def revoke(root, state):
            asset = self._get(state, context, skill_id, "revoke")
            row = state["assets"][skill_id]
            if version_id is None:
                if row["status"] == "revoked":
                    return
                row["status"] = "revoked"
            else:
                version = state["versions"].get(version_id)
                if not version or version["skill_id"] != skill_id:
                    raise PermissionError("version unavailable")
                if version["status"] == "revoked":
                    return
                version["status"] = "revoked"
                if asset.current_version == version_id:
                    row["current_version"] = None
            row["generation"] += 1

        with skill_call("revoke", **context_fields(context)) as metric:
            await self._tx(context, revoke, write=True)
            metric["skills"] = (SkillRef(skill_id, version_id or ""),)

    def _resolve(self, state, ctx):
        results = {}
        for raw in state["grants"].values():
            g = _grant(raw)
            b = g.binding
            if not g.enabled or ctx.harness != b.harness or ctx.phase not in b.phases or (b.expires_at is not None and time() >= b.expires_at):
                continue
            if not {
                "user": ctx.actor == b.target_id,
                "project": ctx.project == b.target_id,
                "organization": b.target_id in ctx.organizations,
                "harness": ctx.harness == b.target_id,
                "system": ctx.tenant == b.target_id,
            }.get(b.target_type, False):
                continue
            asset = _asset(state["assets"][g.skill_id])
            if (
                asset.tenant != ctx.tenant
                or ((asset.project or asset.owner.kind == "user") and asset.project != ctx.project)
                or asset.status != "active"
                or not self._allowed(ctx, "read", asset.owner)
            ):
                continue
            row = state["versions"].get(b.version_id or asset.current_version)
            if not row or row["status"] != "published" or row["skill_id"] != asset.skill_id:
                continue
            v = _version(row)
            m = _manifest(state, v)
            if m["roles"] and not set(ctx.roles).intersection(m["roles"]):
                continue
            ids = tuple(k for k, r in m["resources"].items() if k == "main" or ctx.phase in r["phases"])
            selection = SkillSelection(
                asset.skill_id,
                v.version_id,
                v.content_hash,
                g.binding_id,
                asset.name,
                m["description"],
                v.origins,
                ids,
                tuple(m["tools"]),
                asset.producer_harness,
            )
            # Conflicting versions or same-name assets fail closed.
            old = results.setdefault(asset.name, selection)
            if old and old.version_id != v.version_id:
                results[asset.name] = None
        return tuple(item for item in results.values() if item)

    async def resolve(self, context):
        return await self._tx(context, lambda root, state: self._resolve(state, context))

    async def validate(self, context, selection):
        await self.read_resource(context, selection, None)

    async def read_resource(self, context, selection, resource_id):
        def read(root, state):
            if selection not in self._resolve(state, context):
                raise PermissionError("skill binding changed")
            if resource_id is None:
                return
            if resource_id not in selection.resource_ids:
                raise PermissionError("resource unavailable")
            m = state["manifests"][selection.version_id]
            return _read(root, selection.version_id, resource_id, m["resources"][resource_id])

        return await self._tx(context, read)
