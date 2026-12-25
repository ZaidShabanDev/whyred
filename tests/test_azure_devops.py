import base64
import json
import re
import ssl
from pathlib import Path

import httpx
import pytest
import truststore

from whyred.build import load_build_folder
from whyred.cli import main, run_fetch
from whyred.config import AdoSettings
from whyred.platforms.azure_devops import (
    API_VERSION,
    LOG_SKIPPED_MESSAGE,
    AzureDevOpsClient,
    AzureDevOpsError,
    AzureDevOpsPlatform,
    system_trust,
)

API_DIR = Path(__file__).parent / "fixtures" / "azure_devops_api" / "build_812"
COLLECTION = "http://ado.example:8080/INCUBECollection"
API_PREFIX = "/INCUBECollection/Sonic/_apis/"
PAT = "pat-0123456789"
SECRET = "Fake-Ado-Secret1"


def settings(**changes) -> AdoSettings:
    values = {
        "collection_url": COLLECTION,
        "project": "Sonic",
        "token": PAT,
        "auth": "basic",
        "max_download_bytes": 20_000_000,
    }
    values.update(changes)
    return AdoSettings(**values)


class FakeAzureDevOps:
    """Answers like Azure DevOps Server for build 812 and records every request."""

    def __init__(self, prefix: str = API_PREFIX):
        self.prefix = prefix
        self.requests: list[httpx.Request] = []
        self.log_as_json = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == self.prefix + "build/builds/812":
            return httpx.Response(200, json=self._json("build.json"))
        if path == self.prefix + "build/builds/812/timeline":
            return httpx.Response(200, json=self._json("timeline.json"))
        log = re.fullmatch(re.escape(self.prefix) + r"build/builds/812/logs/(\d+)", path)
        if log and (API_DIR / "logs" / f"{log[1]}.log").is_file():
            text = (API_DIR / "logs" / f"{log[1]}.log").read_text(encoding="utf-8")
            if self.log_as_json:
                lines = text.splitlines()
                return httpx.Response(200, json={"count": len(lines), "value": lines})
            return httpx.Response(200, text=text)
        return httpx.Response(404, json={"message": f"not found: {path}"})

    def log_requests(self) -> list[str]:
        return [request.url.path.rsplit("/", 1)[-1] for request in self.requests if "/logs/" in request.url.path]

    @staticmethod
    def _json(name: str) -> dict:
        return json.loads((API_DIR / name).read_text(encoding="utf-8"))


def fetch(fake: FakeAzureDevOps | None = None, **setting_changes):
    fake = fake or FakeAzureDevOps()
    with AzureDevOpsPlatform.from_settings(settings(**setting_changes), httpx.MockTransport(fake)) as platform:
        build_data = platform.fetch_build(812)
        downloaded = platform.downloaded_bytes
    return build_data, fake, downloaded


def all_text(build_data) -> str:
    return json.dumps(build_data.data) + "".join(build_data.logs.values()) + "".join(build_data.extra_files.values())


def log_bytes(log_id: int) -> int:
    return len((API_DIR / "logs" / f"{log_id}.log").read_text(encoding="utf-8").encode("utf-8"))


# ---------- the build and its jobs ----------


def test_build_info_comes_from_the_build():
    record = fetch()[0].to_record()

    assert record.info.pipeline == "Sonic-CI"
    assert record.info.build_number == "20261215.3"
    assert record.info.reason == "pullRequest"
    assert record.info.source_branch == "refs/pull/57/merge"
    assert record.info.pull_request_id == 57
    assert record.info.commit == "9f1c2a7e5b3d4c6e8a0b1d2f3e4c5a6b7d8e9f01"


def test_a_branch_build_has_no_pull_request():
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/builds/812"):
            build = json.loads((API_DIR / "build.json").read_text(encoding="utf-8"))
            build.update(sourceBranch="refs/heads/develop", reason="individualCI")
            return httpx.Response(200, json=build)
        return fake(request)

    fake = FakeAzureDevOps()
    with AzureDevOpsPlatform.from_settings(settings(), httpx.MockTransport(answer)) as platform:
        info = platform.fetch_build(812).to_record().info

    assert (info.reason, info.pull_request_id) == ("individualCI", None)


