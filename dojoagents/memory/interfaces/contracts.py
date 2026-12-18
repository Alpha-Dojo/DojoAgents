"""Trusted host inputs. Never construct Source from chat metadata or tool arguments."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Awaitable, Callable, Protocol, Self, runtime_checkable

if TYPE_CHECKING:
    from .layers import HarnessMemoryProvider


@dataclass(frozen=True)
class Source:
    author: str
    kind: str
    purpose: str = "presentation"
    stage: str = "private"
    project: str = ""
    verified_ref: str = ""
    licensed: bool = False
    holdout: bool = False
    source_hash: str = ""
    grant_ref: str = ""
    target_kind: str = ""

    def is_private_user(self, actor: str) -> bool:
        return self.stage == "private" and self.kind == "user" and self.author == actor and not self.holdout

    def __post_init__(self):
        if type(self.licensed) is not bool or type(self.holdout) is not bool:
            raise ValueError("source flags must be boolean")


@dataclass(frozen=True)
class Scope:
    tenant: str
    owner: str
    project: str = ""

    def __post_init__(self):
        if not self.tenant.strip() or not self.owner.strip():
            raise ValueError("missing personal scope")


@dataclass(frozen=True)
class Candidate:
    key: str
    value: str
    category: str = "preference"
    expires: float | None = None


@runtime_checkable
class BranchPolicy(Protocol):
    def extract(self, source: Source, text: str) -> tuple[Candidate, ...] | Awaitable[tuple[Candidate, ...]]: ...


@dataclass(frozen=True)
class MemoryPolicySpec:
    harness_id: str
    policy_version: str
    user: BranchPolicy | HarnessMemoryProvider | None = None
    rsi: BranchPolicy | ProposalPolicy | ConsolidationPolicy | None = None
    current_items: Callable[[Scope], CurrentItems] | None = None

    def __post_init__(self):
        if not self.harness_id or not self.policy_version or not (self.user or self.rsi):
            raise ValueError("missing memory policy or version")


@dataclass(frozen=True)
class RunContext:
    tenant: str
    actor: str
    project: str
    run_id: str
    harness: str
    phase: str
    purpose: str
    as_of: float

    @property
    def scope(self) -> Scope:
        return Scope(self.tenant, self.actor, self.project)


@dataclass(frozen=True)
class SourceRef:
    scope: Scope
    source_kind: str
    source_id: str
    source_hash: str
    grant_ref: str


@dataclass(frozen=True)
class ItemRef:
    scope: Scope
    knowledge_id: str
    content_sha256: str


@dataclass(frozen=True)
class Lookup:
    items: tuple[tuple[ItemRef, str], ...] = ()
    limitations: tuple[str, ...] = ()


@runtime_checkable
class CurrentItems(Protocol):
    async def lookup(self, context: RunContext, query: str) -> Lookup: ...
    async def validate_use(self, context: RunContext, refs: tuple[ItemRef, ...]) -> str: ...
    async def submit(self, context: RunContext, sources: tuple[SourceRef, ...], layer: str, candidate: Candidate, *, expected: ItemRef | None = None) -> ItemRef: ...


@runtime_checkable
class ProposalPolicy(Protocol):
    def propose(self, context: RunContext, sources: tuple[SourceRef, ...], layer: str, kind: str) -> Candidate | None | Awaitable[Candidate | None]: ...


@runtime_checkable
class ConsolidationPolicy(Protocol):
    def consolidate(self, context: RunContext, sources: tuple[SourceRef, ...], layer: str, kind: str) -> Candidate | None | Awaitable[Candidate | None]: ...


@runtime_checkable
class QueryPolicy(Protocol):
    def map_query(self, context: RunContext, query: str) -> str | Awaitable[str]: ...


@runtime_checkable
class KnowledgeReview(Protocol):
    async def review(self, context: RunContext, ref: ItemRef, *, activate: bool) -> None: ...
    async def revoke_source(self, context: RunContext, source: SourceRef) -> None: ...
    async def inspect(self, context: RunContext) -> list[dict]: ...


@runtime_checkable
class KnowledgeStore(Protocol):
    """Optional current-knowledge port on the registered adapter."""

    def current_items(self, scope: Scope) -> CurrentItems: ...


class ExtractionModel(Protocol):
    """Narrow model capability. No conversation history, credentials or tools."""

    async def generate(self, instruction: str, source_text: str) -> dict: ...


@runtime_checkable
class ModelAwarePolicy(Protocol):
    def with_model(self, model: ExtractionModel) -> Self: ...
