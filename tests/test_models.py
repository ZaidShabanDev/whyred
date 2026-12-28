from types import SimpleNamespace

import pytest
from strands.models import BedrockModel, CacheConfig

from whyred.config import DEFAULT_MODEL_IDS, load_settings
from whyred.models import (
    CHECK_PROMPT,
    MODEL_READ_TIMEOUT_SECONDS,
    MODEL_TOTAL_ATTEMPTS,
    build_model,
    check_model,
)


class FakeResult:
    """Looks like strands' AgentResult for what check_model reads: str() and metrics."""

    def __init__(self, text: str, usage: dict):
        self.text = text
        self.metrics = SimpleNamespace(accumulated_usage=usage)

    def __str__(self) -> str:
        return self.text


class FakeAgent:
    """Stands in for strands.Agent: records how it was built and called, never calls a model."""

    def __init__(self, **options):
        self.options = options
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> FakeResult:
        self.prompts.append(prompt)
        return FakeResult("  whyred model check OK\n", {"inputTokens": 21, "outputTokens": 9, "totalTokens": 30})


def test_bedrock_model_gets_the_configured_model_id():
    model = build_model(load_settings({"AWS_REGION": "eu-central-1"}))

    assert isinstance(model, BedrockModel)
    assert model.get_config()["model_id"] == DEFAULT_MODEL_IDS["bedrock"]


def test_bedrock_model_caches_the_prompt():
    cache_config = build_model(load_settings({"AWS_REGION": "eu-central-1"})).get_config()["cache_config"]

    assert isinstance(cache_config, CacheConfig)
    assert cache_config.strategy == "auto"


def test_bedrock_calls_have_a_short_read_timeout_and_one_retry():
    config = build_model(load_settings({"AWS_REGION": "eu-central-1"})).client.meta.config

    assert config.read_timeout == MODEL_READ_TIMEOUT_SECONDS
    assert config.retries["total_max_attempts"] == MODEL_TOTAL_ATTEMPTS


def test_bedrock_read_timeout_never_exceeds_the_whole_time_limit():
    model = build_model(load_settings({"AWS_REGION": "eu-central-1", "WHYRED_TIMEOUT_SECONDS": "20"}))

    assert model.client.meta.config.read_timeout == 20


def test_anthropic_model_is_built_when_chosen():
    anthropic_module = pytest.importorskip("strands.models.anthropic", reason="needs the whyred[anthropic] extra")

    model = build_model(load_settings({"WHYRED_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "test-key"}))

    assert isinstance(model, anthropic_module.AnthropicModel)
    assert model.get_config()["model_id"] == DEFAULT_MODEL_IDS["anthropic"]
    assert model.client.timeout == MODEL_READ_TIMEOUT_SECONDS
    assert model.client.max_retries == MODEL_TOTAL_ATTEMPTS - 1
    assert model.get_config()["cache_config"].strategy == "auto"


def test_check_model_reports_reply_time_and_tokens():
    agents: list[FakeAgent] = []

    def create_agent(**options) -> FakeAgent:
        agents.append(FakeAgent(**options))
        return agents[-1]

    check = check_model(load_settings({"AWS_REGION": "eu-central-1"}), create_agent=create_agent)

    assert check.reply == "whyred model check OK"
    assert (check.input_tokens, check.output_tokens) == (21, 9)
    assert check.seconds >= 0
    assert agents[0].prompts == [CHECK_PROMPT]
    assert agents[0].options["callback_handler"] is None
    assert isinstance(agents[0].options["model"], BedrockModel)
