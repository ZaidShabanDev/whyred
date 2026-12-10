import json
from pathlib import Path

import pytest

from whyred.build import DEFAULT_PIPELINE_FILE, MAX_DIFF_BYTES, BuildLoadError, BuildRecord, load_build_folder
from whyred.sources import read_source_file

SCENARIOS_DIR = Path(__file__).parent / "fixtures" / "azure_pipelines"
SCENARIOS = sorted(path for path in SCENARIOS_DIR.iterdir() if path.is_dir())


def by_scenario_name(path: Path) -> str:
    return path.name


def raw_build(scenario: Path) -> dict:
    return json.loads((scenario / "build.json").read_text(encoding="utf-8"))


def raw_tasks_with_logs(scenario: Path) -> list[dict]:
    return [task for job in raw_build(scenario)["jobs"] for task in job["tasks"] if task["log"]]


def all_texts(record: BuildRecord) -> str:
    info = record.info
    texts = [info.pipeline, info.build_number, info.reason, info.source_branch, info.target_branch, info.commit]
    for job in record.jobs:
        texts += [job.name, job.result, *(issue.message for issue in job.issues)]
        for task in job.tasks:
            texts += [task.name, task.result, *(issue.message for issue in task.issues)]
            if task.log is not None:
                texts += [line.text for line in task.log.lines]
    for change in record.changes or ():
        texts += [change.path, change.old_path, *(line.text for hunk in change.hunks for line in hunk.lines)]
    return "\n".join(text for text in texts if text)


def one_task_build(task: dict) -> list[dict]:
    return [{"name": "Build", "result": "failed", "issues": [], "tasks": [task]}]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_every_task_log_gets_a_numeric_id_in_task_order(scenario):
    record = load_build_folder(scenario)
    expected_tasks = raw_tasks_with_logs(scenario)

    assert [task.log.log_id for _, task in record.tasks_with_logs()] == list(range(1, len(expected_tasks) + 1))
    assert [task.name for _, task in record.tasks_with_logs()] == [task["name"] for task in expected_tasks]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_each_log_keeps_one_line_per_file_line(scenario):
    record = load_build_folder(scenario)

    for (_, task), raw_task in zip(record.tasks_with_logs(), raw_tasks_with_logs(scenario), strict=True):
        text = (scenario / raw_task["log"]).read_text(encoding="utf-8")
        assert len(task.log.lines) == len(text.splitlines()), raw_task["log"]


def test_skipped_task_has_no_log():
    skipped = load_build_folder(SCENARIOS_DIR / "compile_error").jobs[0].tasks[-1]

    assert (skipped.name, skipped.result, skipped.log) == ("Run unit tests", "skipped", None)


def test_build_info_is_loaded():
    info = load_build_folder(SCENARIOS_DIR / "compile_error").info

    assert (info.pipeline, info.build_number, info.reason) == ("Contoso.Web-CI", "20261120.7", "pullRequest")
    assert (info.source_branch, info.target_branch) == ("refs/pull/43/merge", "refs/heads/develop")
    assert info.pull_request_id == 43


def test_scheduled_build_has_no_pull_request():
    info = load_build_folder(SCENARIOS_DIR / "timeout").info

    assert info.pull_request_id is None
    assert info.target_branch is None


def test_task_for_log_finds_the_task_or_nothing():
    record = load_build_folder(SCENARIOS_DIR / "compile_error")

    job, task = record.task_for_log(5)
    assert (job.name, task.name) == ("Build", "Build solution")
    assert record.task_for_log(99) is None


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_no_planted_secret_survives_loading(scenario):
    texts = all_texts(load_build_folder(scenario))

    for secret in raw_build(scenario)["planted_secrets"]:
        assert secret not in texts


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_test_answers_are_never_loaded(scenario):
    raw = raw_build(scenario)
    texts = all_texts(load_build_folder(scenario))

    for answer in (raw["description"], raw["expected"]["summary"], raw["expected"]["fix"]):
        assert answer not in texts


