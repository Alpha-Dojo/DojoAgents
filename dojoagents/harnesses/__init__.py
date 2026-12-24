"""The single formal Harness capability namespace."""

from dojoagents.memory.interfaces.contracts import MemoryPolicySpec

from .base import AgentHarness, HarnessDescriptor, validate_harness
from .builder import HarnessBuilder
from .capabilities import HarnessCapabilities, HistoryPolicy
from .context import (
    HarnessBuildContext,
    HarnessRuntimeContext,
    HarnessObjectFacade,
    HarnessSessionContext,
    HarnessSessionStateFacade,
    HarnessTurnContext,
    TurnContext,
)
from .decisions import CompletionDecision, ToolControlDecision
from .errors import (
    CapabilityConflictError,
    HarnessError,
    HarnessLifecycleError,
    HarnessLoadError,
    InvalidHarnessError,
)
from .lifecycle import LifecycleManager
from .loader import HarnessLoader
from .runtime import HarnessRuntime
from .state import (
    HarnessRuntimeState,
    HarnessSessionState,
    HarnessStateCodec,
    HarnessTurnState,
)

__all__ = [
    "MemoryPolicySpec",
    "AgentHarness",
    "CapabilityConflictError",
    "CompletionDecision",
    "HarnessBuildContext",
    "HarnessBuilder",
    "HarnessCapabilities",
    "HistoryPolicy",
    "HarnessDescriptor",
    "HarnessError",
    "HarnessLifecycleError",
    "HarnessLoadError",
    "HarnessLoader",
    "LifecycleManager",
    "HarnessRuntimeContext",
    "HarnessRuntime",
    "HarnessObjectFacade",
    "HarnessRuntimeState",
    "HarnessSessionContext",
    "HarnessSessionStateFacade",
    "HarnessSessionState",
    "HarnessStateCodec",
    "HarnessTurnContext",
    "HarnessTurnState",
    "InvalidHarnessError",
    "ToolControlDecision",
    "TurnContext",
    "validate_harness",
]
