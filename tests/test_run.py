import json
import re
from pathlib import Path

import httpx
import pytest

from whyred.agent import Investigation
from whyred.build import BuildData
from whyred.cli import main, run_end_to_end
from whyred.config import load_settings
from whyred.explanation import Explanation
from whyred.platforms.base import PlatformError, PostedComment
from whyred.run import run_build

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SCENARIO_DIR = FIXTURES_DIR / "azure_pipelines" / "compile_error"
EXPLANATION = FIXTURES_DIR / "explanations" / "compile_error_high.json"
API_DIR = FIXTURES_DIR / "azure_devops_api" / "build_812"
COLLECTION = "http://ado.example:8080/INCUBECollection"
API_PREFIX = "/INCUBECollection/Sonic/_apis/"
THREADS = "git/repositories/6c1d9f2e-3b4a-4c5d-8e7f-9a0b1c2d3e4f/pullRequests/57/threads"
WHYRED_ID = "1f0c2d3e-4b5a-4c6d-8e7f-001122334455"
SECRET = "Fake-Run-Secret7"


def sample_investigation() -> Investigation:
    return Investigation(
        explanation=Explanation.model_validate_json(EXPLANATION.read_text(encoding="utf-8")),
        answered_by_ai=True,
        stop_reason="end_turn",
        tool_calls=3,
        tool_calls_refused=0,
        log_bytes=4321,
        input_tokens=12000,
        output_tokens=800,
        seconds=21.37,
    )


def fail_with_credentials(build, settings):
    raise RuntimeError(f"Unable to locate credentials; Server=db;User Id=sa;Password={SECRET};")


# ---------- run_build, with a fake platform ----------


def saved_build() -> BuildData:
    data = json.loads((SCENARIO_DIR / "build.json").read_text(encoding="utf-8"))
    logs = {
        task["log"]: (SCENARIO_DIR / task["log"]).read_text(encoding="utf-8")
        for job in data["jobs"]
        for task in job["tasks"]
        if task.get("log")
    }
    return BuildData(data=data, logs=logs)


def green_build() -> BuildData:
    data = json.loads((SCENARIO_DIR / "build.json").read_text(encoding="utf-8"))
    job = {"name": "Build", "result": "succeeded", "issues": [], "tasks": []}
    return BuildData(data={"build": data["build"], "jobs": [job]}, logs={})


class FakePlatform:
    def __init__(self, build_data: BuildData | None = None, pull_request: bool = True, post_error: bool = False):
        self.build_data = build_data or saved_build()
        self.pull_request = pull_request
        self.post_error = post_error
        self.warnings: list[str] = []
        self.posted: list[tuple[int, str, bool]] = []

    def fetch_build(self, build_id: int) -> BuildData:
        return self.build_data

    def post_comment(self, build_id, comment, pull_request_id=None, dry_run=False) -> PostedComment | None:
        if self.post_error:
            raise PlatformError("threads: HTTP 403: the server did not accept the token")
        self.posted.append((build_id, comment, dry_run))
        return PostedComment(57, 100, updated=False) if self.pull_request else None


