import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

Provider = Literal["bedrock", "anthropic"]

DEFAULT_MODEL_IDS: dict[str, str] = {
    "bedrock": "global.anthropic.claude-sonnet-5-5",
    "anthropic": "claude-sonnet-5-5",
}
DEFAULT_MAX_TOOL_CALLS = 20
DEFAULT_MAX_LOG_BYTES = 200_000
DEFAULT_TIMEOUT_SECONDS = 180
DEFAULT_MAX_TOTAL_TOKENS = 300_000


class SettingsError(ValueError):
    """A setting is missing or has a value whyred cannot use."""


@dataclass(frozen=True)
class Settings:
    provider: Provider
    model_id: str
    aws_region: str | None
    anthropic_api_key: str | None = field(repr=False)
    max_tool_calls: int
    max_log_bytes: int
    timeout_seconds: int
    max_total_tokens: int


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Read whyred's settings from environment variables (see .env.example)."""
    env = os.environ if environ is None else environ

    provider = _text(env, "WHYRED_PROVIDER") or "bedrock"
    provider = provider.lower()
    if provider not in DEFAULT_MODEL_IDS:
        raise SettingsError(f"WHYRED_PROVIDER must be 'bedrock' or 'anthropic', not {provider!r}")

    api_key = _text(env, "ANTHROPIC_API_KEY")
    if provider == "anthropic" and api_key is None:
        raise SettingsError("ANTHROPIC_API_KEY is required when WHYRED_PROVIDER=anthropic")

    return Settings(
        provider=provider,
        model_id=_text(env, "WHYRED_MODEL_ID") or DEFAULT_MODEL_IDS[provider],
        aws_region=_text(env, "AWS_REGION"),
        anthropic_api_key=api_key,
        max_tool_calls=_positive_int(env, "WHYRED_MAX_TOOL_CALLS", DEFAULT_MAX_TOOL_CALLS),
        max_log_bytes=_positive_int(env, "WHYRED_MAX_LOG_BYTES", DEFAULT_MAX_LOG_BYTES),
        timeout_seconds=_positive_int(env, "WHYRED_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
        max_total_tokens=_positive_int(env, "WHYRED_MAX_TOTAL_TOKENS", DEFAULT_MAX_TOTAL_TOKENS),
    )


def _text(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name, "").strip()
    return value or None


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = _text(env, name)
    if raw is None:
        return default
    if not raw.isdigit() or int(raw) == 0:
        raise SettingsError(f"{name} must be a whole number above 0, not {raw!r}")
    return int(raw)
