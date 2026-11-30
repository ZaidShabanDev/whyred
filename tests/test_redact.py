import json
from pathlib import Path

import pytest

from whyred.redact import redact

FIXTURES = Path(__file__).parent / "fixtures"
CASES = json.loads((FIXTURES / "redaction_cases.json").read_text(encoding="utf-8"))
SCENARIOS = sorted(path for path in (FIXTURES / "azure_pipelines").iterdir() if path.is_dir())


def load_build(scenario: Path) -> dict:
    return json.loads((scenario / "build.json").read_text(encoding="utf-8"))


def scenario_logs(scenario: Path) -> list[Path]:
    return sorted((scenario / "logs").rglob("*.log"))


def by_case_id(case: dict) -> str:
    return case["id"]


def by_scenario_name(path: Path) -> str:
    return path.name


@pytest.mark.parametrize("case", CASES["secret_cases"], ids=by_case_id)
def test_secret_is_replaced_and_its_context_is_kept(case):
    result = redact(case["input"])

    assert case["secret"] not in result.text
    assert result.text == case["expected"]


@pytest.mark.parametrize("line", CASES["safe_lines"])
def test_safe_line_is_not_changed(line):
    result = redact(line)

    assert result.text == line
    assert result.total == 0


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_no_planted_secret_survives_in_any_fixture_log(scenario):
    planted_secrets = load_build(scenario)["planted_secrets"]

    for log in scenario_logs(scenario):
        redacted = redact(log.read_text(encoding="utf-8")).text
        for secret in planted_secrets:
            assert secret not in redacted, f"{log.name} still contains a planted secret"


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_root_cause_line_survives_redaction(scenario):
    build = load_build(scenario)
    expected = build["expected"]
    job = next(job for job in build["jobs"] if job["name"] == expected["job"])
    task = next(task for task in job["tasks"] if task["name"] == expected["task"])

    redacted = redact((scenario / task["log"]).read_text(encoding="utf-8")).text

    assert expected["root_cause_line"] in redacted


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_redaction_keeps_the_line_count(scenario):
    for log in scenario_logs(scenario):
        text = log.read_text(encoding="utf-8")
        assert redact(text).text.count("\n") == text.count("\n"), log.name


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_redacting_twice_changes_nothing(scenario):
    for log in scenario_logs(scenario):
        once = redact(log.read_text(encoding="utf-8")).text
        twice = redact(once)

        assert twice.text == once, log.name
        assert twice.total == 0, log.name


def test_counts_name_each_rule_that_fired():
    log = FIXTURES / "azure_pipelines" / "angular_build_error" / "logs" / "build_frontend" / "03_print_environment.log"

    result = redact(log.read_text(encoding="utf-8"))

    assert result.counts == {"aws_access_key_id": 1, "aws_secret_access_key": 1}
    assert result.total == 2
