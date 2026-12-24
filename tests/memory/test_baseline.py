import pytest

from dojoagents.memory.interfaces.contracts import Source
from dojoagents.harnesses.built_in.financial.memory.providers import PreferencePolicy


@pytest.mark.parametrize(
    "text, kind, expected",
    [
        ("preference: concise", "user", ["concise"]),
        ("preference: concise?", "user", []),
        ("research_uid=r-0000000000000000", "template", []),
        ("old holdings", "user", []),
        ("preference: concise", "saved", []),
        ("preference: concise", "tool", []),
    ],
)
def test_only_explicit_preferences(text, kind, expected):
    assert [item.value for item in PreferencePolicy().extract(Source("alice", kind), text)] == expected
