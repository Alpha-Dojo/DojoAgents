from hashlib import sha256

import pytest

from dojoagents.skills.catalog import PublishedSkill, Resource, SkillCatalog, skill_access
from dojoagents.skills.manager import SkillManager
from dojoagents.tools.skill_manage import SkillViewTool, SkillsListTool
from dojoagents.agent.models import ChatRequest
from dojoagents.sessions.models import SessionPrincipal


@pytest.mark.asyncio
async def test_reads_are_pinned_and_authorized(tmp_path):
    path = tmp_path / "SKILL.md"
    resource = Resource("main", path, sha256(b"read").hexdigest(), frozenset({"objective"}))
    entry = PublishedSkill("guide", "approved", (resource,), frozenset({"viewer"}))
    with pytest.raises(ValueError):
        SkillCatalog([entry, entry])
    manager = SkillManager([tmp_path], catalog=SkillCatalog([entry]))
    assert not manager.list_skills()
    view = SkillViewTool(manager)
    with skill_access(ChatRequest("hello", session_id="s", principal=SessionPrincipal("alice", roles=frozenset({"viewer"})))):
        assert "approved" in manager.prompt_block()
        assert "guide" in (await SkillsListTool(manager).handle_call({}))["content"]
        path.write_text("read")
        assert manager.load_skill("guide") == "read"
        assert (await view.handle_call({"name": "guide"}))["content"] == "read"
        path.write_text("edit")
        assert manager.load_skill("guide") is None
        target = tmp_path / "target"
        target.write_text("read")
        path.unlink()
        path.symlink_to(target)
        assert manager.load_skill("guide") is None
        path.unlink()
        path.write_text("read")
        manager.disabled_skills.add("guide")
        assert not (await view.handle_call({"name": "guide"}))["metadata"]["ok"]
        assert not manager.prompt_block()