def test_unknown_keys_are_ignored_so_answers_cannot_leak(make_build_folder):
    task = {"name": "Compile", "result": "failed", "log": None, "hint": "ANSWER-IN-TASK"}
    folder = make_build_folder(
        jobs=[{"name": "Build", "result": "failed", "notes": "ANSWER-IN-JOB", "tasks": [task]}],
        description="ANSWER-IN-DESCRIPTION",
        expected={"summary": "ANSWER-IN-EXPECTED"},
        planted_secrets=["ANSWER-IN-SECRETS"],
    )

    record = load_build_folder(folder)

    assert "ANSWER" not in repr(record)


def test_issue_messages_names_and_logs_are_redacted(make_build_folder):
    task = {
        "name": "Deploy --token abc123secretvalue",
        "result": "failed",
        "log": "logs/deploy.log",
        "issues": [{"type": "warning", "message": "Server=db01;Pwd=Hunter2-Secret;"}],
    }
    folder = make_build_folder(
        jobs=[
            {
                "name": "Build",
                "result": "failed",
                "issues": [{"type": "error", "message": "Login failed: Password=Hunter2-Secret;"}],
                "tasks": [task],
            }
        ],
        logs={"logs/deploy.log": "2026-11-20T09:00:00.0000000Z Connecting with Password=Hunter2-Secret\n"},
    )

    texts = all_texts(load_build_folder(folder))

    assert "Hunter2-Secret" not in texts
    assert "abc123secretvalue" not in texts
    assert "Pwd=[REDACTED:password]" in texts


def test_log_with_bom_and_crlf_is_read_cleanly(make_build_folder):
    folder = make_build_folder(jobs=one_task_build({"name": "Compile", "result": "failed", "log": "logs/a.log"}))
    (folder / "logs").mkdir()
    (folder / "logs" / "a.log").write_bytes("﻿line one\r\nline two\r\n".encode("utf-8"))

    _, task = load_build_folder(folder).task_for_log(1)

    assert [line.text for line in task.log.lines] == ["line one", "line two"]


def test_missing_build_json_fails_clearly(tmp_path):
    with pytest.raises(BuildLoadError, match="build.json not found"):
        load_build_folder(tmp_path)


