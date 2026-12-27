import json
import re
from pathlib import Path

import httpx
import pytest

from whyred.cli import main, run_post
from whyred.config import AdoSettings
from whyred.platforms.azure_devops import AzureDevOpsClient, AzureDevOpsError, AzureDevOpsPlatform
from whyred.platforms.azure_devops_comments import PIPELINE_PROPERTY, disarm_logging_commands
from whyred.platforms.base import PostedComment
from whyred.render import MAX_COMMENT_CHARS

FIXTURES_DIR = Path(__file__).parent / "fixtures"
BUILD_FILE = FIXTURES_DIR / "azure_devops_api" / "build_812" / "build.json"
SAVED_BUILD = FIXTURES_DIR / "azure_pipelines" / "compile_error"
EXPLANATION = FIXTURES_DIR / "explanations" / "compile_error_high.json"
COLLECTION = "http://ado.example:8080/INCUBECollection"
API_PREFIX = "/INCUBECollection/Sonic/_apis/"
REPOSITORY = "6c1d9f2e-3b4a-4c5d-8e7f-9a0b1c2d3e4f"
PAT = "pat-0123456789"
CONNECTION_DATA = "/INCUBECollection/_apis/connectionData"
WHYRED_ID = "1f0c2d3e-4b5a-4c6d-8e7f-001122334455"
SOMEONE_ELSE = {"id": "9a8b7c6d-5e4f-4a3b-8c2d-998877665544"}
COMMENT = "## Build 20261215.3 failed: compile error\n\n**A type is missing.**\n"
NEW_COMMENT = "## Build 20261215.4 failed: failing test\n\n**A test fails.**\n"


def settings() -> AdoSettings:
    return AdoSettings(
        collection_url=COLLECTION, project="Sonic", token=PAT, auth="basic", max_download_bytes=1_000_000
    )


class FakePullRequests:
    """Keeps pull request threads in memory, like the server: what is posted comes back in the next list."""

    def __init__(self, threads: list[dict] | None = None, **build_changes):
        self.build = json.loads(BUILD_FILE.read_text(encoding="utf-8")) | build_changes
        self.threads = threads or []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "GET" and request.url.path == CONNECTION_DATA:
            return httpx.Response(200, json={"authenticatedUser": {"id": WHYRED_ID, "providerDisplayName": "whyred"}})
        path = request.url.path.removeprefix(API_PREFIX)
        if request.method == "GET" and path == "build/builds/812":
            return httpx.Response(200, json=self.build)
        threads = re.fullmatch(rf"git/repositories/{REPOSITORY}/pullRequests/\d+/threads", path)
        if threads and request.method == "GET":
            return httpx.Response(200, json={"value": self.threads, "count": len(self.threads)})
        if threads and request.method == "POST":
            return httpx.Response(200, json=self._add(json.loads(request.content)))
        comment = re.fullmatch(rf"git/repositories/{REPOSITORY}/pullRequests/\d+/threads/(\d+)/comments/(\d+)", path)
        if comment and request.method == "PATCH":
            return httpx.Response(200, json=self._change(int(comment[1]), int(comment[2]), json.loads(request.content)))
        return httpx.Response(404, json={"message": f"not found: {path}"})

    def _add(self, body: dict) -> dict:
        # The server makes the token's identity the author.
        first = {**body["comments"][0], "id": 1, "author": {"id": WHYRED_ID}}
        new = {**body, "id": 100 + len(self.threads), "comments": [first]}
        self.threads.append(new)
        return new

    def _change(self, thread_id: int, comment_id: int, body: dict) -> dict:
        comments = next(item for item in self.threads if item["id"] == thread_id)["comments"]
        comment = next(item for item in comments if item["id"] == comment_id)
        comment.update(body)
        return comment

    def identity_reads(self) -> list[httpx.Request]:
        return [request for request in self.requests if request.url.path == CONNECTION_DATA]

    def writes(self) -> list[tuple[str, str]]:
        return [
            (request.method, request.url.path.rsplit("/pullRequests/", 1)[-1])
            for request in self.requests
            if request.method != "GET"
        ]


def thread(
    thread_id: int = 12,
    pipeline="4",
    status: str = "active",
    content: str = COMMENT,
    author: dict | None = None,
    **changes,
) -> dict:
    properties = {} if pipeline is None else {PIPELINE_PROPERTY: {"$type": "System.String", "$value": pipeline}}
    author = {"id": WHYRED_ID} if author is None else author
    first = {"id": 1, "parentCommentId": 0, "content": content, "commentType": "text", "author": author}
    values = {"id": thread_id, "status": status, "isDeleted": False, "properties": properties, "comments": [first]}
    return values | changes


