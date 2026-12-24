"""Bounded execution of host-provided policy hooks."""

import inspect
from dojoagents.utils.async_runtime import run_sync_bounded


def __getattr__(name):
    if name == "PreferencePolicy":
        from dojoagents.harnesses.built_in.financial.memory.providers import PreferencePolicy

        return PreferencePolicy
    raise AttributeError(name)


async def call_policy(method, *args):
    """Support both legacy sync policies and async host implementations outside store locks."""
    if inspect.iscoroutinefunction(method):
        return await method(*args)
    result = await run_sync_bounded(method, *args)
    return await result if inspect.isawaitable(result) else result
