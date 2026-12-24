"""Configuration loading and models."""

from dojoagents.config.bedrock import DEFAULTS as BEDROCK_DEFAULTS
from dojoagents.config.models import ProviderDefaults

_DEFAULT = ProviderDefaults()
SEARCH_PROVIDERS = frozenset({"bedrock_search", "gemini_search"})
_PROVIDER_DEFAULTS = {
    "bedrock": BEDROCK_DEFAULTS,
    "bedrock_search": BEDROCK_DEFAULTS,
    "gemini_search": ProviderDefaults(max_retries=0, strict_selection=True),
}


def get_provider_defaults(name: str) -> ProviderDefaults:
    return _PROVIDER_DEFAULTS.get(name, _DEFAULT)