def post(fake: FakePullRequests, comment: str = NEW_COMMENT, **options) -> PostedComment | None:
    with AzureDevOpsPlatform.from_settings(settings(), httpx.MockTransport(fake)) as platform:
        return platform.post_comment(812, comment, **options)


# ---------- a new thread ----------


def test_the_first_comment_starts_a_new_thread_with_the_marker():
    fake = FakePullRequests()

    posted = post(fake, COMMENT)

    assert posted == PostedComment(pull_request_id=57, thread_id=100, updated=False)
    assert fake.writes() == [("POST", "57/threads")]
    assert json.loads(fake.requests[-1].content) == {
        "comments": [{"parentCommentId": 0, "content": COMMENT, "commentType": "text"}],
        "status": "active",
        "properties": {PIPELINE_PROPERTY: {"$type": "System.String", "$value": "4"}},
    }
    assert {request.url.params["api-version"] for request in fake.requests} == {"7.0"}


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(thread(pipeline="5"), id="another pipeline's comment"),
        pytest.param(thread(pipeline=None), id="a person's comment with the same heading"),
        pytest.param(thread(content="Please look at this."), id="the marker on someone else's text"),
        pytest.param(thread(author=SOMEONE_ELSE), id="a copy of the marker and heading by someone else"),
        pytest.param(thread(author={}), id="a comment without an author"),
        pytest.param(thread(status="fixed"), id="resolved"),
        pytest.param(thread(status="wontFix"), id="won't fix"),
        pytest.param(thread(status="closed"), id="closed"),
        pytest.param(thread(status="byDesign"), id="by design"),
        pytest.param(thread(isDeleted=True), id="deleted thread"),
        pytest.param(thread(comments=[{"id": 1, "isDeleted": True}]), id="deleted comment"),
        pytest.param({"id": 3, "properties": {"CodeReviewThreadType": {"$value": "VoteUpdate"}}}, id="system thread"),
    ],
)
def test_threads_that_are_not_ours_or_not_open_are_never_changed(other):
    before = json.dumps(other)
    fake = FakePullRequests([other])

    posted = post(fake)

    assert posted.updated is False
    assert fake.writes() == [("POST", "57/threads")]
    assert json.dumps(fake.threads[0]) == before


# ---------- an existing thread ----------


def test_a_second_run_updates_the_same_comment():
    fake = FakePullRequests()
    first = post(fake, COMMENT)

    second = post(fake, NEW_COMMENT)

    assert second == PostedComment(57, first.thread_id, updated=True)
    assert fake.writes() == [("POST", "57/threads"), ("PATCH", "57/threads/100/comments/1")]
    assert json.loads(fake.requests[-1].content) == {"content": NEW_COMMENT}
    assert [item["comments"][0]["content"] for item in fake.threads] == [NEW_COMMENT]


def test_replies_from_people_are_left_alone():
    reply = {"id": 2, "parentCommentId": 1, "content": "Thanks, fixing it.", "commentType": "text"}
    existing = thread()
    existing["comments"].insert(0, reply)
    fake = FakePullRequests([existing])

    post(fake)

    assert fake.writes() == [("PATCH", "57/threads/12/comments/1")]
    assert reply["content"] == "Thanks, fixing it."


def test_the_newest_open_thread_is_updated():
    fake = FakePullRequests([thread(12), thread(30), thread(40, status="fixed")])

    assert post(fake).thread_id == 30


def test_a_marker_sent_back_as_plain_text_is_found_too():
    fake = FakePullRequests([thread(properties={PIPELINE_PROPERTY: "4"})])

    assert post(fake) == PostedComment(57, 12, updated=True)


# ---------- whose thread it is ----------


def test_a_newer_copy_by_someone_else_does_not_block_whyreds_thread():
    fake = FakePullRequests([thread(12), thread(30, author=SOMEONE_ELSE)])

    assert post(fake) == PostedComment(57, 12, updated=True)
    assert fake.writes() == [("PATCH", "57/threads/12/comments/1")]
    assert len(fake.identity_reads()) == 1


def test_the_identity_is_compared_without_case():
    fake = FakePullRequests([thread(author={"id": WHYRED_ID.upper()})])

    assert post(fake).updated is True


def test_the_identity_is_read_only_when_a_thread_looks_like_whyreds():
    fake = FakePullRequests([thread(pipeline="5"), thread(13, status="fixed")])

    post(fake)

    assert fake.identity_reads() == []


def test_without_its_identity_whyred_starts_a_new_thread_and_warns():
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500) if request.url.path == CONNECTION_DATA else fake(request)

    fake = FakePullRequests([thread()])
    before = json.dumps(fake.threads[0])
    with AzureDevOpsPlatform.from_settings(settings(), httpx.MockTransport(answer)) as platform:
        posted = platform.post_comment(812, NEW_COMMENT)
        warnings = platform.warnings

    assert posted == PostedComment(57, 101, updated=False)
    assert fake.writes() == [("POST", "57/threads")]
    assert json.dumps(fake.threads[0]) == before
    [warning] = warnings
    assert "could not read its own identity, so it starts a new thread" in warning


