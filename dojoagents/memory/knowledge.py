"""Current-item policy entry points and backwards-compatible shadow evaluation."""

from dataclasses import dataclass

from .interfaces.contracts import Candidate, Lookup, ConsolidationPolicy, ProposalPolicy, QueryPolicy
from .policy import call_policy
from .telemetry import memory_call, MemoryRef, context_fields
from .interfaces.store import Conflict, digest


async def propose(policy, context, sources, layer, kind):
    """One policy call per eligible unit. No implicit L1 promotion or approval."""
    with memory_call(
        "propose" if layer == "L1" else "consolidate",
        branch="rsi",
        layer=layer,
        input_count=len(sources),
        **context_fields(context),
        run_id=context.run_id,
        purpose=context.purpose,
    ) as metric:
        candidate = await _propose(policy, context, sources, layer, kind)
        metric["count"] = int(candidate is not None)
        return candidate


async def _propose(policy, context, sources, layer, kind):
    if layer not in ("L1", "L2") or not sources or not kind:
        raise ValueError("invalid proposal input")
    if any(
        ref.scope != context.scope or not ref.grant_ref or not ref.source_id or not ref.source_hash or ref.source_kind not in ("licensed_tool", "licensed_evidence")
        for ref in sources
    ):
        raise PermissionError("invalid knowledge source")
    if layer == "L1" and isinstance(policy, ProposalPolicy):
        method = policy.propose
    elif layer == "L2" and isinstance(policy, ConsolidationPolicy):
        method = policy.consolidate
    else:
        raise NotImplementedError("requested knowledge capability unavailable")
    result = await call_policy(method, context, sources, layer, kind)
    if result is not None and (not isinstance(result, Candidate) or result.category != kind):
        raise ValueError("proposal target mismatch")
    return result


async def lookup(spec, context, query):
    with memory_call("lookup", branch="rsi", layer="L2", **context_fields(context), run_id=context.run_id, purpose=context.purpose) as metric:
        result = await _lookup(spec, context, query)
        metric["items"] = tuple(MemoryRef(ref.knowledge_id, ref.content_sha256) for ref, _ in result.items)
        if not result.items:
            metric["reason"] = "unavailable" if "unavailable" in result.limitations else "empty"
        return result


async def _lookup(spec, context, query):
    if context.harness != spec.harness_id:
        raise PermissionError("harness mismatch")
    if spec.current_items is None:
        return Lookup(limitations=("unavailable",))
    kind = await call_policy(spec.rsi.map_query, context, query) if isinstance(spec.rsi, QueryPolicy) else query
    return await spec.current_items(context.scope).lookup(context, kind)


@dataclass(frozen=True)
class Evidence:
    reference: str
    revision: str
    known: float
    licensed: bool
    holdout: bool = False


@dataclass(frozen=True)
class KnowledgeCandidate:
    kind: str
    producer: str
    run: str
    purpose: str
    consumers: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    expires: float

    def __post_init__(self):
        if self.kind not in ("E1", "E2", "E3") or not self.evidence or not self.consumers or not self.purpose:
            raise ValueError("missing release requirements")
        if any(e.holdout or not e.licensed or not e.reference or not e.revision for e in self.evidence):
            raise PermissionError("ineligible evidence")

    @property
    def fingerprint(self):
        from dataclasses import asdict

        return digest(asdict(self))


@dataclass(frozen=True)
class Verdict:
    claim_id: str
    version: int
    probability: float
    outcome: bool
    settled: float


class ShadowLedger:
    """One contribution per claim, with append-only adjudication history."""

    def __init__(self):
        self.history: dict[str, list[Verdict]] = {}

    def record(self, verdict: Verdict):
        if not verdict.claim_id or not 0 <= verdict.probability <= 1 or verdict.version < 1:
            raise ValueError("invalid settlement")
        rows = self.history.setdefault(verdict.claim_id, [])
        if verdict in rows:
            return
        if rows and (rows[-1].version >= verdict.version or rows[0].probability != verdict.probability or rows[-1].settled > verdict.settled):
            raise Conflict("invalid adjudication revision")
        rows.append(verdict)

    def contributions(self, cutoff):
        return {claim: versions[-1] for claim, rows in self.history.items() if (versions := [v for v in rows if v.settled <= cutoff])}
