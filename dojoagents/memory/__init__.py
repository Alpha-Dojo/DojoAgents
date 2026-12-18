"""Public contracts and backwards-compatible imports for DojoAgents 0.2.15."""

import sys
from importlib import import_module
from types import ModuleType

from . import interfaces
from .interfaces import *  # noqa: F401,F403
from .interfaces import contracts, dispatch, provider, store

_DEFAULTS = ("CommittedTurnSource", "LatestStatement", "PersonalLayers", "PolicyExtractor", "LocalBackend")
__all__ = [*interfaces.__all__, *_DEFAULTS]


def __getattr__(name):
    if name in _DEFAULTS:
        return getattr(import_module(".stores.local" if name == "LocalBackend" else ".layers", __name__), name)
    if name in _LEGACY:
        return _load(name)
    raise AttributeError(name)


# Old flat module paths remain valid without importing the local backend on interface imports.
def _load(name):
    module = import_module(_LEGACY[name])
    sys.modules[f"{__name__}.{name}"] = globals()[name] = module
    return module


def _legacy_module(name):
    alias = ModuleType(f"{__name__}.{name}")
    alias.__getattr__ = lambda attr: getattr(_load(name), attr)
    return alias


_LEGACY = {
    "current": "dojoagents.memory.stores.current",
    "file_io": "dojoagents.memory.stores.file_io",
    "local": "dojoagents.memory.stores.local",
    "local_memory": "dojoagents.memory.stores.local_memory",
    "local_store": "dojoagents.memory.stores.local_store",
    "path_names": "dojoagents.memory.stores.path_names",
    "skill_summary": "dojoagents.harnesses.built_in.financial.memory.skill_summary",
}
for _name in _LEGACY:
    sys.modules[f"{__name__}.{_name}"] = _legacy_module(_name)
for _module in (contracts, dispatch, provider, store):
    sys.modules[_module.__name__.replace(".interfaces.", ".")] = _module
