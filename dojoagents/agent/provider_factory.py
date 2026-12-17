"""Construct the chat adapter for a resolved provider configuration."""

from dojoagents.agent.gemini_provider import GeminiNativeProvider
from dojoagents.agent.providers import LLMProvider, OpenAICompatibleProvider
from dojoagents.config.models import LLMProviderConfig


def build_llm_provider(name: str | None, config: LLMProviderConfig) -> LLMProvider:
    if name == "gemini":
        return GeminiNativeProvider(
            api_key=config.api_key,
            api_key_env=config.api_key_env,
            base_url=config.base_url,
            extra_headers=config.extra_headers,
            options=config.options,
        )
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
