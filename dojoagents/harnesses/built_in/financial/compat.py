"""Compatibility adapter for the pre-Harness synchronous Runtime facade.

All financial behavior needed by ``Runtime.from_config_store`` lives here so
the generic AgentLoop does not import financial prompt or policy modules.
"""

from __future__ import annotations

from typing import Any

from dojoagents.agent.models import ChatRequest
from dojoagents.agent.multimodal import openai_content_has_images
from dojoagents.agent.guardrails import ToolGuardrailAction, ToolGuardrailDecision
from dojoagents.agent.temporal_context import build_temporal_context_block

from .context import FinancialRequestContextCodec
from .policies.legacy_harness import FinancialHarnessLoopState
from .policies.legacy_completion import apply_turn_completion_after_model
from .policies.legacy_completion_hook import TurnCompletionHook
from .policies.portfolio_tool_repair import merge_remove_holding_tool_calls
from .policies.sector_context import (
    record_sector_search_in_invocation,
    repair_sector_tool_arguments,
)
from .policies.turn_intent import build_turn_intent_anchor_async
from .policies.visualization_rules import (
    build_viz_policy_catalog,
    build_viz_policy_turn_anchor,
)
from .prompts.canvas_protocol import DASHBOARD_VIZ_PROTOCOL
from .prompts.dashboard_protocol import DASHBOARD_TOOL_PROTOCOL


class FinancialLegacyBehavior:
    """Own the financial-only branches still needed by the sync facade."""

    state_factory = FinancialHarnessLoopState

    def __init__(
        self,
        context_codec: FinancialRequestContextCodec | None = None,
    ) -> None:
        self.context_codec = context_codec or FinancialRequestContextCodec()

    @staticmethod
    def create_hook() -> TurnCompletionHook:
        return TurnCompletionHook()

    async def build_prompt_blocks(self, loop: Any, request: ChatRequest, model_id: str) -> list[str]:
        from dojoagents.tasks.run_context import (
            PACK_DASHBOARD_PROTOCOL,
            PACK_DASHBOARD_VIZ,
            PACK_TASK_BODY,
            RunContext,
        )

        ctx = RunContext.resolve(request, task_manager=getattr(loop, "task_manager", None))
        blocks = [
            "You are DojoAgents, a full-market finance analysis agent.",
            build_temporal_context_block(request.metadata),
            loop.skill_manager.prompt_block(platform=request.channel),
            loop.memory_manager.build_system_prompt(),
            await loop.memory_manager.prefetch_all(
                request.message,
                session_id=request.session_id,
            ),
        ]
        financial_context = self.context_codec.decode(request)
        if financial_context is not None:
            blocks.append(financial_context.prompt_block())
            blocks.append(loop.extension_registry.prompt_context(financial_context))
        if ctx.has_prompt_pack(PACK_DASHBOARD_PROTOCOL) or ctx.has_prompt_pack(PACK_DASHBOARD_VIZ):
            locale = str(request.metadata.get("locale") or "en")
            if ctx.has_prompt_pack(PACK_DASHBOARD_VIZ):
                blocks.append(DASHBOARD_VIZ_PROTOCOL)
                blocks.append(build_viz_policy_catalog(locale))
                anchor = build_viz_policy_turn_anchor(request, locale)
                if anchor:
                    blocks.append(anchor)
            if ctx.has_prompt_pack(PACK_DASHBOARD_PROTOCOL):
                blocks.append(DASHBOARD_TOOL_PROTOCOL)
        if ctx.has_prompt_pack(PACK_TASK_BODY):
            task_block = request.metadata.get("active_task_prompt")
            if not isinstance(task_block, str) or not task_block.strip():
                task_manager = getattr(loop, "task_manager", None)
                task_block = task_manager.build_injection_block(request) if task_manager is not None else ""
            if task_block:
                blocks.append(task_block)
        turn_anchor, _ = await build_turn_intent_anchor_async(
            request,
            loop.usage_llm_provider,
            model=model_id,
        )
        if turn_anchor:
            blocks.append(turn_anchor)
        return blocks

    def transform_model_result(self, llm_result: Any, invocation_state: dict[str, Any]) -> None:
        request = invocation_state.get("_dojo_request")
        if isinstance(request, ChatRequest) and request.channel == "dashboard":
            llm_result.tool_calls = merge_remove_holding_tool_calls(list(llm_result.tool_calls))
            apply_turn_completion_after_model(llm_result, invocation_state)

    def repair_tool_arguments(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        invocation_state: dict[str, Any],
    ) -> dict[str, Any]:
        return repair_sector_tool_arguments(tool_name, arguments, invocation_state)

    def record_tool_result(self, invocation_state: dict[str, Any], result: Any) -> None:
        record_sector_search_in_invocation(invocation_state, result)

    async def authorize_tool(
        self,
        loop: Any,
        request: ChatRequest,
        tool_name: str,
        arguments: dict[str, Any],
        model_id: str,
    ) -> ToolGuardrailDecision | None:
        from .policies.execute_code_guardrails import (
            EXECUTE_CODE_TOOL_NAMES,
            classify_execute_code,
            execute_code_guardrail_from_classification,
        )

        if tool_name not in EXECUTE_CODE_TOOL_NAMES:
            return None
        content = request.runtime_content if request.runtime_content is not None else request.metadata.get("user_content")
        classification = await classify_execute_code(
            str(arguments.get("code") or ""),
            request.message,
            loop.usage_llm_provider,
            model=model_id,
            request_metadata=request.metadata,
            image_turn=openai_content_has_images(content),
        )
        blocked, message, code = execute_code_guardrail_from_classification(
            tool_name,
            classification,
        )
        if not blocked:
            return None
        return ToolGuardrailDecision(
            action=ToolGuardrailAction.BLOCK,
            code=code,
            message=message,
            tool_name=tool_name,
        )


__all__ = ["FinancialLegacyBehavior"]