def test_jobs_are_in_run_order_and_named_after_their_stage():
    record = fetch()[0].to_record()

    assert [(job.name, job.result) for job in record.jobs] == [
        ("Build - Compile", "failed"),
        ("Build - Lint", "succeededWithIssues"),
    ]


@pytest.mark.parametrize("job_name", ["Build", "build"])
def test_a_job_named_like_its_stage_is_not_named_twice(job_name):
    def answer(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/timeline"):
            return fake(request)
        timeline = json.loads((API_DIR / "timeline.json").read_text(encoding="utf-8"))
        for record in timeline["records"]:
            if record["id"] == "job-compile":
                record["name"] = job_name
        return httpx.Response(200, json=timeline)

    fake = FakeAzureDevOps()
    with AzureDevOpsPlatform.from_settings(settings(), httpx.MockTransport(answer)) as platform:
        jobs = platform.fetch_build(812).to_record().jobs

    assert [job.name for job in jobs] == [job_name, "Build - Lint"]


def test_records_still_running_are_left_out_so_whyreds_own_job_is_not_listed():
    names = [job.name for job in fetch()[0].to_record().jobs]

    assert not any("whyred" in name for name in names)


def test_tasks_are_in_order_with_results_and_issues():
    compile_job = fetch()[0].to_record().jobs[0]

    assert [(task.name, task.result) for task in compile_job.tasks] == [
        ("Initialize job", "succeeded"),
        ("Checkout Sonic@refs/pull/57/merge to s", "succeeded"),
        ("Build solution", "failed"),
        ("Run unit tests", "skipped"),
    ]
    build_task = compile_job.tasks[2]
    assert [issue.type for issue in build_task.issues] == ["error", "error"]
    assert "CS0246" in build_task.issues[0].message


def test_only_the_tasks_of_failed_jobs_get_their_logs():
    record = fetch()[0].to_record()
    compile_job, lint_job = record.jobs

    assert [task.log is not None for task in compile_job.tasks] == [True, True, True, False]
    assert lint_job.tasks[0].log is None
    assert "CA1822" in lint_job.tasks[0].issues[0].message


def test_log_lines_keep_their_numbers_and_times():
    record = fetch()[0].to_record()
    _, build_task = record.task_for_log(3)

    assert build_task.name == "Build solution"
    assert build_task.log.lines[3].number == 4
    assert "error CS0246" in build_task.log.lines[3].text
    assert build_task.log.lines[3].timestamp is not None


def test_a_log_sent_as_json_lines_is_read_too():
    fake = FakeAzureDevOps()
    fake.log_as_json = True

    _, build_task = fetch(fake)[0].to_record().task_for_log(3)

    assert "error CS0246" in build_task.log.lines[3].text


# ---------- secrets ----------


def test_no_secret_survives_in_the_record_or_the_saved_files(tmp_path):
    build_data = fetch()[0]
    build_data.save(tmp_path)

    assert SECRET not in all_text(build_data)
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert SECRET not in path.read_text(encoding="utf-8"), path
    assert "Password=[REDACTED" in build_data.logs["logs/5.log"]


def test_the_token_never_appears_in_saved_files(tmp_path):
    fetch()[0].save(tmp_path)

    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert PAT not in path.read_text(encoding="utf-8")


# ---------- the download limit ----------


def test_failed_tasks_are_downloaded_first():
    _, fake, downloaded = fetch()

    assert fake.log_requests() == ["5", "3", "4"]
    assert downloaded == log_bytes(5) + log_bytes(3) + log_bytes(4)


def test_a_log_over_the_limit_is_cut_and_the_rest_is_not_downloaded():
    limit = log_bytes(5) // 2

    build_data, fake, downloaded = fetch(max_download_bytes=limit)
    compile_job = build_data.to_record().jobs[0]
    build_task = compile_job.tasks[2]

    assert fake.log_requests() == ["5"]
    assert downloaded == limit
    assert "the download limit" in build_task.log.lines[-1].text
    assert compile_job.tasks[0].log is None
    assert compile_job.tasks[0].issues[-1].message == LOG_SKIPPED_MESSAGE.format(limit=limit)


# ---------- requests ----------


def test_every_request_is_a_get_with_api_version_7_0():
    _, fake, _ = fetch()

    assert fake.requests
    for request in fake.requests:
        assert request.method == "GET"
        assert request.url.params["api-version"] == API_VERSION == "7.0"
        assert request.url.path.startswith(API_PREFIX)


def test_a_pat_is_sent_as_basic_auth_with_an_empty_user_name():
    _, fake, _ = fetch()

    expected = "Basic " + base64.b64encode(f":{PAT}".encode()).decode()
    assert {request.headers["authorization"] for request in fake.requests} == {expected}


def test_the_pipeline_token_is_sent_as_bearer():
    _, fake, _ = fetch(auth="bearer", token="job-token")

    assert {request.headers["authorization"] for request in fake.requests} == {"Bearer job-token"}


def test_certificates_are_checked_against_the_os_store():
    assert isinstance(system_trust(), truststore.SSLContext)


def test_the_client_uses_the_os_certificate_store(monkeypatch):
    calls = []

    def recording_trust() -> ssl.SSLContext:
        calls.append(True)
        return ssl.create_default_context()

    monkeypatch.setattr("whyred.platforms.azure_devops.system_trust", recording_trust)

    AzureDevOpsClient(settings()).close()

    assert calls == [True]


def test_own_identity_comes_from_the_collections_connection_data():
    requests = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"authenticatedUser": {"id": "a1b2c3d4-0000-4000-8000-000000000001"}})

    with AzureDevOpsClient(settings(), httpx.MockTransport(answer)) as client:
        assert client.own_identity_id() == "a1b2c3d4-0000-4000-8000-000000000001"

    [request] = requests
    assert request.method == "GET"
    assert request.url.path == "/INCUBECollection/_apis/connectionData"
    assert "api-version" not in request.url.params