# ---------- which pull request ----------


@pytest.mark.parametrize(
    "build_changes",
    [
        {"sourceBranch": "refs/heads/develop", "reason": "individualCI"},
        {"repository": {"id": "owner/repo", "type": "GitHub"}},
    ],
)
def test_a_build_without_an_azure_repos_pull_request_posts_nothing(build_changes):
    fake = FakePullRequests(**build_changes)

    assert post(fake) is None
    assert len(fake.requests) == 1


def test_a_chosen_pull_request_replaces_the_builds_own():
    fake = FakePullRequests(sourceBranch="refs/heads/develop")

    assert post(fake, pull_request_id=99).pull_request_id == 99
    assert fake.writes() == [("POST", "99/threads")]


def test_a_chosen_pull_request_needs_an_azure_repos_repository():
    fake = FakePullRequests(repository={"id": "owner/repo", "type": "GitHub"})

    with pytest.raises(AzureDevOpsError, match="not an Azure Repos Git repository"):
        post(fake, pull_request_id=99)


@pytest.mark.parametrize("threads, thread_id", [([], None), ([thread()], 12)])
def test_a_dry_run_only_reads(threads, thread_id):
    fake = FakePullRequests(threads)

    assert post(fake, dry_run=True) == PostedComment(57, thread_id, updated=thread_id is not None)
    assert fake.writes() == []


# ---------- the write guard ----------

THREADS = f"git/repositories/{REPOSITORY}/pullRequests/57/threads"


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "build/builds"),
        ("PATCH", "build/builds/812"),
        ("POST", f"git/repositories/{REPOSITORY}/pushes"),
        ("PATCH", f"git/repositories/{REPOSITORY}/pullRequests/57"),
        ("PATCH", f"{THREADS}/12"),
        ("POST", f"{THREADS}/12/comments"),
        ("POST", f"{THREADS}/../../../pushes"),
        ("POST", f"{THREADS}\n"),
        ("PUT", THREADS),
        ("DELETE", f"{THREADS}/12/comments/1"),
        ("patch", f"{THREADS}/12/comments/1"),
    ],
)
def test_every_other_write_is_refused_before_it_is_sent(method, path):
    fake = FakePullRequests()

    with AzureDevOpsClient(settings(), httpx.MockTransport(fake)) as client:
        with pytest.raises(ValueError, match="only writes pull request comments"):
            client.send_comment(method, path, {})

    assert fake.requests == []


def test_a_refused_post_names_the_missing_permission_and_hides_the_token():
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403) if request.method == "POST" else fake(request)

    fake = FakePullRequests()
    with AzureDevOpsPlatform.from_settings(settings(), httpx.MockTransport(answer)) as platform:
        with pytest.raises(AzureDevOpsError, match="Contribute to pull requests") as error:
            platform.post_comment(812, COMMENT)

    assert PAT not in str(error.value)


# ---------- whyred post ----------


@pytest.fixture
def post_env(monkeypatch):
    """A known Azure DevOps environment outside a pipeline; the local .env file is not read.

    The predefined variables are set too, for the tests that set TF_BUILD: inside a pipeline only they count.
    """
    for name in ("TF_BUILD", "AGENT_TEMPDIRECTORY", "WHYRED_MAX_DOWNLOAD_BYTES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WHYRED_ADO_COLLECTION_URL", COLLECTION)
    monkeypatch.setenv("WHYRED_ADO_PROJECT", "Sonic")
    monkeypatch.setenv("WHYRED_ADO_PAT", PAT)
    monkeypatch.setenv("SYSTEM_TEAMFOUNDATIONCOLLECTIONURI", COLLECTION)
    monkeypatch.setenv("SYSTEM_TEAMPROJECT", "Sonic")
    monkeypatch.setenv("SYSTEM_ACCESSTOKEN", "job-token")
    # The test server is http://, which a pipeline refuses unless this is set.
    monkeypatch.setenv("WHYRED_ALLOW_HTTP", "true")
    monkeypatch.setattr("whyred.cli._load_env_file", lambda: None)
    return monkeypatch


def run(fake: FakePullRequests, build: Path = SAVED_BUILD, explanation: Path = EXPLANATION, send: bool = True) -> int:
    return run_post(812, build, explanation, send=send, transport=httpx.MockTransport(fake))


def test_post_without_send_is_a_dry_run(post_env, capsys):
    fake = FakePullRequests()

    exit_code = run(fake, send=False)

    assert exit_code == 0
    assert fake.writes() == []
    assert "Dry run: would create a new thread on pull request 57" in capsys.readouterr().out


