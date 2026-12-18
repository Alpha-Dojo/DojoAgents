"""Import compatibility for the former implementations package."""

from importlib import import_module
import sys

_TARGETS = {
    "current": "dojoagents.memory.stores.current",
    "file_io": "dojoagents.memory.stores.file_io",
    "local": "dojoagents.memory.stores.local",
    "local_memory": "dojoagents.memory.stores.local_memory",
    "local_store": "dojoagents.memory.stores.local_store",
    "path_names": "dojoagents.memory.stores.path_names",
    "admin": "dojoagents.memory.admin",
    "jobs": "dojoagents.memory.jobs",
    "knowledge": "dojoagents.memory.knowledge",
    "layers": "dojoagents.memory.layers",
    "manager": "dojoagents.memory.manager",
    "reader": "dojoagents.memory.reader",
    "release": "dojoagents.memory.release",
    "scheduler": "dojoagents.memory.scheduler",
    "policy": "dojoagents.memory.policy",
    "skill_summary": "dojoagents.harnesses.built_in.financial.memory.skill_summary",
}
for _name, _target in _TARGETS.items():
    sys.modules[f"{__name__}.{_name}"] = import_module(_target)

from ..layers import CommittedTurnSource, LatestStatement, PersonalLayers, PolicyExtractor  # noqa: E402
from ..stores.local import LocalBackend  # noqa: E402

__all__ = ["CommittedTurnSource", "LatestStatement", "PersonalLayers", "PolicyExtractor", "LocalBackend"]
