"""Shared Bedrock configuration checks. Never echo caller-supplied credentials or URLs."""

import re

from dojoagents.config.models import ProviderDefaults

CONVERSE_MAX_IMAGE_BYTES = 3_932_160  # 3.75 MiB
CONVERSE_MAX_IMAGES = 20

DEFAULTS = ProviderDefaults(max_retries=0, strict_selection=True, local_context_window=128000)


def bedrock_input_modalities(modalities: tuple[str, ...]) -> tuple[str, ...]:
    """Capabilities come from the selected model binding, independent of the window size."""
    return ("text", "image") if "image" in modalities else ("text",)


REGION = "us-east-1"
ENDPOINT = f"https://bedrock-runtime.{REGION}.amazonaws.com"


# Standard commercial Runtime endpoints. Keep the picker and the outbound allowlist together.
# https://docs.aws.amazon.com/general/latest/gr/bedrock.html
REGIONS = (
    REGION,
    "us-east-2",
    "us-west-2",
    "ap-northeast-1",
    "ap-northeast-2",
    "ap-northeast-3",
    "ap-south-1",
    "ap-south-2",
    "ap-southeast-1",
    "ap-southeast-2",
    "ca-central-1",
    "eu-central-1",
    "eu-central-2",
    "eu-north-1",
    "eu-south-1",
    "eu-south-2",
    "eu-west-1",
    "eu-west-2",
    "eu-west-3",
    "sa-east-1",
)


def bedrock_location(url: str | None = None, region: str | None = None) -> tuple[str, str]:
    """Use the legacy URL when region is absent. Never trust an arbitrary target."""
    if not isinstance(url, (str, type(None))) or not isinstance(region, (str, type(None))):
        raise ValueError("Invalid Bedrock Runtime endpoint or region")
    if url:
        match = re.fullmatch(r"https://bedrock-runtime\.([a-z0-9-]+)\.amazonaws\.com/?", url)
        if not match or (region and region != match[1]):
            raise ValueError("Bedrock Runtime endpoint is invalid or conflicts with region")
        region = match[1]
    region = region or REGION
    if region not in REGIONS:
        raise ValueError("Unsupported Bedrock Runtime region")
    return region, f"https://bedrock-runtime.{region}.amazonaws.com"


def validate_bedrock_endpoint(url: str | None) -> str:
    return bedrock_location(url)[1]


def validate_bedrock_key(key: str | None) -> None:
    if not isinstance(key, str) or not key or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("Bedrock requires a raw API key without the Bearer prefix")


def validate_bedrock_model(model: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*(?::[0-9]+)?", model):
        raise ValueError("Expected a Bedrock model or inference profile ID")


SEARCH_REGIONS = ("us-east-1", "us-east-2", "us-west-2")


def search_location(config):
    regions = config.options.get("model_regions", {})
    if not isinstance(regions, dict):
        raise ValueError("Invalid Bedrock model region mapping")
    if config.model in regions:
        location = bedrock_location(region=regions[config.model])
    else:
        location = bedrock_location(config.base_url, config.options.get("region"))
    if location[0] not in SEARCH_REGIONS:
        raise ValueError("Unsupported Bedrock search region")
    return location


def validate_search_profile(model: str) -> None:
    """Validate Runtime profile syntax only. Model availability is determined by AWS."""
    if not isinstance(model, str) or not re.fullmatch(r"(?:us|global)\.[a-z0-9][a-z0-9-]*\.[A-Za-z0-9][A-Za-z0-9._-]*(?::[0-9]+)?", model):
        raise ValueError("Expected a Bedrock search profile: us.<provider>.<model> or global.<provider>.<model>")
