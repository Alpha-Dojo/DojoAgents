"""Layer contracts and source evidence for the personal branch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .contracts import Candidate, Scope, Source
from .store import Revision


@dataclass(frozen=True)
class Evidence:
    scope: Scope
    source: Source
    source_id: str
    session_uid: str
    turn_id: str
    run_id: str
    known: float
    message: str


class L0Source(Protocol):
    """Recover only committed, verified evidence. Never derive authority from a message role."""

    async def load(self, scope: Scope, source_id: str) -> Evidence: ...


@runtime_checkable
class L1Extractor(Protocol):
    async def observe(self, evidence: Evidence) -> tuple[Candidate, ...]: ...


@runtime_checkable
class L2Consolidator(Protocol):
    async def consolidate(self, observation: Revision, previous: Revision | None) -> Revision | None: ...


@dataclass(frozen=True)
class MemoryReadContext:
    scope: Scope
    purpose: str
    phase: str
    cutoff: float
    token_budget: int


@dataclass(frozen=True)
class MemoryItem:
    """Authorized input to L3. Providers can only select IDs from this set."""

    id: str
    kind: str
    key: str
    value: str
    source_refs: tuple[str, ...]
    available_at: float
    verified_at: float
    status: str
    supersedes: str | None


@runtime_checkable
class L3Projector(Protocol):
    async def project(self, context: MemoryReadContext, items: tuple[MemoryItem, ...]) -> tuple[str, ...]: ...


@runtime_checkable
class HarnessMemoryProvider(L1Extractor, L2Consolidator, L3Projector, Protocol):
    """Domain decisions only. No access to the store, queue or model history."""

    def correct(self, current: Revision, value: str) -> str: ...


@runtime_checkable
class PresentationHints(Protocol):
    """Translate validated preference codes into fixed, non-executable display defaults."""

    def presentation_hint(self, key: str, value: str) -> str: ...