@pytest.fixture
def model_settings(monkeypatch):
    for name in ("WHYRED_PROVIDER", "WHYRED_MODEL_ID", "WHYRED_MAX_TOOL_CALLS", "WHYRED_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("whyred.run.investigate", lambda build, settings: sample_investigation())
    return load_settings()


@pytest.mark.parametrize("dry_run", [False, True])
def test_run_build_posts_the_rendered_comment(model_settings, dry_run):
    platform = FakePlatform()

    result = run_build(platform, 812, model_settings, dry_run=dry_run)

    assert result.posted == PostedComment(57, 100, updated=False)
    assert result.comment.startswith("## Build 20261120.7 failed: compile error\n")
    assert platform.posted == [(812, result.comment, dry_run)]
    assert (result.model_error, result.post_error) == (None, None)


def test_a_build_without_a_failed_job_is_not_investigated(model_settings, monkeypatch):
    monkeypatch.setattr("whyred.run.investigate", lambda build, settings: pytest.fail("the agent ran"))
    platform = FakePlatform(green_build())

    assert run_build(platform, 812, model_settings) is None
    assert platform.posted == []


def test_a_model_error_still_posts_the_no_ai_answer(model_settings, monkeypatch):
    monkeypatch.setattr("whyred.run.investigate", fail_with_credentials)
    platform = FakePlatform()

    result = run_build(platform, 812, model_settings)

    assert result.model_error.startswith("RuntimeError: Unable to locate credentials")
    assert SECRET not in result.model_error
    assert not result.investigation.answered_by_ai
    assert result.investigation.explanation.confidence == "low"
    assert "the AI model could not be used" in result.comment
    assert platform.posted == [(812, result.comment, False)]


def test_a_posting_error_keeps_the_comment(model_settings):
    result = run_build(FakePlatform(post_error=True), 812, model_settings)

    assert result.posted is None
    assert "HTTP 403" in result.post_error
    assert result.comment.startswith("## Build 20261120.7 failed: compile error\n")


def test_a_fetch_error_is_raised(model_settings):
    def refuse(build_id: int) -> BuildData:
        raise PlatformError("build/builds/812: HTTP 401")

    platform = FakePlatform()
    platform.fetch_build = refuse

    with pytest.raises(PlatformError):
        run_build(platform, 812, model_settings)


# ---------- whyred run, with a fake server ----------


class FakeServer:
    """Answers like Azure DevOps Server for build 812 and keeps posted threads in memory."""

    def __init__(self, **build_changes):
        self.build = json.loads((API_DIR / "build.json").read_text(encoding="utf-8")) | build_changes
        self.timeline = json.loads((API_DIR / "timeline.json").read_text(encoding="utf-8"))
        self.threads: list[dict] = []
        self.failing: dict[str, int] = {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/INCUBECollection/_apis/connectionData":
            return httpx.Response(200, json={"authenticatedUser": {"id": WHYRED_ID}})
        path = request.url.path.removeprefix(API_PREFIX)
        if path in self.failing:
            return httpx.Response(self.failing[path], json={"message": "refused"})
        if path == "build/builds/812":
            return httpx.Response(200, json=self.build)
        if path == "build/builds/812/timeline":
            return httpx.Response(200, json=self.timeline)
        log = re.fullmatch(r"build/builds/812/logs/(\d+)", path)
        if log and (API_DIR / "logs" / f"{log[1]}.log").is_file():
            return httpx.Response(200, text=(API_DIR / "logs" / f"{log[1]}.log").read_text(encoding="utf-8"))
        if path == THREADS and request.method == "GET":
            return httpx.Response(200, json={"value": self.threads, "count": len(self.threads)})
        if path == THREADS and request.method == "POST":
            body = json.loads(request.content)
            first = {**body["comments"][0], "id": 1, "author": {"id": WHYRED_ID}}
            thread = {**body, "id": 100 + len(self.threads), "comments": [first]}
            self.threads.append(thread)
            return httpx.Response(200, json=thread)
        comment = re.fullmatch(re.escape(THREADS) + r"/(\d+)/comments/(\d+)", path)
        if comment and request.method == "PATCH":
            thread = next(item for item in self.threads if item["id"] == int(comment[1]))
            thread["comments"][0].update(json.loads(request.content))
            return httpx.Response(200, json=thread["comments"][0])
        return httpx.Response(404, json={"message": f"not found: {path}"})

    def writes(self) -> list[str]:
        return [request.method for request in self.requests if request.method != "GET"]


@pytest.fixture
def run_env(monkeypatch, tmp_path):
    """A known environment outside a pipeline, with the agent faked; the local .env file is not read."""
    for name in (
        "SYSTEM_ACCESSTOKEN",
        "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI",
        "SYSTEM_TEAMPROJECT",
        "TF_BUILD",
        "BUILD_BUILDID",
        "WHYRED_PROVIDER",
        "WHYRED_MODEL_ID",
        "WHYRED_MAX_DOWNLOAD_BYTES",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WHYRED_ADO_COLLECTION_URL", COLLECTION)
    monkeypatch.setenv("WHYRED_ADO_PROJECT", "Sonic")
    monkeypatch.setenv("WHYRED_ADO_PAT", "pat-0123456789")
    # The test server is http://, which a pipeline refuses unless this is set.
    monkeypatch.setenv("WHYRED_ALLOW_HTTP", "true")
    monkeypatch.setenv("AGENT_TEMPDIRECTORY", str(tmp_path))
    monkeypatch.setattr("whyred.cli._load_env_file", lambda: None)
    monkeypatch.setattr("whyred.run.investigate", lambda build, settings: sample_investigation())
    return monkeypatch


def in_pipeline(env) -> None:
    """Set what the agent sets; inside a pipeline whyred reads only these, never WHYRED_ADO_*."""
    env.setenv("TF_BUILD", "True")
    env.setenv("SYSTEM_TEAMFOUNDATIONCOLLECTIONURI", COLLECTION)
    env.setenv("SYSTEM_TEAMPROJECT", "Sonic")
    env.setenv("SYSTEM_ACCESSTOKEN", "job-token")


def test_inside_a_pipeline_the_job_token_is_used_even_when_a_pat_is_set(run_env):
    in_pipeline(run_env)
    fake = FakeServer()

    run(fake, dry_run=True)

    assert fake.requests
    assert {request.headers["authorization"] for request in fake.requests} == {"Bearer job-token"}


def run(fake: FakeServer, dry_run: bool = False, build_id: int | None = 812) -> int:
    return run_end_to_end(build_id, dry_run, transport=httpx.MockTransport(fake))


def test_dry_run_prints_the_comment_and_writes_nothing(run_env, capsys):
    fake = FakeServer()

    exit_code = run(fake, dry_run=True)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out.startswith("## Build 20261215.3 failed: compile error\n")
    assert "Dry run: would create a new thread on pull request 57" in captured.err
    assert "Leave out --dry-run to post it." in captured.err
    assert "Answer     AI" in captured.err
    assert fake.writes() == []


def test_run_creates_then_updates_its_thread(run_env, capsys):
    fake = FakeServer()

    assert (run(fake), run(fake)) == (0, 0)

    printed = capsys.readouterr().out
    assert "Created thread 100 on pull request 57" in printed
    assert "Updated thread 100 on pull request 57" in printed
    assert fake.writes() == ["POST", "PATCH"]
    assert fake.threads[0]["comments"][0]["content"].startswith("## Build 20261215.3 failed: compile error\n")


def test_fetch_warnings_are_shown(run_env, capsys):
    run(FakeServer(), dry_run=True)

    assert "whyred run: warning: the pull request's changes could not be read" in capsys.readouterr().err


def test_the_build_id_comes_from_the_pipeline(run_env, capsys):
    run_env.setenv("BUILD_BUILDID", "812")

    exit_code = run(FakeServer(), dry_run=True, build_id=None)

    assert exit_code == 0
    assert capsys.readouterr().out.startswith("## Build 20261215.3 failed")


def test_the_command_line_passes_its_options(run_env):
    seen = []
    run_env.setattr("whyred.cli.run_end_to_end", lambda build_id, dry_run: seen.append((build_id, dry_run)) or 0)

    assert main(["run", "--build-id", "812", "--dry-run"]) == 0
    assert main(["run"]) == 0
    assert seen == [(812, True), (None, False)]


@pytest.mark.parametrize("build_id, message", [(None, "give --build-id"), ("abc", "BUILD_BUILDID must be a build ID")])
def test_a_missing_build_id_fails_clearly(run_env, capsys, build_id, message):
    if build_id is not None:
        run_env.setenv("BUILD_BUILDID", build_id)
    fake = FakeServer()

    exit_code = run(fake, build_id=None)

    assert exit_code == 2
    assert message in capsys.readouterr().err
    assert fake.requests == []


def test_a_build_without_a_failed_job_posts_nothing(run_env, capsys):
    fake = FakeServer()
    for record in fake.timeline["records"]:
        if record["result"] == "failed":
            record["result"] = "succeeded"

    exit_code = run(fake)

    assert exit_code == 0
    assert "has no failed job, so there is nothing to explain" in capsys.readouterr().out
    assert fake.writes() == []


def test_without_a_pull_request_the_pipeline_gets_a_build_summary(run_env, tmp_path, capsys):
    in_pipeline(run_env)
    fake = FakeServer(sourceBranch="refs/heads/develop")

    exit_code = run(fake)

    summary = tmp_path / "whyred_build_812.md"
    assert exit_code == 0
    assert capsys.readouterr().out == f"##vso[task.uploadsummary]{summary.resolve()}\n"
    assert summary.read_text(encoding="utf-8").startswith("## Build 20261215.3 failed: compile error\n")
    assert fake.writes() == []


def test_without_a_pull_request_outside_a_pipeline_the_comment_is_printed(run_env, tmp_path, capsys):
    exit_code = run(FakeServer(sourceBranch="refs/heads/develop"))

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out.startswith("## Build 20261215.3 failed: compile error\n")
    assert "the build summary needs a pipeline" in captured.err
    assert list(tmp_path.glob("*.md")) == []


# ---------- whyred's own problems: an error outside a pipeline, a warning inside ----------


def test_a_server_error_outside_a_pipeline_exits_with_1(run_env, capsys):
    fake = FakeServer()
    fake.failing["build/builds/812"] = 401

    exit_code = run(fake)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "whyred run: error: build/builds/812: HTTP 401" in captured.err
    assert "##vso[" not in captured.out


def test_a_server_error_inside_a_pipeline_is_a_warning_not_a_failed_step(run_env, capsys):
    in_pipeline(run_env)
    fake = FakeServer()
    fake.failing["build/builds/812"] = 401

    exit_code = run(fake)

    lines = capsys.readouterr().out.splitlines()
    assert exit_code == 0
    assert lines[0].startswith("##vso[task.logissue type=warning]whyred could not finish its job: build/builds/812")
    assert lines[1].startswith("##vso[task.complete result=SucceededWithIssues;]")


def test_bad_settings_inside_a_pipeline_are_a_warning(run_env, capsys):
    in_pipeline(run_env)
    run_env.setenv("WHYRED_PROVIDER", "openai")

    exit_code = run(FakeServer())

    printed = capsys.readouterr().out
    assert exit_code == 0
    assert "##vso[task.logissue type=warning]whyred could not finish its job: WHYRED_PROVIDER" in printed


def test_a_plain_http_server_inside_a_pipeline_gets_no_request_without_the_flag(run_env, capsys):
    in_pipeline(run_env)
    run_env.delenv("WHYRED_ALLOW_HTTP")
    fake = FakeServer()

    exit_code = run(fake)

    assert exit_code == 0
    assert "whyred could not finish its job: the server address" in capsys.readouterr().out
    assert fake.requests == []


def test_an_unexpected_error_is_a_warning_inside_a_pipeline_only(run_env, capsys):
    def crash(platform, build_id, settings, dry_run):
        raise KeyError("records")

    run_env.setattr("whyred.cli.run_build", crash)
    with pytest.raises(KeyError):
        run(FakeServer())

    in_pipeline(run_env)
    exit_code = run(FakeServer())

    assert exit_code == 0
    assert "whyred could not finish its job: unexpected KeyError: 'records'" in capsys.readouterr().out


def test_a_model_error_posts_the_no_ai_answer_and_warns(run_env, capsys):
    in_pipeline(run_env)
    run_env.setattr("whyred.run.investigate", fail_with_credentials)
    fake = FakeServer()

    exit_code = run(fake)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert fake.writes() == ["POST"]
    assert "the AI model could not be used" in fake.threads[0]["comments"][0]["content"]
    assert "Created thread 100 on pull request 57" in captured.out
    assert "##vso[task.logissue type=warning]whyred could not finish its job: the AI model could not be used" in (
        captured.out
    )
    assert "Answer     no-AI fallback" in captured.err
    assert SECRET not in captured.out + captured.err


def test_a_model_error_outside_a_pipeline_exits_with_1(run_env, capsys):
    run_env.setattr("whyred.run.investigate", fail_with_credentials)

    exit_code = run(FakeServer(), dry_run=True)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert captured.out.startswith("## Build 20261215.3 failed")
    assert "aws login" in captured.err


def test_a_posting_error_prints_the_comment_so_it_is_not_lost(run_env, capsys):
    fake = FakeServer()
    fake.failing[THREADS] = 403

    exit_code = run(fake)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert captured.out.startswith("## Build 20261215.3 failed: compile error\n")
    assert "the comment could not be posted, so it is printed above" in captured.err