def test_post_creates_then_updates_the_comment(post_env, capsys):
    fake = FakePullRequests()

    assert (run(fake), run(fake)) == (0, 0)

    printed = capsys.readouterr().out
    assert "Created thread 100 on pull request 57" in printed
    assert "Updated thread 100 on pull request 57" in printed
    assert fake.threads[0]["comments"][0]["content"].startswith("## Build 20261120.7 failed: compile error\n")


def test_a_too_long_comment_is_posted_within_the_limit(post_env, make_build_folder, tmp_path):
    log = "".join(f"{number} {'x' * 450}\n" for number in range(1, 76))
    task = {"name": "Run script", "result": "failed", "log": "logs/1.log", "issues": []}
    build = make_build_folder([{"name": "Build", "result": "failed", "issues": [], "tasks": [task]}], {"logs/1.log": log})
    values = json.loads(EXPLANATION.read_text(encoding="utf-8"))
    values["evidence"] = [
        {"log_id": 1, "start_line": start, "end_line": start + 14, "shows": "a long range"} for start in range(1, 76, 15)
    ]
    values["code_evidence"] = []
    explanation = tmp_path / "explanation.json"
    explanation.write_text(json.dumps(values), encoding="utf-8")
    fake = FakePullRequests()

    exit_code = run(fake, build, explanation)

    content = fake.threads[0]["comments"][0]["content"]
    assert exit_code == 0
    assert MAX_COMMENT_CHARS - 10_000 < len(content) <= MAX_COMMENT_CHARS
    assert "left out to keep this comment short" in content
    assert "### Suggested fix" in content


def test_without_a_pull_request_the_pipeline_gets_a_build_summary(post_env, tmp_path, capsys):
    post_env.setenv("TF_BUILD", "True")
    post_env.setenv("AGENT_TEMPDIRECTORY", str(tmp_path))
    fake = FakePullRequests(sourceBranch="refs/heads/develop")

    exit_code = run(fake)

    summary = tmp_path / "whyred_build_812.md"
    assert exit_code == 0
    assert capsys.readouterr().out == f"##vso[task.uploadsummary]{summary.resolve()}\n"
    assert summary.read_bytes().startswith(b"## Build 20261120.7 failed: compile error\n")
    assert fake.writes() == []


@pytest.mark.parametrize("in_pipeline, send", [(False, True), (True, False)])
def test_no_summary_outside_a_pipeline_or_in_a_dry_run(post_env, tmp_path, capsys, in_pipeline, send):
    post_env.setenv("AGENT_TEMPDIRECTORY", str(tmp_path))
    if in_pipeline:
        post_env.setenv("TF_BUILD", "True")

    exit_code = run(FakePullRequests(sourceBranch="refs/heads/develop"), send=send)

    printed = capsys.readouterr().out
    assert exit_code == 0
    assert "has no pull request" in printed
    assert "##vso[" not in printed
    assert list(tmp_path.glob("*.md")) == []


def test_post_shows_platform_warnings(post_env, capsys):
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500) if request.url.path == CONNECTION_DATA else fake(request)

    fake = FakePullRequests([thread()])

    exit_code = run_post(812, SAVED_BUILD, EXPLANATION, send=True, transport=httpx.MockTransport(answer))

    assert exit_code == 0
    assert "whyred post: warning: whyred could not read its own identity" in capsys.readouterr().err


def test_post_reports_server_errors(post_env, capsys):
    exit_code = run_post(812, SAVED_BUILD, EXPLANATION, transport=httpx.MockTransport(lambda _: httpx.Response(401)))

    assert exit_code == 1
    assert "whyred post: error: " in capsys.readouterr().err


def test_post_with_a_missing_explanation_sends_nothing(post_env, tmp_path, capsys):
    fake = FakePullRequests()

    exit_code = run(fake, explanation=tmp_path / "missing.json")

    assert exit_code == 1
    assert "is not a file" in capsys.readouterr().err
    assert fake.requests == []


# ---------- logging commands in printed text ----------


def test_logging_commands_from_a_log_are_broken():
    text = "44 | ##vso[task.setvariable variable=x]1\n45 | ##VSO[task.complete]\n46 | ##[error]boom"

    assert disarm_logging_commands(text) == (
        "44 | ## vso[task.setvariable variable=x]1\n45 | ## vso[task.complete]\n46 | ##[error]boom"
    )


@pytest.mark.parametrize("in_pipeline", [True, False])
def test_redact_prints_logging_commands_only_outside_a_pipeline(post_env, tmp_path, capsys, in_pipeline):
    if in_pipeline:
        post_env.setenv("TF_BUILD", "True")
    log = tmp_path / "build.log"
    log.write_text("##vso[task.setvariable variable=x]1\n", encoding="utf-8")

    main(["redact", str(log)])

    assert ("##vso[" in capsys.readouterr().out) is not in_pipeline
