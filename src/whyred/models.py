import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from botocore.config import Config as BotocoreConfig
from strands import Agent
from strands.models import BedrockModel, CacheConfig
from strands.models.model import Model

from whyred.config import Settings

MAX_OUTPUT_TOKENS = 4096
# Per model call. The deadline cannot abort a call that has no response yet, so this bounds the overrun.
MODEL_READ_TIMEOUT_SECONDS = 60
MODEL_TOTAL_ATTEMPTS = 2
CHECK_PROMPT = "Reply with exactly this sentence and nothing else: whyred model check OK"


@dataclass(frozen=True)
class ModelCheck:
    reply: str
    seconds: float
    input_tokens: int
    output_tokens: int


def build_model(settings: Settings) -> Model:
    """Create the Strands model provider that `settings` asks for.

    Prompt caching is on: each turn resends the whole conversation, and cached input costs much less.
    """
    read_timeout = min(MODEL_READ_TIMEOUT_SECONDS, settings.timeout_seconds)
    # "auto" turns caching on only for models that support it, such as Claude; others run uncached.
    cache_config = CacheConfig(strategy="auto")
    if settings.provider == "anthropic":
        # Optional extra (`whyred[anthropic]`), so it is imported only when chosen.
        from strands.models.anthropic import AnthropicModel

        return AnthropicModel(
            client_args={
                "api_key": settings.anthropic_api_key,
                "timeout": read_timeout,
                "max_retries": MODEL_TOTAL_ATTEMPTS - 1,
            },
            model_id=settings.model_id,
            max_tokens=MAX_OUTPUT_TOKENS,
            cache_config=cache_config,
        )

    bedrock_options: dict[str, Any] = {
        "model_id": settings.model_id,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "cache_config": cache_config,
        "boto_client_config": BotocoreConfig(
            retries={"total_max_attempts": MODEL_TOTAL_ATTEMPTS, "mode": "standard"},
            connect_timeout=10,
            read_timeout=read_timeout,
        ),
    }
    if settings.aws_region:
        bedrock_options["region_name"] = settings.aws_region
    return BedrockModel(**bedrock_options)


def check_model(settings: Settings, create_agent: Callable[..., Any] = Agent) -> ModelCheck:
    """Send one short prompt to the configured model and report the reply, time and tokens."""
    agent = create_agent(model=build_model(settings), callback_handler=None)

    started = time.perf_counter()
    result = agent(CHECK_PROMPT)
    seconds = time.perf_counter() - started

    usage = result.metrics.accumulated_usage
    return ModelCheck(
        reply=str(result).strip(),
        seconds=seconds,
        input_tokens=usage.get("inputTokens", 0),
        output_tokens=usage.get("outputTokens", 0),
    )
