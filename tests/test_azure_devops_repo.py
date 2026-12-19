import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from whyred.budget import LogBudget
from whyred.build import load_build_folder
from whyred.cli import run_fetch
from whyred.config import AdoSettings
from whyred.platforms.azure_devops import AzureDevOpsPlatform
from whyred.platforms.azure_devops_repo import (
    CHANGED_AFTER_BUILD,
    NO_MERGE_COMMIT,
    NOT_SAVED_NOTE,
    SECRET_FILE_NOTE,
)
from whyred.repo_tools import RepoTools

API_DIR = Path(__file__).parent / "fixtures" / "azure_devops_api" / "build_812"
COLLECTION = "http://ado.example:8080/INCUBECollection"
API_PREFIX = "/INCUBECollection/Sonic/_apis/"
REPOSITORY = "6c1d9f2e-3b4a-4c5d-8e7f-9a0b1c2d3e4f"
REPO_PREFIX = f"git/repositories/{REPOSITORY}/"
BUILT = "9f1c2a7e5b3d4c6e8a0b1d2f3e4c5a6b7d8e9f01"
TARGET = "1111111111111111111111111111111111111111"
SOURCE = "2222222222222222222222222222222222222222"
COMMON = "3333333333333333333333333333333333333333"
NEWER = "4444444444444444444444444444444444444444"
SECRET = "Fake-Repo-Secret9"

RENAMED = "Sonic.Core/Jobs/ExportTask.cs"
OLD_NAME = "Sonic.Core/Jobs/ExportJob.cs"
PROJECT = "Sonic.Core/Sonic.Core.csproj"
ADDED = "docs/export.md"
DELETED = "old/readme.txt"
IMAGE = "Sonic.Web/logo.png"
KEY_FILE = "certs/signing.pfx"
CONTROLLER = "Sonic.Web/Controllers/ExportController.cs"
PIPELINE = "build/sonic-ci.yml"


def job_class(name: str) -> str:
    return f"namespace Sonic.Core.Jobs\n{{\n    public class {name}\n    {{\n        public string Name => \"export\";\n    }}\n}}\n"


def project_file(connection: str) -> str:
    return f'<Project Sdk="Microsoft.NET.Sdk">\r\n  <ConnectionString>{connection}</ConnectionString>\r\n</Project>\r\n'


FILES = {
    (TARGET, OLD_NAME): job_class("ExportJob"),
    (BUILT, RENAMED): job_class("ExportTask"),
    (TARGET, PROJECT): project_file("Server=db;Database=Sonic"),
    (BUILT, PROJECT): project_file(f"Server=db;Database=Sonic;User Id=sa;Password={SECRET};"),
    (BUILT, ADDED): "# Export\n\nRuns every night.\n",
    (TARGET, DELETED): "old notes\n",
    (BUILT, CONTROLLER): "using Sonic.Core.Jobs;\n\nvar job = new ExportJob();\n",
}
BINARY_FILES = {IMAGE}
CHANGE_ENTRIES = [
    {"changeId": 1, "item": {"path": f"/{RENAMED}"}, "changeType": "edit, rename", "originalPath": f"/{OLD_NAME}"},
    {"changeId": 2, "item": {"path": f"/{PROJECT}"}, "changeType": "edit"},
    {"changeId": 3, "item": {"path": "/docs", "isFolder": True}, "changeType": "add"},
    {"changeId": 4, "item": {"path": f"/{ADDED}"}, "changeType": "add"},
    {"changeId": 5, "item": {"path": f"/{DELETED}"}, "changeType": "delete"},
    {"changeId": 6, "item": {"path": f"/{IMAGE}"}, "changeType": "edit"},
    {"changeId": 7, "item": {"path": f"/{KEY_FILE}"}, "changeType": "edit"},
]
EXPECTED_FILES = [
    (RENAMED, OLD_NAME, "renamed"),
    (PROJECT, None, "modified"),
    (ADDED, None, "added"),
    (DELETED, None, "deleted"),
    (IMAGE, None, "modified"),
    (KEY_FILE, None, "modified"),
]


def settings() -> AdoSettings:
    return AdoSettings(
        collection_url=COLLECTION, project="Sonic", token="pat-0123456789", auth="basic", max_download_bytes=1_000_000
    )


