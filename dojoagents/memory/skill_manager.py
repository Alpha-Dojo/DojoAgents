"""Scoped skill sources are trusted release manifests, never discovered directories."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
import re
import sys
from typing import Any, Tuple, Dict
import yaml

from .telemetry import remember_read, skill_call, skill_ref, SkillRef
from .interfaces import Scope, SkillContext, SkillSelection


@dataclass(frozen=True)
class Resource:
    id: str
    path: Path
    sha256: str
    stages: frozenset[str]


@dataclass(frozen=True)
class PublishedSkill:
    name: str
    description: str
    resources: tuple[Resource, ...]
    roles: frozenset[str] = frozenset()
    tools: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ()
    owner: Scope | None = None


@dataclass
class SkillRun:
    context: SkillContext
    entries: dict[str, SkillSelection]
    loaded: dict[str, set[str]] = field(default_factory=dict)


_pinned = ContextVar("pinned_skills", default=None)
_access = ContextVar("skill_access", default=None)


@contextmanager
def skill_access(request):
    source = request.memory_source
    principal = request.principal
    scope = Scope(principal.tenant_id, principal.user_id, source.project if source else "")
    stage = source.stage if source else "objective"
    if stage == "private" and not source.is_private_user(principal.user_id):
        stage = "objective"
    pin = _pinned.set(None)
    token = _access.set((scope, principal.roles, request.channel, stage))
    try:
        yield
    finally:
        _access.reset(token)
        _pinned.reset(pin)


class SkillCatalog:
    def __init__(self, entries):
        self.entries = {}
        for entry in entries:
            if entry.name in self.entries or len({r.id for r in entry.resources}) != len(entry.resources):
                raise ValueError("duplicate skill or resource")
            self.entries[entry.name] = entry

    def available(self, manager, resource_id="main"):
        access = _access.get()
        if not access:
            return
        scope, roles, platform, stage = access
        for name, entry in self.entries.items():
            if entry.owner and (scope != entry.owner or stage != "private"):
                continue
            if entry.roles and not roles.intersection(entry.roles):
                continue
            if name in manager.disabled_skills or name in manager.platform_disabled.get(platform, ()):
                continue
            if not manager._matches_platform({"platforms": entry.platforms and list(entry.platforms)}):
                continue
            if not set(entry.tools) <= manager.loaded_tools:
                continue
            resources = {r.id: r for r in entry.resources if stage in r.stages}
            if "main" in resources and resource_id in resources:
                yield entry, resources[resource_id]

    def load(self, manager, name, resource_id="main"):
        for entry, resource in self.available(manager, resource_id):
            if entry.name != name:
                continue
            path = resource.path
            if not path.is_absolute() or {"..", "candidates", "generated"}.intersection(path.parts):
                return None
            if any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file():
                return None
            with path.open("rb") as stream:
                content = stream.read(65537)
            if len(content) <= 65536 and sha256(content).hexdigest() == resource.sha256:
                return content.decode()
        return None


def build_skill_manager(config, sources, registry, *, scoped):

    catalog = SkillCatalog(spec.provider for spec in sources if isinstance(spec.provider, PublishedSkill)) if scoped else None
    skill_dirs = [spec.provider for spec in sources if isinstance(spec.provider, (str, Path))]
    return SkillManager(
        skill_dirs=[] if scoped else skill_dirs,
        catalog=catalog,
        disabled_skills=config.skills.disabled,
        platform_disabled=config.skills.platform_disabled,
        loaded_tools=[tool.name for tool in registry.all()],
        enable_cache=config.agent.enable_skill_cache,
        lazy_skills=config.agent.lazy_skills,
    )


PLATFORM_MAP = {
    "macos": "darwin",
    "linux": "linux",
    "windows": "win32",
}


class SkillManager:
    def __init__(
        self,
        skill_dirs: list[str | Path] | None = None,
        disabled_skills: list[str] | None = None,
        platform_disabled: dict[str, list[str]] | None = None,
        loaded_tools: list[str] | None = None,
        enable_cache: bool = True,
        lazy_skills: bool = True,
        catalog: SkillCatalog | None = None,
    ) -> None:
        self.lifecycle = None
        self.catalog = catalog
        self.skill_dirs = [Path(path).expanduser() for path in (skill_dirs or [])]
        self.disabled_skills = set(disabled_skills or [])
        self.platform_disabled = platform_disabled or {}
        self.loaded_tools = set(loaded_tools or [])
        self.enable_cache = enable_cache
        self.lazy_skills = lazy_skills
        self.cache = None
        if enable_cache and self.skill_dirs:
            from dojoagents.skills.cache import SkillPromptCache

            self.cache = SkillPromptCache()

    async def prepare(self, harness):
        access = _access.get()
        if self.lifecycle is None or not access:
            return
        scope, roles, platform, phase = access
        context = SkillContext(scope.tenant, scope.owner, harness, phase, scope.project, tuple(sorted(roles)))
        entries = {}
        for item in await self.lifecycle.resolve(context):
            if item.name in self.catalog.entries:
                # Never let a generated name shadow an explicit release.
                continue
            if item.name in entries:
                raise ValueError("ambiguous published skill name")
            if item.name in self.disabled_skills or item.name in self.platform_disabled.get(platform, ()):
                continue
            if set(item.required_tools) <= self.loaded_tools:
                entries[item.name] = item
        _pinned.set(SkillRun(context, entries))

    def visible(self):
        yield from (entry for entry, _ in self.catalog.available(self))
        run = _pinned.get()
        if run:
            yield from run.entries.values()

    async def validate_skills(self):
        run = _pinned.get()
        if run:
            for entry in run.entries.values():
                if entry.name in self.disabled_skills or entry.name in self.platform_disabled.get(_access.get()[2], ()) or not set(entry.required_tools) <= self.loaded_tools:
                    raise PermissionError("skill capabilities changed")
                await self.lifecycle.validate(run.context, entry)

    async def read_skill(self, name, resource_id="main"):
        with skill_call("read") as metric:
            text = await self._read_skill(name, resource_id)
            if not text:
                metric.update(status="unavailable", reason="missing_or_denied")
                return text
            run = _pinned.get()
            entry = run.entries.get(name) if run else None
            if entry is None:
                entry = self.catalog.entries[name]
            ref = skill_ref(entry, resource_id)
            metric.update(call_id=remember_read(text, ref), skills=(ref,), size_bytes=len(text.encode()))
            return text

    async def _read_skill(self, name, resource_id):
        from dojoagents.utils.async_runtime import run_sync_bounded

        run = _pinned.get()
        if run and name in run.entries:
            entry = run.entries[name]
            if resource_id not in entry.resource_ids:
                return None
            await self.validate_skills()
            text = await self.lifecycle.read(run.context, entry, resource_id)
            run.loaded.setdefault(name, set()).add(resource_id)
            return text
        return await run_sync_bounded(self.catalog.load, self, name, resource_id)

    def usage(self):
        run = _pinned.get()
        if not run:
            return []
        return [
            dict(
                name=e.name,
                skill_id=e.skill_id,
                version_id=e.version_id,
                content_hash=e.content_hash,
                binding_id=e.binding_id,
                resources=sorted(run.loaded.get(e.name, ())),
            )
            for e in run.entries.values()
        ]

    @staticmethod
    def parse_frontmatter(content: str) -> Tuple[Dict[str, Any], str]:
        """Parses the YAML frontmatter from a markdown string."""
        frontmatter: Dict[str, Any] = {}
        body = content
        if not content.strip().startswith("---"):
            return frontmatter, body

        # Find the closing boundary
        end_match = re.search(r"\n---\s*\n", content[3:])
        if not end_match:
            return frontmatter, body

        yaml_content = content[3 : end_match.start() + 3]
        body = content[end_match.end() + 3 :]
        try:
            parsed = yaml.safe_load(yaml_content)
            if isinstance(parsed, dict):
                frontmatter = parsed
        except Exception:
            # Fallback simple line parsing for robustness
            for line in yaml_content.strip().split("\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    frontmatter[k.strip()] = v.strip()
        return frontmatter, body

    def _matches_platform(self, frontmatter: Dict[str, Any]) -> bool:
        """Returns True if the skill supports the current operating system."""
        platforms = frontmatter.get("platforms")
        if not platforms:
            return True
        if not isinstance(platforms, list):
            platforms = [platforms]
        current = sys.platform
        for p in platforms:
            normalized = str(p).lower().strip()
            mapped = PLATFORM_MAP.get(normalized, normalized)
            if current.startswith(mapped):
                return True
        return False

    def _matches_tool_requirements(self, frontmatter: Dict[str, Any]) -> bool:
        """Returns True if all required tools for the skill are loaded in the agent."""
        req_tools = frontmatter.get("requires_tools")
        if not req_tools:
            return True
        if not isinstance(req_tools, list):
            req_tools = [req_tools]
        return all(t in self.loaded_tools for t in req_tools)

    def _get_skill_content(self, skill_file: Path) -> tuple[dict[str, Any], str]:
        if self.enable_cache and self.cache:
            cached = self.cache.get(skill_file)
            if cached is not None:
                return cached

        content = skill_file.read_text(encoding="utf-8")
        frontmatter, body = self.parse_frontmatter(content)
        if self.enable_cache and self.cache:
            self.cache.set(skill_file, frontmatter, body)
        return frontmatter, body

    def prompt_block(self, platform: str | None = None) -> str:
        """Builds a concatenated text block or a catalog list of all valid, active skills."""
        if self.catalog is not None:
            with skill_call("catalog") as metric:
                visible = tuple(self.visible())
                entries = [f"{entry.name}: {entry.description}" for entry in visible]
                metric["skills"] = tuple(skill_ref(entry) for entry in visible)
            if not entries:
                return ""
            return "Available skills. Use skill_view to read the selected method before applying it.\n" + "\n".join(entries)
        active_disabled = set(self.disabled_skills)
        if platform and platform in self.platform_disabled:
            active_disabled.update(self.platform_disabled[platform])

        seen_skills: set[str] = set()
        skills_data: list[tuple[str, dict[str, Any], str]] = []

        for root in self.skill_dirs:
            if not root.exists():
                continue
            for skill_file in sorted(root.glob("*/SKILL.md")):
                skill_name = skill_file.parent.name
                if skill_name in active_disabled or skill_name in seen_skills:
                    continue

                try:
                    frontmatter, body = self._get_skill_content(skill_file)

                    # Apply platform and tool requirement checks
                    if not self._matches_platform(frontmatter):
                        continue
                    if not self._matches_tool_requirements(frontmatter):
                        continue

                    seen_skills.add(skill_name)
                    skills_data.append((skill_name, frontmatter, body))
                except Exception:
                    continue

        with skill_call("catalog", reason="legacy", count=len(skills_data)):
            pass
        if self.lazy_skills:
            if not skills_data:
                return ""
            lines = [
                "## Available Skills (Mandatory Lazy Loader)",
                "You have access to the following skills. Do NOT guess their instructions.",
                "You MUST call `skill_view(name='<skill_name>')` to load the full skill instructions before performing any workflow related to these skills.",
                "To list all available skills, you can also use `skills_list()`.",
                "",
                "Skill Catalog:",
            ]
            categories: dict[str, list[dict]] = {}
            for name, fm, _ in skills_data:
                cat = fm.get("category", "general")
                desc = fm.get("description", "No description provided.")
                categories.setdefault(cat, []).append({"name": name, "description": desc})

            for cat, items in sorted(categories.items()):
                lines.append(f"  Category: {cat}")
                for item in items:
                    lines.append(f"    - {item['name']}: {item['description']}")
            return "\n".join(lines)
        else:
            full_blocks = []
            for name, fm, body in skills_data:
                if fm:
                    fm_str = yaml.dump(fm, default_flow_style=False) if hasattr(yaml, "dump") else str(fm)
                    full_blocks.append(f"---\n{fm_str}---\n{body}")
                else:
                    full_blocks.append(body)
            return "\n\n".join(full_blocks)

    def list_skills(self, platform: str | None = None) -> list[str]:
        """Lists names of all available, non-disabled skills."""
        active_disabled = set(self.disabled_skills)
        if platform and platform in self.platform_disabled:
            active_disabled.update(self.platform_disabled[platform])

        if self.catalog is not None:
            return [entry.name for entry in self.visible()]
        names: list[str] = []
        for root in self.skill_dirs:
            if root.exists():
                names.extend(path.parent.name for path in sorted(root.glob("*/SKILL.md")))
        return [n for n in names if n not in active_disabled]

    def load_skill(self, name: str, platform: str | None = None) -> str | None:
        with skill_call("read", reason="direct") as metric:
            text = self._load_skill(name, platform)
            if text:
                ref = SkillRef(sha256(name.strip().encode()).hexdigest(), resource_id="main")
                metric.update(skills=(ref,), size_bytes=len(text.encode()))
            else:
                metric.update(status="unavailable", reason="missing_or_denied")
            return text

    def _load_skill(self, name: str, platform: str | None = None) -> str | None:
        """Return one active skill's full instructions, respecting runtime filters."""
        if self.catalog is not None:
            return self.catalog.load(self, name)
        normalized = name.strip()
        if normalized in (".", "..") or Path(normalized).name != normalized:
            return None
        if not normalized:
            return None

        active_disabled = set(self.disabled_skills)
        if platform and platform in self.platform_disabled:
            active_disabled.update(self.platform_disabled[platform])
        if normalized in active_disabled:
            return None

        for root in self.skill_dirs:
            skill_file = root / normalized / "SKILL.md"
            if not skill_file.is_file():
                continue
            try:
                frontmatter, body = self._get_skill_content(skill_file)
            except Exception:
                continue
            if not self._matches_platform(frontmatter):
                return None
            if not self._matches_tool_requirements(frontmatter):
                return None
            return body.strip()
        return None
