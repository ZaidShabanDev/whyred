import pytest

from whyred.config import (
    DEFAULT_MAX_DOWNLOAD_BYTES,
    DEFAULT_MAX_TOTAL_TOKENS,
    DEFAULT_MODEL_IDS,
    SettingsError,
    load_ado_settings,
    load_settings,
)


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


# ---------- Azure DevOps ----------

LOCAL_ADO = {
    "WHYRED_ADO_COLLECTION_URL": "http://ado.example:8080/INCUBECollection/",
    "WHYRED_ADO_PROJECT": "Sonic",
    "WHYRED_ADO_PAT": "pat-123",
}
PIPELINE_ADO = {
    "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI": "http://ado.example:8080/INCUBECollection/",
    "SYSTEM_TEAMPROJECT": "Sonic",
    "SYSTEM_ACCESSTOKEN": "job-token",
}


def test_local_ado_settings_use_the_pat_as_basic_auth():
    settings = load_ado_settings(LOCAL_ADO)

    assert settings.collection_url == "http://ado.example:8080/INCUBECollection"
    assert (settings.project, settings.token, settings.auth) == ("Sonic", "pat-123", "basic")
    assert settings.max_download_bytes == DEFAULT_MAX_DOWNLOAD_BYTES


def test_in_a_pipeline_the_predefined_variables_and_job_token_are_used():
    settings = load_ado_settings(PIPELINE_ADO)

    assert settings.collection_url == "http://ado.example:8080/INCUBECollection"
    assert (settings.project, settings.token, settings.auth) == ("Sonic", "job-token", "bearer")


def test_outside_a_pipeline_whyred_settings_win_over_the_pipeline_variables():
    settings = load_ado_settings({**PIPELINE_ADO, **LOCAL_ADO, "WHYRED_ADO_PROJECT": "Other"})

    assert (settings.project, settings.token, settings.auth) == ("Other", "pat-123", "basic")


def test_inside_a_pipeline_whyred_ado_settings_are_ignored():
    queued_variables = {
        "WHYRED_ADO_COLLECTION_URL": "https://attacker.example/Collection",
        "WHYRED_ADO_PROJECT": "Other",
        "WHYRED_ADO_PAT": "pat-123",
    }

    settings = load_ado_settings({**PIPELINE_ADO, **queued_variables, "TF_BUILD": "True", "WHYRED_ALLOW_HTTP": "true"})

    assert settings.collection_url == "http://ado.example:8080/INCUBECollection"
    assert (settings.project, settings.token, settings.auth) == ("Sonic", "job-token", "bearer")


@pytest.mark.parametrize(
    "missing, message",
    [
        ("SYSTEM_TEAMFOUNDATIONCOLLECTIONURI", "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI is not set"),
        ("SYSTEM_TEAMPROJECT", "SYSTEM_TEAMPROJECT is not set"),
        ("SYSTEM_ACCESSTOKEN", r"SYSTEM_ACCESSTOKEN: \$\(System.AccessToken\)"),
    ],
)
def test_inside_a_pipeline_whyred_settings_do_not_fill_a_missing_variable(missing, message):
    environment = {name: value for name, value in PIPELINE_ADO.items() if name != missing}

    with pytest.raises(SettingsError, match=message):
        load_ado_settings({**environment, **LOCAL_ADO, "TF_BUILD": "True", "WHYRED_ALLOW_HTTP": "true"})


@pytest.mark.parametrize(
    "missing, message",
    [
        ("WHYRED_ADO_COLLECTION_URL", "WHYRED_ADO_COLLECTION_URL"),
        ("WHYRED_ADO_PROJECT", "WHYRED_ADO_PROJECT"),
        ("WHYRED_ADO_PAT", "WHYRED_ADO_PAT"),
    ],
)
def test_missing_ado_settings_are_named(missing, message):
    environment = {name: value for name, value in LOCAL_ADO.items() if name != missing}

    with pytest.raises(SettingsError, match=message):
        load_ado_settings(environment)


def test_the_collection_url_must_be_a_web_address():
    with pytest.raises(SettingsError, match="must start with http"):
        load_ado_settings({**LOCAL_ADO, "WHYRED_ADO_COLLECTION_URL": "ado.example/INCUBECollection"})


def test_a_pipeline_refuses_a_plain_http_server():
    with pytest.raises(SettingsError, match="plain HTTP.*WHYRED_ALLOW_HTTP=true"):
        load_ado_settings({**PIPELINE_ADO, "TF_BUILD": "True"})


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"WHYRED_ALLOW_HTTP": "true"}, id="allowed on purpose"),
        pytest.param({"SYSTEM_TEAMFOUNDATIONCOLLECTIONURI": "https://ado.example/INCUBECollection"}, id="https"),
    ],
)
def test_a_pipeline_accepts_https_or_an_allowed_http_server(changes):
    settings = load_ado_settings({**PIPELINE_ADO, "TF_BUILD": "True", **changes})

    assert settings.auth == "bearer"


def test_local_runs_may_use_a_plain_http_server():
    assert load_ado_settings(LOCAL_ADO).collection_url.startswith("http://")


def test_download_limit_must_be_a_positive_whole_number():
    assert load_ado_settings({**LOCAL_ADO, "WHYRED_MAX_DOWNLOAD_BYTES": "5000"}).max_download_bytes == 5000
    with pytest.raises(SettingsError, match="WHYRED_MAX_DOWNLOAD_BYTES"):
        load_ado_settings({**LOCAL_ADO, "WHYRED_MAX_DOWNLOAD_BYTES": "0"})


def test_ado_token_is_hidden_from_repr():
    assert "pat-123" not in repr(load_ado_settings(LOCAL_ADO))
