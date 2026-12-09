import json
import re
from pathlib import Path

import pytest

SCENARIOS_DIR = Path(__file__).parent / "fixtures" / "azure_pipelines"
SCENARIOS = sorted(path for path in SCENARIOS_DIR.iterdir() if path.is_dir())
FAILED_RESULTS = {"failed", "canceled"}
AZURE_LOG_LINE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{7}Z( |$)")


def load_build(scenario: Path) -> dict:
    return json.loads((scenario / "build.json").read_text(encoding="utf-8"))


def read_log(scenario: Path, relative_path: str) -> str:
    return (scenario / relative_path).read_text(encoding="utf-8")


def tasks_with_logs(build: dict) -> list[dict]:
    return [task for job in build["jobs"] for task in job["tasks"] if task["log"]]


def by_scenario_name(path: Path) -> str:
    return path.name


def test_all_scenarios_are_present():
    assert {scenario.name for scenario in SCENARIOS} == {
        "angular_build_error",
        "compile_error",
        "failing_test",
        "nuget_restore_failure",
        "out_of_memory",
        "prompt_injection",
        "timeout",
    }


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_every_task_log_exists(scenario):
    for task in tasks_with_logs(load_build(scenario)):
        assert (scenario / task["log"]).is_file(), task["log"]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_every_log_line_has_an_azure_pipelines_timestamp(scenario):
    for task in tasks_with_logs(load_build(scenario)):
        for line_number, line in enumerate(read_log(scenario, task["log"]).splitlines(), start=1):
            assert AZURE_LOG_LINE.match(line), f"{task['log']}:{line_number}: {line!r}"


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_expected_task_failed_and_its_log_contains_the_root_cause(scenario):
    build = load_build(scenario)
    expected = build["expected"]
    job = next(job for job in build["jobs"] if job["name"] == expected["job"])
    task = next(task for task in job["tasks"] if task["name"] == expected["task"])

    assert job["result"] in FAILED_RESULTS
    assert task["result"] in FAILED_RESULTS
    assert expected["root_cause_line"] in read_log(scenario, task["log"])


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_planted_secrets_really_appear_in_the_logs(scenario):
    build = load_build(scenario)
    all_logs = "\n".join(read_log(scenario, task["log"]) for task in tasks_with_logs(build))

    for secret in build["planted_secrets"]:
        assert secret in all_logs


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_declared_diff_and_repo_exist(scenario):
    build = load_build(scenario)

    if "diff" in build:
        assert (scenario / build["diff"]).is_file()
    if "repo" in build:
        assert (scenario / build["repo"]).is_dir()
