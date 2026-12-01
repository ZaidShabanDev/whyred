import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from whyred.logs import find_first_error, parse_log

SCENARIOS_DIR = Path(__file__).parent / "fixtures" / "azure_pipelines"
SCENARIOS = sorted(path for path in SCENARIOS_DIR.iterdir() if path.is_dir())


def by_scenario_name(path: Path) -> str:
    return path.name


def expected_and_failed_log(scenario: Path) -> tuple[dict, Path]:
    build = json.loads((scenario / "build.json").read_text(encoding="utf-8"))
    expected = build["expected"]
    job = next(job for job in build["jobs"] if job["name"] == expected["job"])
    task = next(task for task in job["tasks"] if task["name"] == expected["task"])
    return expected, scenario / task["log"]


def read_and_parse(log: Path):
    return parse_log(log.read_text(encoding="utf-8"))


def test_parse_splits_the_timestamp_from_the_text():
    lines = parse_log("2026-11-20T08:14:02.1180000Z ##[section]Starting: Initialize job\n")

    assert len(lines) == 1
    assert lines[0].number == 1
    assert lines[0].timestamp == datetime(2026, 11, 20, 8, 14, 2, 118000, tzinfo=timezone.utc)
    assert lines[0].text == "##[section]Starting: Initialize job"


def test_parse_keeps_blank_and_untimestamped_lines():
    lines = parse_log("2026-11-20T08:14:02.1180000Z\nplain line\n")

    assert [(line.number, line.text) for line in lines] == [(1, ""), (2, "plain line")]
    assert lines[1].timestamp is None


def test_parse_handles_crlf_and_strips_color_codes():
    lines = parse_log("first\r\n\x1b[31merror CS0103: boom\x1b[0m\r\n")

    assert [line.text for line in lines] == ["first", "error CS0103: boom"]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_parse_keeps_one_entry_per_file_line(scenario):
    for log in sorted((scenario / "logs").rglob("*.log")):
        text = log.read_text(encoding="utf-8")
        assert len(parse_log(text)) == len(text.splitlines()), log.name


@pytest.mark.parametrize("scenario", SCENARIOS, ids=by_scenario_name)
def test_finder_lands_on_the_root_cause(scenario):
    expected, log = expected_and_failed_log(scenario)

    finding = find_first_error(read_and_parse(log))

    assert finding is not None
    if expected["category"] == "timeout":
        assert finding.kind == "stall"
        assert any(expected["root_cause_line"] in line.text for line in finding.context)
    else:
        assert finding.kind == "error"
        assert expected["root_cause_line"] in finding.line.text


def test_stall_reason_states_how_long_the_log_was_silent():
    _, log = expected_and_failed_log(SCENARIOS_DIR / "timeout")

    finding = find_first_error(read_and_parse(log))

    assert "59 minutes" in finding.reason


def test_generic_failure_line_is_used_only_when_nothing_better_exists():
    finding = find_first_error(parse_log("##[section]Starting: Build\n##[error]Cmd.exe exited with code '1'.\n"))

    assert finding.kind == "generic"
    assert finding.line.number == 2


def test_warnings_are_not_errors():
    assert find_first_error(parse_log("warning CS0618: 'X' is obsolete\n##[warning]Something minor\n")) is None


def test_successful_task_log_has_no_finding():
    log = SCENARIOS_DIR / "compile_error" / "logs" / "build" / "01_initialize_job.log"

    assert find_first_error(read_and_parse(log)) is None


def test_context_holds_three_lines_on_each_side():
    _, log = expected_and_failed_log(SCENARIOS_DIR / "compile_error")

    finding = find_first_error(read_and_parse(log))

    assert [line.number for line in finding.context] == list(range(finding.line.number - 3, finding.line.number + 4))
