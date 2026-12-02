import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from botocore.config import Config as BotocoreConfig
from strands import Agent
from strands.models import BedrockModel
from strands.models.model import Model

from whyred.config import Settings

MAX_OUTPUT_TOKENS = 4096
CHECK_PROMPT = "Reply with exactly this sentence and nothing else: whyred model check OK"


@dataclass(frozen=True)
class ModelCheck:
    reply: str
    seconds: float
    input_tokens: int
    output_tokens: int


def build_model(settings: Settings) -> Model:
    """Create the Strands model provider that `settings` asks for."""
    if settings.provider == "anthropic":
        # Optional extra (`whyred[anthropic]`), so it is imported only when chosen.
        from strands.models.anthropic import AnthropicModel

        return AnthropicModel(
            client_args={"api_key": settings.anthropic_api_key},
            model_id=settings.model_id,
            max_tokens=MAX_OUTPUT_TOKENS,
        )

    bedrock_options: dict[str, Any] = {
        "model_id": settings.model_id,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "boto_client_config": BotocoreConfig(
            retries={"max_attempts": 3, "mode": "standard"},
            connect_timeout=10,
            read_timeout=settings.timeout_seconds,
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
