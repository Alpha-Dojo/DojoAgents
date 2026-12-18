"""Host storage contract. Hosts must authorize every snapshot and CAS."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Literal, NotRequired, Protocol, TypedDict, runtime_checkable

from .contracts import Scope


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


class Conflict(RuntimeError):
    """Stale generation or conflicting operation."""


@dataclass(frozen=True)
class Snapshot:
    scope: Scope
    head: str
    epoch: int


class Revision(TypedDict):
    asset: str
    layer: Literal["L1", "L2", "reference"]
    branch: Literal["user", "rsi"]
    harness: str
    version: str
    purpose: str
    known: float
    dependencies: list[str]
    category: str
    value: str
    key: NotRequired[str]
    author: NotRequired[str]
    session: NotRequired[str]
    turn: NotRequired[str]
    reference: NotRequired[str]
    expires: NotRequired[float | None]
    previous: NotRequired[str | None]
    correction: NotRequired[str]
    status: NotRequired[str]
    verified_at: NotRequired[float]
    evidence_start: NotRequired[int]
    evidence_end: NotRequired[int]


@dataclass(frozen=True)
class MemoryFeedback:
    event_id: str
    item_id: str
    outcome_ref: str
    available_at: float


class Receipt(TypedDict):
    invalidations: NotRequired[list[str]]
    operation: str
    hash: str
    epoch: int
    refs: list[str]
    request: NotRequired[str]


@dataclass(frozen=True)
class Pending:
    operation: str
    namespace: str
    source: str
    session: str
    turn: str
    sequence: int
    action: str


@dataclass(frozen=True)
class ChangeSet:
    """Apply all changes and record the operation receipt in the same transaction."""

    revisions: tuple[Revision, ...] = ()
    enqueue: tuple[Pending, ...] = ()
    complete: str | None = None
    revoke: str | None = None
    request: str | None = None


@dataclass(frozen=True)
class Selection:
    harness: str
    version: str
    purpose: str
    layer: Literal["L1", "L2", "reference"] = "L2"
    branch: Literal["user", "rsi"] = "user"


@runtime_checkable
class RevisionLookup(Protocol):
    """Find candidate revision IDs. Authorization and time checks still apply on read."""

    async def search(self, snapshot: Snapshot, selection: Selection, *, indexed: bool = True) -> tuple[str, ...]: ...


L3Lookup = RevisionLookup  # prior name for storage preselection


@runtime_checkable
class MemoryReader(RevisionLookup, Protocol):
    """Personal read port. Snapshot is an opaque scoped generation and revocation fence."""

    async def snapshot(self, scope: Scope) -> Snapshot: ...
    async def read(self, snapshot: Snapshot, revision: str) -> Revision: ...
    async def current(self, snapshot: Snapshot, asset: str) -> str | None: ...


@runtime_checkable
class MemoryStore(MemoryReader, Protocol):
    """CAS on head and epoch. Duplicate operation + same payload returns its first receipt."""

    async def suppressed(self, base: Snapshot, asset: str, known: float) -> bool: ...
    async def apply(self, base: Snapshot, operation: str, change: ChangeSet) -> Receipt: ...
    async def operation(self, base: Snapshot, operation: str) -> Receipt | None: ...
    async def revoke(self, base: Snapshot, target: str, operation: str) -> Receipt: ...


@runtime_checkable
class PendingStore(Protocol):
    """Only required for framework-owned dispatch. Managed hosts use their own job ledger."""

    async def pending(self, base: Snapshot, namespace: str, session: str | None = None) -> tuple[Pending, ...]: ...


@runtime_checkable
class DispatchStore(MemoryStore, PendingStore, Protocol):
    pass


@runtime_checkable
class MemoryIndex(Protocol):
    """Optional L3 maintenance. Search must still work without an index."""

    async def rebuild(self, scope: Scope) -> int: ...
