"""Construct the chat adapter for a resolved provider configuration."""

from dojoagents.agent.gemini_provider import GeminiNativeProvider
from dojoagents.agent.providers import LLMProvider, OpenAICompatibleProvider
from dojoagents.config.models import LLMProviderConfig


def _build_bedrock(config: LLMProviderConfig) -> LLMProvider:
    from dojoagents.agent.bedrock_provider import BedrockNativeProvider

    return BedrockNativeProvider(config)


def _build_gemini(config: LLMProviderConfig) -> LLMProvider:
    return GeminiNativeProvider(
        api_key=config.api_key,
        api_key_env=config.api_key_env,
        base_url=config.base_url,
        extra_headers=config.extra_headers,
        options=config.options,
    )


_NATIVE_BUILDERS = {"bedrock": _build_bedrock, "gemini": _build_gemini}


def build_llm_provider(name: str | None, config: LLMProviderConfig) -> LLMProvider:
    builder = _NATIVE_BUILDERS.get(name or "")
    if builder is not None:
        return builder(config)
    provider = OpenAICompatibleProvider(
        api_key=config.api_key,
        base_url=config.base_url,
        author=config.author,
        max_retries=config.max_retries,
        connect_timeout=config.connect_timeout,
        extra_headers=config.extra_headers,
    )
    provider.name = name or "openai"
    return provider
