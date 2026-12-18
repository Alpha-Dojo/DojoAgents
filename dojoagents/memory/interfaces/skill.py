"""Portable Skill asset, immutable package and binding contracts. No paths or host credentials."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
import re

OwnerKind = Literal["user", "harness", "organization", "system"]
TargetKind = Literal["user", "harness", "project", "organization", "system"]


@dataclass(frozen=True)
class SkillContext:
    """Construct only at a trusted host boundary. Never deserialize from model arguments."""

    tenant: str
    actor: str
    harness: str
    phase: str = "private"
    project: str = ""
    roles: tuple[str, ...] = ()
    organizations: tuple[str, ...] = ()

    def __post_init__(self):
        if not all(isinstance(v, str) and v.strip() for v in (self.tenant, self.actor, self.harness, self.phase)):
            raise ValueError("incomplete skill context")


@dataclass(frozen=True)
class SkillOwner:
    kind: OwnerKind
    id: str


@dataclass(frozen=True)
class SkillOrigin:
    kind: Literal["memory", "turn", "licensed", "knowledge"]
    id: str
    sha256: str
    session: str = ""
    purpose: str = "research"
    category: str = "method"


@dataclass(frozen=True)
class SkillResource:
    id: str
    text: str
    phases: tuple[str, ...] = ("private",)


@dataclass(frozen=True)
class SkillPackage:
    description: str
    instructions: str
    resources: tuple[SkillResource, ...] = ()
    required_tools: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class SkillAsset:
    skill_id: str
    tenant: str
    name: str
    owner: SkillOwner
    producer_harness: str
    project: str
    current_version: str | None = None
    generation: int = 0
    status: str = "active"


@dataclass(frozen=True)
class SkillVersion:
    skill_id: str
    version_id: str
    number: int
    parent: str | None
    content_hash: str
    author: str
    origins: tuple[SkillOrigin, ...]
    job_id: str
    status: str
    created_at: float
    evaluation: str
    reviewer: str = ""
    reviewed_at: float | None = None


@dataclass(frozen=True)
class SkillReview:
    content_hash: str
    approved: bool
    reason: str
    replay_ref: str = ""
    benchmark_ref: str = ""
    guardian_ref: str = ""


@dataclass(frozen=True)
class SkillBinding:
    target_type: TargetKind
    target_id: str
    harness: str
    phases: tuple[str, ...]
    version_id: str | None = None
    expires_at: float | None = None


@dataclass(frozen=True)
class SkillGrant:
    binding_id: str
    skill_id: str
    binding: SkillBinding
    enabled: bool


@dataclass(frozen=True)
class SkillSelection:
    skill_id: str
    version_id: str
    content_hash: str
    binding_id: str
    name: str
    description: str
    origins: tuple[SkillOrigin, ...]
    resource_ids: tuple[str, ...]
    required_tools: tuple[str, ...]
    producer_harness: str


@dataclass(frozen=True)
class SkillJob:
    operation: str
    owner: SkillOwner
    name: str
    origins: tuple[SkillOrigin, ...]
    skill_id: str | None = None
    parent: str | None = None
    generation: int = 0
    automatic: bool = False


def validate_package(package: SkillPackage):
    """Instruction-only packages. Resource identifiers never become filesystem paths."""
    if not isinstance(package, SkillPackage) or len(package.resources) > 32:
        raise ValueError("invalid package")

    def text(value, limit):
        if not isinstance(value, str) or not value.strip() or len(value.encode()) > limit or "\x00" in value:
            raise ValueError("invalid skill text")

    text(package.description, 1024)
    text(package.instructions, 65536)
    if "\n" in package.description or "\r" in package.description:
        raise ValueError("description must be a single line")
    names = {"main"}
    for resource in package.resources:
        if not re.fullmatch("[a-z0-9][a-z0-9_-]{0,63}", resource.id) or resource.id in names or not resource.phases:
            raise ValueError("invalid resource")
        names.add(resource.id)
        text(resource.text, 65536)
        for phase in resource.phases:
            text(phase, 64)
    for item in (*package.required_tools, *package.roles):
        text(item, 128)