def test_invalid_json_fails_clearly(tmp_path):
    (tmp_path / "build.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(BuildLoadError, match="not valid JSON"):
        load_build_folder(tmp_path)


def test_log_path_outside_the_folder_is_refused(make_build_folder):
    folder = make_build_folder(jobs=one_task_build({"name": "Compile", "result": "failed", "log": "../outside.log"}))
    (folder.parent / "outside.log").write_text("not part of the build\n", encoding="utf-8")

    with pytest.raises(BuildLoadError, match="points outside"):
        load_build_folder(folder)


def test_missing_log_file_fails_clearly(make_build_folder):
    folder = make_build_folder(jobs=one_task_build({"name": "Compile", "result": "failed", "log": "logs/missing.log"}))

    with pytest.raises(BuildLoadError, match="not found"):
        load_build_folder(folder)


def test_task_without_a_name_fails_clearly(make_build_folder):
    folder = make_build_folder(jobs=one_task_build({"result": "failed", "log": None}))

    with pytest.raises(BuildLoadError, match="'name' must be non-empty text"):
        load_build_folder(folder)


# ---------- pull request diff and repository files ----------

DIFF = "--- a/src/App.cs\n+++ b/src/App.cs\n@@ -1 +1 @@\n-old\n+new\n"


def build_with(make_build_folder, files: dict[str, str] | None = None, **keys):
    task = {"name": "Compile", "result": "failed", "log": "logs/1.log", "issues": []}
    return make_build_folder(one_task_build(task), {"logs/1.log": "boom\n", **(files or {})}, **keys)


def test_compile_error_loads_its_diff_repository_and_pipeline_file():
    record = load_build_folder(SCENARIOS_DIR / "compile_error")

    assert [change.change_type for change in record.changes] == ["renamed", "modified"]
    assert record.sources is not None
    assert record.pipeline_file == DEFAULT_PIPELINE_FILE


def test_a_build_without_diff_or_repository_has_neither(make_build_folder):
    record = load_build_folder(build_with(make_build_folder))

    assert (record.changes, record.sources, record.pipeline_file) == (None, None, None)


def test_pipeline_file_comes_from_build_json(make_build_folder):
    folder = build_with(make_build_folder, pipeline_file="build/ci.yml")

    assert load_build_folder(folder).pipeline_file == "build/ci.yml"


def test_diff_and_repo_dir_arguments_replace_build_json(make_build_folder, tmp_path):
    other_diff = tmp_path / "other.diff"
    other_diff.write_text(DIFF.replace("App.cs", "Other.cs"), encoding="utf-8")
    other_repo = tmp_path / "other_repo"
    other_repo.mkdir()
    (other_repo / "only_here.txt").write_text("hello\n", encoding="utf-8")
    folder = build_with(make_build_folder, {"pr.diff": DIFF}, diff="pr.diff")

    record = load_build_folder(folder, diff=other_diff, repo_dir=other_repo)

    assert [change.path for change in record.changes] == ["src/Other.cs"]
    assert read_source_file(record.sources, "only_here.txt").lines == ("hello",)


def test_secrets_in_the_diff_are_redacted(make_build_folder):
    diff = DIFF.replace("+new", '+  <add connectionString="Server=db;Password=Hunter2-Secret;" />')
    folder = build_with(make_build_folder, {"pr.diff": diff}, diff="pr.diff")

    texts = all_texts(load_build_folder(folder))

    assert "Hunter2-Secret" not in texts
    assert "[REDACTED:password]" in texts


@pytest.mark.parametrize("scenario", [path for path in SCENARIOS if (path / "repo").is_dir()], ids=by_scenario_name)
def test_no_planted_secret_survives_reading_repository_files(scenario):
    record = load_build_folder(scenario)
    repo = scenario / "repo"

    for path in repo.rglob("*"):
        if path.is_file():
            text = "\n".join(read_source_file(record.sources, path.relative_to(repo).as_posix()).lines)
            for secret in raw_build(scenario)["planted_secrets"]:
                assert secret not in text


@pytest.mark.parametrize("key", ["diff", "repo"])
def test_diff_and_repo_paths_outside_the_folder_are_refused(make_build_folder, key):
    folder = build_with(make_build_folder, **{key: "../outside"})

    with pytest.raises(BuildLoadError, match="points outside"):
        load_build_folder(folder)


@pytest.mark.parametrize("value", ["", 5])
def test_diff_path_must_be_text(make_build_folder, value):
    with pytest.raises(BuildLoadError, match="'diff' must be a relative path or null"):
        load_build_folder(build_with(make_build_folder, diff=value))


def test_missing_diff_file_fails_clearly(make_build_folder):
    with pytest.raises(BuildLoadError, match="diff file .* not found"):
        load_build_folder(build_with(make_build_folder, diff="missing.diff"))


def test_missing_repository_folder_fails_clearly(make_build_folder):
    with pytest.raises(BuildLoadError, match="repository folder .* not found"):
        load_build_folder(build_with(make_build_folder, repo="missing_repo"))


def test_a_too_big_diff_is_refused(make_build_folder, tmp_path):
    big_diff = tmp_path / "big.diff"
    big_diff.write_bytes(b"x" * (MAX_DIFF_BYTES + 1))

    with pytest.raises(BuildLoadError, match=f"reads diffs up to {MAX_DIFF_BYTES} bytes"):
        load_build_folder(build_with(make_build_folder), diff=big_diff)
