"""FinancialHarness memory provider selection."""

import re
from pathlib import Path
from dojoagents.memory.interfaces import Candidate, Source, ExtractionModel
from .extraction import PREFERENCES, extract_preferences

from dojoagents.harnesses.built_in.financial.memory.skill_summary import SkillSummaryMemoryProvider


def create_skill_summary_provider(generated_skill_dir: str | Path) -> SkillSummaryMemoryProvider:
    return SkillSummaryMemoryProvider(generated_skill_dir)


__all__ = ["FinancialMemoryProvider", "PreferencePolicy", "create_skill_summary_provider"]


class PreferencePolicy:
    def extract(self, source: Source, text: str) -> tuple[Candidate, ...]:
        if source.kind != "user" or source.purpose != "presentation" or source.stage != "private":
            return ()
        match = re.fullmatch(r"(?:preference: ?|偏好[：:] ?)(concise|detailed|简洁|详细)", text.strip())
        return (Candidate("verbosity", match[1]),) if match else ()


class FinancialMemoryProvider(PreferencePolicy):
    """Private presentation policy. A question or inferred position cannot become a preference."""

    def __init__(self, model: ExtractionModel | None = None):
        self.model = model

    def with_model(self, model):
        return type(self)(model)

    async def observe(self, evidence):
        if not evidence.source.is_private_user(evidence.scope.owner) or evidence.source.purpose != "presentation":
            return ()
        explicit = self.extract(evidence.source, evidence.message)
        if explicit or self.model is None:
            return explicit
        return await extract_preferences(self.model, evidence.message)

    async def consolidate(self, observation, previous):
        if observation["category"] != "preference" or observation["value"] not in PREFERENCES.get(observation["key"], ()):
            return None
        if previous and previous["known"] > observation["known"]:
            return None
        if previous and previous["known"] == observation["known"] and previous["value"] != observation["value"]:
            return dict(observation, status="mixed", dependencies=[*observation["dependencies"], *previous["dependencies"]])
        return dict(observation, status="active", verified_at=observation["known"])

    async def project(self, context, items):
        if context.phase != "private" or context.purpose != "presentation":
            return ()
        return tuple(item.id for item in items if item.kind == "preference" and item.value in PREFERENCES.get(item.key, ()))

    def presentation_hint(self, key, value):
        # Only these constants become instructions. Source quotes stay out of L3.
        if value not in PREFERENCES.get(key, ()):
            return ""
        return {
            "zh": "Reply in Chinese.",
            "en": "Reply in English.",
            "conclusion_first": "Give the conclusion in the very first sentence, before calculations or explanation.",
            "evidence_first": "Show the evidence before the conclusion.",
            "table": "For comparisons, put the details in a Markdown table with one row per option.",
            "bullets": "For comparisons, use a Markdown bullet list with one '- ' line per option, not a table.",
            "prose": "Use paragraphs for comparison details.",
            "简洁": "Be concise.",
            "concise": "Be concise.",
            "详细": "Explain in detail.",
            "detailed": "Explain in detail.",
        }[value]

    def correct(self, current, value):
        if current["category"] != "preference" or value not in PREFERENCES.get(current["key"], ()):
            raise ValueError("unsupported presentation preference")
        return value
