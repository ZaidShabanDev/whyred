import pytest

from whyred.config import DEFAULT_MAX_TOTAL_TOKENS, DEFAULT_MODEL_IDS, SettingsError, load_settings


def test_defaults_to_bedrock_with_a_sonnet_class_model():
    settings = load_settings({})

    assert settings.provider == "bedrock"
    assert settings.model_id == DEFAULT_MODEL_IDS["bedrock"]
    assert "sonnet" in settings.model_id
    assert settings.aws_region is None


def test_reads_every_setting_from_the_environment():
    settings = load_settings(
        {
            "WHYRED_PROVIDER": " Bedrock ",
            "WHYRED_MODEL_ID": "us.anthropic.custom-model",
            "AWS_REGION": "eu-central-1",
            "WHYRED_MAX_TOOL_CALLS": "5",
            "WHYRED_MAX_LOG_BYTES": "1000",
            "WHYRED_TIMEOUT_SECONDS": "30",
            "WHYRED_MAX_TOTAL_TOKENS": "50000",
        }
    )

    assert settings.provider == "bedrock"
    assert settings.model_id == "us.anthropic.custom-model"
    assert settings.aws_region == "eu-central-1"
    assert (settings.max_tool_calls, settings.max_log_bytes, settings.timeout_seconds) == (5, 1000, 30)
    assert settings.max_total_tokens == 50000


def test_total_token_limit_has_a_default():
    assert load_settings({}).max_total_tokens == DEFAULT_MAX_TOTAL_TOKENS


def test_anthropic_uses_its_own_default_model():
    settings = load_settings({"WHYRED_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "test-key"})

    assert settings.provider == "anthropic"
    assert settings.model_id == DEFAULT_MODEL_IDS["anthropic"]


def test_anthropic_without_api_key_is_rejected():
    with pytest.raises(SettingsError, match="ANTHROPIC_API_KEY"):
        load_settings({"WHYRED_PROVIDER": "anthropic"})


def test_unknown_provider_is_rejected():
    with pytest.raises(SettingsError, match="WHYRED_PROVIDER"):
        load_settings({"WHYRED_PROVIDER": "openai"})


@pytest.mark.parametrize("value", ["0", "-3", "ten", "1.5"])
def test_limits_must_be_positive_whole_numbers(value):
    with pytest.raises(SettingsError, match="WHYRED_MAX_TOOL_CALLS"):
        load_settings({"WHYRED_MAX_TOOL_CALLS": value})


def test_api_key_is_hidden_from_repr():
    settings = load_settings({"WHYRED_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "test-key"})

    assert "test-key" not in repr(settings)
