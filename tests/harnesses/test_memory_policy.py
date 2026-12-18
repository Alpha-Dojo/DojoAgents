import pytest

from dojoagents.harnesses import HarnessBuilder, HarnessDescriptor, MemoryPolicySpec, CapabilityConflictError
from dojoagents.config.loader import _to_config
from dojoagents.harnesses.built_in.financial.memory.providers import PreferencePolicy


@pytest.mark.parametrize("name", ["analyst", "strategy", "operation"])
def test_policy_is_registered_once_and_bound_to_harness(name):
    builder = HarnessBuilder(HarnessDescriptor(name, "1", name))
    policy = MemoryPolicySpec(name, "1", PreferencePolicy())
    with pytest.raises(CapabilityConflictError):
        builder.set_memory_policy(MemoryPolicySpec("other", "1", PreferencePolicy()))
    builder.set_memory_policy(policy)
    with pytest.raises(CapabilityConflictError):
        builder.set_memory_policy(policy)
    assert builder.build().memory_policy == policy


def test_configuration_is_opt_in():
    assert _to_config({}).memory.mode == "legacy"
    for value in ({"mode": "unknown"}, {"recall": "false"}, {"extract": 1}):
        with pytest.raises(ValueError):
            _to_config({"memory": value})