@pytest.mark.parametrize("answer", [{}, {"authenticatedUser": None}, {"authenticatedUser": {"id": ""}}, []])
def test_connection_data_without_an_identity_is_an_error(answer):
    with AzureDevOpsClient(settings(), httpx.MockTransport(lambda _: httpx.Response(200, json=answer))) as client:
        with pytest.raises(AzureDevOpsError, match="no authenticatedUser.id"):
            client.own_identity_id()


def test_a_project_name_with_spaces_is_encoded():
    fake = FakeAzureDevOps(prefix="/INCUBECollection/Classified Projects/_apis/")

    fetch(fake, project="Classified Projects")

    assert fake.requests[0].url.raw_path.startswith(b"/INCUBECollection/Classified%20Projects/_apis/")


def test_the_api_answers_are_saved_for_checking(tmp_path):
    fetch()[0].save(tmp_path)

    timeline = json.loads((tmp_path / "api" / "timeline.json").read_text(encoding="utf-8"))
    assert {record["type"] for record in timeline["records"]} == {"Stage", "Phase", "Job", "Task", "Checkpoint"}
    assert (tmp_path / "api" / "build.json").is_file()


def test_a_saved_build_loads_back_the_same(tmp_path):
    build_data = fetch()[0]

    build_data.save(tmp_path)
    loaded = load_build_folder(tmp_path)

    assert loaded.info == build_data.to_record().info
    assert loaded.jobs == build_data.to_record().jobs


# ---------- errors ----------


def client_answering(response: httpx.Response | Exception) -> AzureDevOpsClient:
    def answer(request: httpx.Request) -> httpx.Response:
        if isinstance(response, Exception):
            raise response
        return response

    return AzureDevOpsClient(settings(), httpx.MockTransport(answer))


@pytest.mark.parametrize(
    "response, message",
    [
        (httpx.Response(401), "did not accept the token"),
        (httpx.Response(403), "did not accept the token"),
        (httpx.Response(404, json={"message": "TF401019"}), "not found"),
        (httpx.Response(302, headers={"location": "http://ado.example:8080/_signin"}), "does not follow redirects"),
        (httpx.Response(203, text="<html>Sign in</html>"), "sign-in page"),
        (httpx.Response(200, text="<html>Sign in</html>"), "expected JSON"),
        (httpx.Response(500, json={"message": "TF246017: database down"}), "HTTP 500: TF246017: database down"),
        (httpx.ConnectError("connection refused"), "could not reach"),
    ],
)
def test_errors_say_what_to_check_and_never_show_the_token(response, message):
    with client_answering(response) as client, pytest.raises(AzureDevOpsError, match=re.escape(message)) as error:
        client.get_json("build/builds/812")

    assert PAT not in str(error.value)


