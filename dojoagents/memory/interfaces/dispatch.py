"""Turn boundary shared by local dispatch and transaction-owned managed dispatch."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, TypedDict, runtime_checkable

from .contracts import MemoryPolicySpec
from .store import MemoryReader

if TYPE_CHECKING:
    from dojoagents.agent.models import ChatRequest
    from dojoagents.config.models import MemoryConfig
    from dojoagents.sessions.models import SessionPrincipal


class Descriptor(TypedDict):
    owner: str
    source: dict
    namespace: str
    action: str
    identity: str
    message_hash: str


@runtime_checkable
class MemoryDispatch(Protocol):
    policy: MemoryPolicySpec
    config: MemoryConfig
    store: MemoryReader | None

    def describe(self, request: ChatRequest) -> Descriptor | None: ...
    async def reconcile(self, principal: SessionPrincipal, session_id: str, project: str) -> None: ...
    async def wake(self, principal: SessionPrincipal, session_id: str, project: str) -> None: ...
