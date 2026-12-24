"""Default personal layer implementations and processing pipeline."""

from __future__ import annotations

from dataclasses import asdict
from .interfaces.layers import Evidence, L0Source, L1Extractor, L2Consolidator
from .interfaces.contracts import Scope, Source
from .policy import call_policy
from .telemetry import MemoryRef, bind_activity, memory_call
from .interfaces.store import ChangeSet, Conflict, MemoryStore, Snapshot, digest


class PolicyExtractor:
    async def observe(self, evidence, policy):
        source = evidence.source
        if not source.is_private_user(evidence.scope.owner):
            raise PermissionError("personal evidence required")
        return tuple(await call_policy(policy.extract, source, evidence.message))


class LatestStatement:
    async def consolidate(self, observation, previous):
        if previous and previous["known"] > observation["known"]:
            return None
        return dict(observation, layer="L2", dependencies=[*observation["dependencies"], observation["asset"]])


class PersonalLayers:
    """Pure preparation. The caller commits L1, optional L2 and completion atomically."""

    def __init__(self, extractor: PolicyExtractor | None = None, consolidator: L2Consolidator | None = None):
        self.extractor = extractor or PolicyExtractor()
        self.consolidator = consolidator or LatestStatement()

    async def process(self, store: MemoryStore, source: L0Source, scope: Scope, source_id: str, spec, operation: str, *, holdings=False, complete=False):
        """Called by a host job or the local dispatcher. Reauthorize before returning even a duplicate receipt."""
        with bind_activity(
            tenant_id=scope.tenant,
            user_id=scope.owner,
            project_id=scope.project,
            harness_id=spec.harness_id,
            policy_version=spec.policy_version,
        ):
            with memory_call("process", layer="L0") as metric:
                return await self._process(store, source, scope, source_id, spec, operation, holdings, complete, metric)

    async def _process(self, store, source, scope, source_id, spec, operation, holdings, complete, metric):
        base = await store.snapshot(scope)
        evidence = await source.load(scope, source_id)
        if evidence.scope != scope or evidence.source_id != source_id or not evidence.source.is_private_user(scope.owner):
            raise PermissionError("mismatched source")
        request = digest([asdict(scope), source_id, spec.harness_id, spec.policy_version, holdings, complete])
        prior = await store.operation(base, operation)
        if prior:
            if prior.get("request") != request:
                raise Conflict("operation reused")
            metric.update(status="skipped", reason="replay")
            return prior
        with bind_activity(turn_id=evidence.turn_id, phase=evidence.source.stage, purpose=evidence.source.purpose):
            rows = await self.prepare(store, base, evidence, spec, operation, holdings=holdings)
            with memory_call("commit", epoch=base.epoch, input_count=len(rows)) as commit:
                receipt = await store.apply(base, operation, ChangeSet(revisions=rows, complete=operation if complete else None, request=request))
                commit["items"] = tuple(MemoryRef(row["asset"], ref) for row, ref in zip(rows, receipt["refs"]))
                metric["count"] = len(rows)
                return receipt

    async def prepare(self, store: MemoryStore, base: Snapshot, evidence: Evidence, spec, operation: str, *, holdings=False):
        if base.scope != evidence.scope or not evidence.source.is_private_user(base.scope.owner) or evidence.source.project != base.scope.project or not spec.user:
            raise PermissionError("invalid personal scope")
        namespace = digest([spec.harness_id, spec.policy_version])
        items = []
        provider = spec.user
        with memory_call("extract", layer="L1") as metric:
            candidates = await provider.observe(evidence) if isinstance(provider, L1Extractor) else await self.extractor.observe(evidence, spec.user)
            metric["count"] = len(candidates)
        for i, candidate in enumerate(candidates):
            if candidate.category == "holdings" and (not holdings or not candidate.expires):
                continue
            asset = digest([namespace, evidence.source.purpose, candidate.category, candidate.key])
            if await store.suppressed(base, asset, evidence.known):
                continue
            observation = dict(
                **asdict(candidate),
                asset=digest([operation, i]),
                layer="L1",
                status="observation",
                branch="user",
                harness=spec.harness_id,
                version=spec.policy_version,
                purpose=evidence.source.purpose,
                known=evidence.known,
                dependencies=[evidence.source_id],
                author=base.scope.owner,
                turn=evidence.turn_id,
                session=evidence.session_uid,
            )
            items.append(observation)
            previous = await store.current(base, asset)
            consolidator = provider if isinstance(provider, L2Consolidator) else self.consolidator
            with memory_call("consolidate", layer="L2", input_count=1 + int(previous is not None)) as metric:
                merged = await consolidator.consolidate(dict(observation), await store.read(base, previous) if previous else None)
                metric.update(count=int(merged is not None), reason="deferred" if merged is None else ("revision" if previous else "new"))
            if merged is not None:
                items.append(
                    dict(
                        merged,
                        asset=asset,
                        layer="L2",
                        status="active" if merged.get("status") in (None, "observation") else merged["status"],
                        verified_at=merged.get("verified_at", evidence.known),
                        known=evidence.known,
                        author=base.scope.owner,
                        category=candidate.category,
                        key=candidate.key,
                        branch="user",
                        harness=spec.harness_id,
                        version=spec.policy_version,
                        purpose=evidence.source.purpose,
                        dependencies=list(dict.fromkeys([evidence.source_id, observation["asset"], *merged["dependencies"]])),
                    )
                )
        return tuple(items)


class CommittedTurnSource:
    """Adapt a Turn returned by the trusted session store, never a client payload."""

    def __init__(self, turn, namespace, owner):
        self.turn, self.namespace, self.owner = turn, namespace, owner

    async def load(self, scope, source_id):
        turn = self.turn
        meta = turn.memory_source
        if (
            not isinstance(meta, dict)
            or meta.get("namespace") != self.namespace
            or meta.get("owner", "local") != self.owner
            or meta.get("identity") != digest(asdict(scope))
            or source_id != digest([turn.session_uid, turn.turn_id, meta])
            or not isinstance(turn.input, dict)
            or not isinstance(turn.input.get("message"), str)
            or meta.get("message_hash") != digest(turn.input["message"])
        ):
            raise PermissionError("invalid committed evidence")
        source = Source(**meta["source"])
        if source.holdout or source.project != scope.project or not source.author or not source.purpose:
            raise PermissionError("ineligible evidence")
        action = meta.get("action")
        if action == "PROPOSE_MEMORY" and source.is_private_user(scope.owner):
            message = turn.input["message"]
        elif action == "PROPOSE_KNOWLEDGE" and source.kind == "tool" and source.licensed and source.verified_ref:
            message = ""
        elif action == "REFERENCE_SAVED_ASSET" and source.kind == "saved" and source.author == scope.owner and source.verified_ref:
            message = ""
        else:
            raise PermissionError("invalid disposition")
        return Evidence(scope, source, source_id, turn.session_uid, turn.turn_id, turn.run_id, turn.created_at.timestamp(), message)
