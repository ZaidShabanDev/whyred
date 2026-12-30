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
DEFAULT_MAX_TOTAL_TOKENS = 1_000_000
DEFAULT_MAX_DOWNLOAD_BYTES = 20_000_000

AdoAuth = Literal["basic", "bearer"]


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


@dataclass(frozen=True)
class AdoSettings:
    """Where the Azure DevOps Server collection is and how to sign in to it."""

    collection_url: str
    project: str
    token: str = field(repr=False)
    auth: AdoAuth
    max_download_bytes: int


def load_ado_settings(environ: Mapping[str, str] | None = None) -> AdoSettings:
    """Read the Azure DevOps settings: WHYRED_ADO_* locally, only the pipeline's predefined variables in a pipeline.

    In a pipeline (TF_BUILD) WHYRED_ADO_* is ignored: someone queuing a build could set it as a variable and
    send System.AccessToken to their own server. Predefined system variables are read-only.
    A PAT (WHYRED_ADO_PAT) is sent as Basic auth; the pipeline's System.AccessToken as Bearer.
    """
    env = os.environ if environ is None else environ
    in_pipeline = _is_true(env, "TF_BUILD")

    def setting(own_name: str, predefined_name: str) -> str | None:
        if in_pipeline:
            return _text(env, predefined_name)
        return _text(env, own_name) or _text(env, predefined_name)

    collection_url = setting("WHYRED_ADO_COLLECTION_URL", "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI")
    if collection_url is None and in_pipeline:
        raise SettingsError("SYSTEM_TEAMFOUNDATIONCOLLECTIONURI is not set; whyred must run as a pipeline step")
    if collection_url is None:
        raise SettingsError("set WHYRED_ADO_COLLECTION_URL, e.g. http://tfs.example.local:8080/DefaultCollection")
    if not collection_url.lower().startswith(("http://", "https://")):
        raise SettingsError(f"WHYRED_ADO_COLLECTION_URL must start with http:// or https://, not {collection_url!r}")
    plain_http = collection_url.lower().startswith("http://")
    if plain_http and in_pipeline and not _is_true(env, "WHYRED_ALLOW_HTTP"):
        raise SettingsError(
            f"the server address {collection_url!r} uses plain HTTP, so the job token would be sent unencrypted. "
            "Use https://, or if the server is only reachable inside your network, set WHYRED_ALLOW_HTTP=true "
            "(the template's allowPlainHttp parameter)."
        )

    project = setting("WHYRED_ADO_PROJECT", "SYSTEM_TEAMPROJECT")
    if project is None and in_pipeline:
        raise SettingsError("SYSTEM_TEAMPROJECT is not set; whyred must run as a pipeline step")
    if project is None:
        raise SettingsError("set WHYRED_ADO_PROJECT to the project name, e.g. Sonic")

    pat = None if in_pipeline else _text(env, "WHYRED_ADO_PAT")
    job_token = _text(env, "SYSTEM_ACCESSTOKEN")
    if job_token is None and in_pipeline:
        raise SettingsError("map the job token in the step's env: SYSTEM_ACCESSTOKEN: $(System.AccessToken)")
    if pat is None and job_token is None:
        raise SettingsError(
            "set WHYRED_ADO_PAT (a PAT with Build: Read), or in a pipeline map SYSTEM_ACCESSTOKEN: $(System.AccessToken)"
        )

    return AdoSettings(
        collection_url=collection_url.rstrip("/"),
        project=project,
        token=pat or job_token,
        auth="basic" if pat else "bearer",
        max_download_bytes=_positive_int(env, "WHYRED_MAX_DOWNLOAD_BYTES", DEFAULT_MAX_DOWNLOAD_BYTES),
    )


def load_pipeline_build_id(environ: Mapping[str, str] | None = None) -> int:
    """The ID of the build this pipeline job belongs to, from the predefined variable Build.BuildId."""
    env = os.environ if environ is None else environ
    raw = _text(env, "BUILD_BUILDID")
    if raw is None:
        raise SettingsError("give --build-id, or run inside a pipeline, where BUILD_BUILDID is set")
    if not raw.isdigit() or int(raw) == 0:
        raise SettingsError(f"BUILD_BUILDID must be a build ID, not {raw!r}")
    return int(raw)


def _text(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name, "").strip()
    return value or None


def _is_true(env: Mapping[str, str], name: str) -> bool:
    return (_text(env, name) or "").lower() == "true"


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = _text(env, name)
    if raw is None:
        return default
    if not raw.isdigit() or int(raw) == 0:
        raise SettingsError(f"{name} must be a whole number above 0, not {raw!r}")
    return int(raw)