def test_server_error_messages_are_redacted_and_short():
    response = httpx.Response(500, json={"message": "failed with Password=Hunter2-Secret; " + "x" * 500})

    with client_answering(response) as client, pytest.raises(AzureDevOpsError) as error:
        client.get_json("build/builds/812")

    assert "Hunter2-Secret" not in str(error.value)
    assert len(str(error.value)) < 400


def test_log_download_errors_are_reported_too():
    with client_answering(httpx.Response(401)) as client, pytest.raises(AzureDevOpsError, match="token"):
        client.get_text("build/builds/812/logs/5", max_bytes=1000)


@pytest.fixture
def ado_env(monkeypatch):
    """A clean, known Azure DevOps environment; the local .env file is not read."""
    for name in (
        "WHYRED_ADO_COLLECTION_URL",
        "WHYRED_ADO_PROJECT",
        "WHYRED_ADO_PAT",
        "WHYRED_MAX_DOWNLOAD_BYTES",
        "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI",
        "SYSTEM_TEAMPROJECT",
        "SYSTEM_ACCESSTOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WHYRED_ADO_COLLECTION_URL", COLLECTION)
    monkeypatch.setenv("WHYRED_ADO_PROJECT", "Sonic")
    monkeypatch.setenv("WHYRED_ADO_PAT", PAT)
    monkeypatch.setattr("whyred.cli._load_env_file", lambda: None)
    return monkeypatch


def test_fetch_saves_the_build_and_prints_the_job_list(ado_env, tmp_path, capsys):
    output = tmp_path / "build_812"

    exit_code = run_fetch(812, output, httpx.MockTransport(FakeAzureDevOps()))

    captured = capsys.readouterr()
    assert exit_code == 0
    assert (output / "build.json").is_file()
    assert (output / "logs" / "5.log").is_file()
    assert "Job Build - Compile: failed" in captured.out
    assert "Build solution: failed" in captured.out
    assert f"Saved to {output}" in captured.err
    assert "plain HTTP" in captured.err
    assert load_build_folder(output).info.build_number == "20261215.3"


def test_fetch_through_the_command_line(ado_env, tmp_path, monkeypatch):
    fake = FakeAzureDevOps()
    original = AzureDevOpsPlatform.from_settings.__func__
    monkeypatch.setattr(
        AzureDevOpsPlatform,
        "from_settings",
        classmethod(lambda cls, settings, transport=None: original(cls, settings, httpx.MockTransport(fake))),
    )

    exit_code = main(["fetch", "--build-id", "812", "--output", str(tmp_path / "out")])

    assert exit_code == 0
    assert (tmp_path / "out" / "api" / "timeline.json").is_file()


def test_fetch_never_overwrites_a_folder_with_files(ado_env, tmp_path, capsys):
    (tmp_path / "old.txt").write_text("keep me", encoding="utf-8")

    exit_code = run_fetch(812, tmp_path, httpx.MockTransport(FakeAzureDevOps()))

    assert exit_code == 2
    assert "already exists and is not empty" in capsys.readouterr().err
    assert (tmp_path / "old.txt").read_text(encoding="utf-8") == "keep me"


def test_fetch_without_settings_names_what_is_missing(ado_env, tmp_path, capsys):
    ado_env.delenv("WHYRED_ADO_PAT")

    exit_code = run_fetch(812, tmp_path / "out", httpx.MockTransport(FakeAzureDevOps()))

    assert exit_code == 2
    assert "WHYRED_ADO_PAT" in capsys.readouterr().err


def test_fetch_reports_server_errors_without_saving(ado_env, tmp_path, capsys):
    exit_code = run_fetch(812, tmp_path / "out", httpx.MockTransport(lambda request: httpx.Response(401)))

    assert exit_code == 1
    assert "did not accept the token" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_a_missing_build_fails_clearly():
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "TF215016: build 999 does not exist"})

    with AzureDevOpsPlatform.from_settings(settings(), httpx.MockTransport(answer)) as platform:
        with pytest.raises(AzureDevOpsError, match="Check the build ID"):
            platform.fetch_build(999)