class FakeServer:
    """Answers like Azure DevOps Server for build 812, its pull request 57 and the repository's files."""

    def __init__(self, page_size: int | None = None, wrap_items: bool = False, **pull_request_changes):
        self.build = json.loads((API_DIR / "build.json").read_text(encoding="utf-8"))
        self.pull_request = {
            "pullRequestId": 57,
            "targetRefName": "refs/heads/dev",
            "lastMergeSourceCommit": {"commitId": SOURCE},
            "lastMergeTargetCommit": {"commitId": TARGET},
            "lastMergeCommit": {"commitId": BUILT},
        } | pull_request_changes
        self.page_size = page_size
        self.wrap_items = wrap_items
        self.definition: dict | None = {"id": 4, "name": "Sonic-CI", "process": {"type": 2, "yamlFilename": PIPELINE}}
        self.failing: dict[str, int] = {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix(API_PREFIX)
        if path in self.failing:
            return httpx.Response(self.failing[path], json={"message": "refused"})
        if path == "build/builds/812":
            return httpx.Response(200, json=self.build)
        if path == "build/builds/812/timeline":
            return httpx.Response(200, json=json.loads((API_DIR / "timeline.json").read_text(encoding="utf-8")))
        log = re.fullmatch(r"build/builds/812/logs/(\d+)", path)
        if log and (API_DIR / "logs" / f"{log[1]}.log").is_file():
            return httpx.Response(200, text=(API_DIR / "logs" / f"{log[1]}.log").read_text(encoding="utf-8"))
        if path == "build/definitions/4" and self.definition is not None:
            return httpx.Response(200, json=self.definition)
        if path == "git/pullrequests/57":
            return httpx.Response(200, json=self.pull_request)
        if path == REPO_PREFIX + "pullRequests/57/iterations":
            iterations = [
                {"id": 1, "commonRefCommit": {"commitId": "0" * 40}, "sourceRefCommit": {"commitId": "5" * 40}},
                {"id": 2, "commonRefCommit": {"commitId": COMMON}, "sourceRefCommit": {"commitId": SOURCE}},
            ]
            return httpx.Response(200, json={"value": iterations, "count": 2})
        if path == REPO_PREFIX + "pullRequests/57/iterations/2/changes":
            return httpx.Response(200, json=self._changes(int(request.url.params["$skip"])))
        if path == REPO_PREFIX + "items":
            return self._item(request.url.params["versionDescriptor.version"], request.url.params["path"])
        return httpx.Response(404, json={"message": f"not found: {path}"})

    def _changes(self, skip: int) -> dict:
        size = self.page_size or len(CHANGE_ENTRIES)
        entries = CHANGE_ENTRIES[skip : skip + size]
        next_skip = skip + size if skip + size < len(CHANGE_ENTRIES) else 0
        return {"changeEntries": entries, "nextSkip": next_skip, "nextTop": size if next_skip else 0}

    def _item(self, commit: str, path: str) -> httpx.Response:
        relative = path.lstrip("/")
        if relative in BINARY_FILES:
            item = {"path": path, "gitObjectType": "blob", "contentMetadata": {"isBinary": True}}
        elif (commit, relative) in FILES:
            content = FILES[commit, relative]
            item = {"path": path, "gitObjectType": "blob", "content": content, "contentMetadata": {"isBinary": False}}
        else:
            return httpx.Response(404, json={"message": f"TF401174: The item '{path}' could not be found"})
        return httpx.Response(200, json={"count": 1, "value": [item]} if self.wrap_items else item)

    def item_requests(self) -> list[tuple[str, str]]:
        return [
            (request.url.params["versionDescriptor.version"], request.url.params["path"])
            for request in self.requests
            if request.url.path.endswith("/items")
        ]


@contextmanager
def fetched(fake: FakeServer) -> Iterator[tuple[AzureDevOpsPlatform, object]]:
    with AzureDevOpsPlatform.from_settings(settings(), httpx.MockTransport(fake)) as platform:
        yield platform, platform.fetch_build(812)


def change_of(record, path: str):
    return next(change for change in record.changes if change.path == path)


# ---------- the changed files ----------


def test_changed_files_are_listed_without_downloading_any_file():
    fake = FakeServer()

    with fetched(fake) as (_, build_data):
        record = build_data.to_record()

    assert [(change.path, change.old_path, change.change_type) for change in record.changes] == EXPECTED_FILES
    assert not any(change.loaded for change in record.changes)
    assert fake.item_requests() == []
    assert record.info.target_branch == "refs/heads/dev"
    assert record.changes_note is None


def test_changed_files_are_read_page_by_page():
    fake = FakeServer(page_size=2)

    with fetched(fake) as (_, build_data):
        record = build_data.to_record()

    assert [change.path for change in record.changes] == [path for path, _, _ in EXPECTED_FILES]
    skips = [request.url.params["$skip"] for request in fake.requests if request.url.path.endswith("/changes")]
    assert skips == ["0", "2", "4", "6"]


def test_every_request_is_a_get_with_api_version_7_0():
    fake = FakeServer()

    with fetched(fake) as (_, build_data):
        record = build_data.to_record()
        record.with_lines(change_of(record, RENAMED))

    for request in fake.requests:
        assert request.method == "GET"
        assert request.url.params["api-version"] == "7.0"


# ---------- one file's diff ----------


def test_a_diff_compares_the_target_branch_with_the_built_merge_commit():
    fake = FakeServer()

    with fetched(fake) as (_, build_data):
        record = build_data.to_record()
        change = record.with_lines(change_of(record, RENAMED))

    assert fake.item_requests() == [(TARGET, f"/{OLD_NAME}"), (BUILT, f"/{RENAMED}")]
    assert (change.path, change.old_path, change.change_type, change.loaded) == (RENAMED, OLD_NAME, "renamed", True)
    changed = [(line.kind, line.old_number, line.new_number, line.text) for line in change.hunks[0].lines]
    assert ("removed", 3, None, "    public class ExportJob") in changed
    assert ("added", None, 3, "    public class ExportTask") in changed


def test_each_file_is_downloaded_only_once():
    fake = FakeServer()

    with fetched(fake) as (_, build_data):
        record = build_data.to_record()
        first = record.with_lines(change_of(record, PROJECT))
        second = record.with_lines(change_of(record, PROJECT))

    assert first == second
    assert len(fake.item_requests()) == 2


def test_an_added_file_is_read_only_after_and_a_deleted_one_only_before():
    fake = FakeServer()

    with fetched(fake) as (_, build_data):
        record = build_data.to_record()
        added = record.with_lines(change_of(record, ADDED))
        deleted = record.with_lines(change_of(record, DELETED))

    assert fake.item_requests() == [(BUILT, f"/{ADDED}"), (TARGET, f"/{DELETED}")]
    assert (added.change_type, added.added, added.removed) == ("added", 3, 0)
    assert (deleted.change_type, deleted.added, deleted.removed) == ("deleted", 0, 1)


def test_secrets_in_changed_files_are_redacted_and_crlf_is_handled():
    fake = FakeServer()

    with fetched(fake) as (_, build_data):
        record = build_data.to_record()
        change = record.with_lines(change_of(record, PROJECT))

    texts = [line.text for hunk in change.hunks for line in hunk.lines]
    assert SECRET not in "".join(texts)
    assert any("Password=[REDACTED" in text for text in texts)
    assert not any(text.endswith("\r") for text in texts)
    assert (change.added, change.removed) == (1, 1)


def test_a_key_file_is_never_downloaded():
    fake = FakeServer()

    with fetched(fake) as (_, build_data):
        record = build_data.to_record()
        change = record.with_lines(change_of(record, KEY_FILE))

    assert change.note == SECRET_FILE_NOTE
    assert fake.item_requests() == []


def test_a_binary_file_has_no_lines():
    with fetched(FakeServer()) as (_, build_data):
        record = build_data.to_record()
        change = record.with_lines(change_of(record, IMAGE))

    assert change.binary
    assert change.hunks == ()


def test_a_file_over_the_size_limit_gets_a_note(monkeypatch):
    monkeypatch.setattr("whyred.platforms.azure_devops_repo.MAX_FILE_BYTES", 50)

    with fetched(FakeServer()) as (_, build_data):
        record = build_data.to_record()
        change = record.with_lines(change_of(record, PROJECT))

    assert "bigger than 50 bytes" in change.note
    assert change.hunks == ()


def test_an_item_wrapped_in_a_value_list_is_read_too():
    with fetched(FakeServer(wrap_items=True)) as (_, build_data):
        record = build_data.to_record()
        change = record.with_lines(change_of(record, RENAMED))

    assert (change.added, change.removed) == (1, 1)


# ---------- which commits ----------


def test_a_pull_request_that_changed_after_the_build_uses_its_newest_merge_and_says_so():
    fake = FakeServer(lastMergeCommit={"commitId": NEWER})

    with fetched(fake) as (_, build_data):
        record = build_data.to_record()
        record.with_lines(change_of(record, RENAMED))

    assert record.changes_note == CHANGED_AFTER_BUILD
    assert fake.item_requests() == [(TARGET, f"/{OLD_NAME}"), (NEWER, f"/{RENAMED}")]


def test_without_a_merge_commit_the_branch_is_compared_with_where_it_started():
    fake = FakeServer(lastMergeCommit=None, lastMergeTargetCommit=None)

    with fetched(fake) as (_, build_data):
        record = build_data.to_record()
        record.with_lines(change_of(record, RENAMED))

    assert record.changes_note == NO_MERGE_COMMIT
    assert fake.item_requests() == [(COMMON, f"/{OLD_NAME}"), (SOURCE, f"/{RENAMED}")]


def test_a_pull_request_that_cannot_be_read_becomes_a_warning():
    fake = FakeServer()
    fake.failing["git/pullrequests/57"] = 401

    with fetched(fake) as (platform, build_data):
        record = build_data.to_record()

    assert record.changes is None
    assert record.jobs
    assert len(platform.warnings) == 1
    assert "Code (Read)" in platform.warnings[0]


def test_a_branch_build_has_repository_files_but_no_changes():
    fake = FakeServer()
    fake.build.update(sourceBranch="refs/heads/dev", reason="individualCI")

    with fetched(fake) as (_, build_data):
        record = build_data.to_record()

    assert record.changes is None
    assert record.sources is not None
    assert not any("pullrequests" in request.url.path.lower() for request in fake.requests)


# ---------- repository files ----------


def test_read_repo_file_reads_the_built_commit_once():
    fake = FakeServer()

    with fetched(fake) as (_, build_data):
        tools = RepoTools(build_data.to_record(), LogBudget(1_000_000))
        first = tools.read_repo_file(CONTROLLER)
        second = tools.read_repo_file(CONTROLLER)

    assert first == second
    assert first.splitlines()[0] == f"{CONTROLLER}, lines 1-3 of 3:"
    assert "3 | var job = new ExportJob();" in first
    assert fake.item_requests() == [(BUILT, f"/{CONTROLLER}")]


def test_a_missing_repo_file_is_reported_to_the_agent():
    with fetched(FakeServer()) as (_, build_data):
        result = RepoTools(build_data.to_record(), LogBudget(1_000_000)).read_repo_file("src/Missing.cs")

    assert "does not exist at this commit" in result


def test_a_server_error_while_reading_a_file_is_reported_to_the_agent():
    fake = FakeServer()
    fake.failing[REPO_PREFIX + "items"] = 500

    with fetched(fake) as (_, build_data):
        result = RepoTools(build_data.to_record(), LogBudget(1_000_000)).read_repo_file(CONTROLLER)

    assert result.startswith("read_repo_file: ")
    assert "could not be read from the server" in result


# ---------- the agent's tool ----------


def test_get_pr_diff_lists_files_without_counts_then_loads_one():
    fake = FakeServer()

    with fetched(fake) as (_, build_data):
        tools = RepoTools(build_data.to_record(), LogBudget(1_000_000))
        listing = tools.get_pr_diff()
        diff = tools.get_pr_diff(OLD_NAME)

    assert listing.splitlines()[:2] == [
        "Pull request 57 changes 6 file(s):",
        f"  renamed  {OLD_NAME} -> {RENAMED}",
    ]
    assert diff.splitlines()[0] == f"{OLD_NAME} -> {RENAMED}, renamed (+1 -1):"
    assert "+       3 |     public class ExportTask" in diff


def test_get_pr_diff_shows_the_note_when_the_pull_request_changed():
    with fetched(FakeServer(lastMergeCommit={"commitId": NEWER})) as (_, build_data):
        listing = RepoTools(build_data.to_record(), LogBudget(1_000_000)).get_pr_diff()

    assert listing.splitlines()[0] == f"Note: {CHANGED_AFTER_BUILD}"


# ---------- saved folders ----------


def test_a_saved_build_has_the_diff_and_loads_it_back(tmp_path):
    with fetched(FakeServer()) as (_, build_data):
        build_data.save(tmp_path)

    diff = (tmp_path / "pr.diff").read_text(encoding="utf-8")
    loaded = load_build_folder(tmp_path)
    assert SECRET not in diff
    assert [(change.path, change.old_path, change.change_type) for change in loaded.changes] == EXPECTED_FILES
    assert (change_of(loaded, RENAMED).added, change_of(loaded, RENAMED).removed) == (1, 1)
    assert change_of(loaded, KEY_FILE).note == SECRET_FILE_NOTE
    assert change_of(loaded, IMAGE).binary
    assert loaded.info.target_branch == "refs/heads/dev"


def test_a_saved_diff_keeps_only_the_first_files_lines(tmp_path, monkeypatch):
    monkeypatch.setattr("whyred.build.MAX_SAVED_DIFF_FILES", 1)
    fake = FakeServer()

    with fetched(fake) as (_, build_data):
        build_data.save(tmp_path)

    loaded = load_build_folder(tmp_path)
    assert change_of(loaded, RENAMED).added == 1
    assert change_of(loaded, PROJECT).note == NOT_SAVED_NOTE.format(max_files=1)
    assert len(fake.item_requests()) == 2


def test_a_saved_build_keeps_the_changes_note(tmp_path):
    with fetched(FakeServer(lastMergeCommit={"commitId": NEWER})) as (_, build_data):
        build_data.save(tmp_path)

    assert load_build_folder(tmp_path).changes_note == CHANGED_AFTER_BUILD


# ---------- the pipeline's YAML file ----------


@pytest.mark.parametrize("file_name", [PIPELINE, f"/{PIPELINE}", PIPELINE.replace("/", "\\")])
def test_the_pipeline_file_comes_from_the_build_definition(file_name):
    fake = FakeServer()
    fake.definition["process"]["yamlFilename"] = file_name

    with fetched(fake) as (platform, build_data):
        record = build_data.to_record()

    assert record.pipeline_file == PIPELINE
    assert platform.warnings == []


@pytest.mark.parametrize("definition", [None, {"id": 4, "process": {"type": 1}}])
def test_without_a_yaml_file_name_whyred_keeps_its_guess(definition):
    fake = FakeServer()
    fake.definition = definition

    with fetched(fake) as (platform, build_data):
        record = build_data.to_record()

    assert record.pipeline_file == "azure-pipelines.yml"
    assert platform.warnings == []


def test_a_definition_that_cannot_be_read_becomes_a_warning():
    fake = FakeServer()
    fake.failing["build/definitions/4"] = 401

    with fetched(fake) as (platform, build_data):
        record = build_data.to_record()

    assert record.pipeline_file == "azure-pipelines.yml"
    assert len(platform.warnings) == 1
    assert "YAML file name could not be read" in platform.warnings[0]


def test_a_saved_build_keeps_the_pipeline_file(tmp_path):
    with fetched(FakeServer()) as (_, build_data):
        build_data.save(tmp_path)

    assert load_build_folder(tmp_path).pipeline_file == PIPELINE


@pytest.fixture
def ado_env(monkeypatch):
    for name in ("SYSTEM_ACCESSTOKEN", "TF_BUILD", "WHYRED_MAX_DOWNLOAD_BYTES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WHYRED_ADO_COLLECTION_URL", COLLECTION)
    monkeypatch.setenv("WHYRED_ADO_PROJECT", "Sonic")
    monkeypatch.setenv("WHYRED_ADO_PAT", "pat-0123456789")
    monkeypatch.setattr("whyred.cli._load_env_file", lambda: None)
    return monkeypatch


def test_fetch_saves_pr_diff_and_says_how_many_files_changed(ado_env, tmp_path, capsys):
    exit_code = run_fetch(812, tmp_path / "out", httpx.MockTransport(FakeServer()))

    captured = capsys.readouterr()
    assert exit_code == 0
    assert (tmp_path / "out" / "pr.diff").is_file()
    assert "Pull request changes: 6 file(s)" in captured.out
    assert "6 changed file(s) in pr.diff" in captured.err


def test_fetch_warns_when_the_pull_request_cannot_be_read(ado_env, tmp_path, capsys):
    fake = FakeServer()
    fake.failing["git/pullrequests/57"] = 403

    exit_code = run_fetch(812, tmp_path / "out", httpx.MockTransport(fake))

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "whyred fetch: warning: the pull request's changes could not be read" in captured.err
    assert not (tmp_path / "out" / "pr.diff").exists()
