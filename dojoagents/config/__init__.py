"""Configuration loading and models."""

from dojoagents.config.bedrock import DEFAULTS as BEDROCK_DEFAULTS
from dojoagents.config.models import ProviderDefaults

_DEFAULT = ProviderDefaults()
_PROVIDER_DEFAULTS = {"bedrock": BEDROCK_DEFAULTS}


def get_provider_defaults(name: str) -> ProviderDefaults:
    return _PROVIDER_DEFAULTS.get(name, _DEFAULT)
