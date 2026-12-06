import json
import os
from pathlib import Path

import pytest

SAMPLE_BUILD_INFO = {
    "pipeline": "Sample-CI",
    "build_number": "20261201.1",
    "reason": "manual",
    "source_branch": "refs/heads/main",
    "target_branch": None,
    "pull_request_id": None,
    "commit": None,
}


@pytest.fixture(autouse=True)
def isolated_aws(monkeypatch, tmp_path):
    """Unit tests never read the real AWS setup: no profile, no `aws login` session, no instance metadata."""
    for name in list(os.environ):
        if name.upper().startswith("AWS_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "missing_aws_config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "missing_aws_credentials"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture
def make_build_folder(tmp_path):
    """Write a small saved build (build.json and its logs) and return its folder; extra keys go into build.json."""

    def make(jobs: list[dict], logs: dict[str, str] | None = None, **extra_keys) -> Path:
        folder = tmp_path / "saved_build"
        folder.mkdir(exist_ok=True)
        for relative_path, text in (logs or {}).items():
            log_file = folder / relative_path
            log_file.parent.mkdir(parents=True, exist_ok=True)
            log_file.write_text(text, encoding="utf-8")
        build = {"build": dict(SAMPLE_BUILD_INFO), "jobs": jobs, **extra_keys}
        (folder / "build.json").write_text(json.dumps(build), encoding="utf-8")
        return folder

    return make
