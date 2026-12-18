"""Trusted evidence loading and Harness-owned generation, evaluation and selection."""

from typing import Protocol, runtime_checkable

from .contracts import ExtractionModel
from .skill import SkillContext, SkillJob, SkillOrigin, SkillPackage, SkillSelection


@runtime_checkable
class SkillEvidenceReader(Protocol):

    async def read_evidence(self, context: SkillContext, origin: SkillOrigin) -> str:
        """Reauthorize this exact revision, including disclosure to the model. Reject revoked or holdout input."""
        ...


@runtime_checkable
class HarnessSkillProvider(Protocol):
    async def generate(self, job: SkillJob, evidence: tuple[str, ...], model: ExtractionModel) -> SkillPackage: ...
    async def update(self, job: SkillJob, previous: SkillPackage, evidence: tuple[str, ...], model: ExtractionModel) -> SkillPackage: ...

    async def evaluate(self, package: SkillPackage, evidence: tuple[str, ...]) -> str:
        """Return an evaluation summary or raise to reject. This never publishes."""
        ...

    async def select(self, context: SkillContext, available: tuple[SkillSelection, ...]) -> tuple[str, ...]:
        """Return a subset of authorized version IDs."""
        ...


@runtime_checkable
class SkillDraftPlanner(Protocol):
    def suggest(self, context: SkillContext, observations: tuple[tuple[SkillOrigin, str, str], ...]) -> SkillJob | None:
        """Choose from authorized repeated L2 preferences. No model call."""
        ...
