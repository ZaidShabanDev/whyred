import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from whyred import __version__
from whyred.agent import Investigation
from whyred.budget import CUT_NOTE
from whyred.cli import _load_env_file, main
from whyred.explanation import Explanation
from whyred.models import ModelCheck

SCENARIOS_DIR = Path(__file__).parent / "fixtures" / "azure_pipelines"


def planted_secrets(scenario: str) -> list[str]:
    build = json.loads((SCENARIOS_DIR / scenario / "build.json").read_text(encoding="utf-8"))
    return build["planted_secrets"]


def test_version_flag_prints_name_and_version(capsys):
    exit_code = main(["--version"])

    assert exit_code == 0
    assert capsys.readouterr().out == f"whyred {__version__}\n"


def test_no_arguments_prints_help(capsys):
    exit_code = main([])

    assert exit_code == 0
    assert "usage: whyred" in capsys.readouterr().out


def test_unknown_option_exits_with_usage_error():
    with pytest.raises(SystemExit) as exit_info:
        main(["--not-an-option"])

    assert exit_info.value.code == 2


def test_module_runs_as_a_script():
    result = subprocess.run(
        [sys.executable, "-m", "whyred.cli", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == f"whyred {__version__}"


@pytest.fixture
def env_file_in_cwd(monkeypatch, tmp_path):
    """A .env in the current folder that sets WHYRED_TEST_FROM_ENV_FILE; the variable is removed after the test."""
    (tmp_path / ".env").write_text("WHYRED_TEST_FROM_ENV_FILE=from-env-file\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    # setenv first, so monkeypatch removes the value load_dotenv writes when the test ends.
    monkeypatch.setenv("WHYRED_TEST_FROM_ENV_FILE", "placeholder")
    monkeypatch.delenv("WHYRED_TEST_FROM_ENV_FILE")
    monkeypatch.delenv("TF_BUILD", raising=False)
    return monkeypatch


def test_env_file_is_read_outside_a_pipeline(env_file_in_cwd):
    _load_env_file()

    assert os.environ.get("WHYRED_TEST_FROM_ENV_FILE") == "from-env-file"


def test_env_file_is_never_read_inside_a_pipeline(env_file_in_cwd):
    env_file_in_cwd.setenv("TF_BUILD", "True")

    _load_env_file()

    assert "WHYRED_TEST_FROM_ENV_FILE" not in os.environ


def test_redact_file_writes_a_clean_copy_and_reports_counts(tmp_path, capsys):
    log = SCENARIOS_DIR / "angular_build_error" / "logs" / "build_frontend" / "03_print_environment.log"
    output = tmp_path / "redacted.log"

    exit_code = main(["redact", str(log), "--output", str(output)])

    redacted = output.read_text(encoding="utf-8")
    assert exit_code == 0
    assert "AWS_DEFAULT_REGION=eu-central-1" in redacted
    for secret in planted_secrets("angular_build_error"):
        assert secret not in redacted
    assert "2 secret(s) hidden" in capsys.readouterr().err


def test_redact_file_without_output_prints_to_stdout(capsys):
    log = SCENARIOS_DIR / "nuget_restore_failure" / "logs" / "build" / "03_add_internal_feed.log"

    exit_code = main(["redact", str(log)])

    printed = capsys.readouterr().out
    assert exit_code == 0
    assert "-Password [REDACTED:azure_devops_pat]" in printed
    for secret in planted_secrets("nuget_restore_failure"):
        assert secret not in printed


def test_redact_folder_keeps_the_structure_and_hides_secrets(tmp_path, capsys):
    source = SCENARIOS_DIR / "compile_error" / "logs"
    output = tmp_path / "redacted"

    exit_code = main(["redact", str(source), "--output", str(output)])

    assert exit_code == 0
    for original in source.rglob("*.log"):
        copy = output / original.relative_to(source)
        assert copy.is_file(), copy
        for secret in planted_secrets("compile_error"):
            assert secret not in copy.read_text(encoding="utf-8")
    assert "Redacted 5 file(s)" in capsys.readouterr().err


def test_redact_folder_requires_output(capsys):
    exit_code = main(["redact", str(SCENARIOS_DIR / "compile_error" / "logs")])

    assert exit_code == 2
    assert "--output is required" in capsys.readouterr().err


def test_redact_refuses_to_overwrite_its_input(tmp_path, capsys):
    log = tmp_path / "build.log"
    log.write_text("hello\n", encoding="utf-8")

    exit_code = main(["redact", str(log), "--output", str(log)])

    assert exit_code == 2
    assert log.read_text(encoding="utf-8") == "hello\n"
    assert "must be different" in capsys.readouterr().err


def test_explain_points_at_the_compiler_error(capsys):
    log = SCENARIOS_DIR / "compile_error" / "logs" / "build" / "05_build_solution.log"
    error_line_number = next(
        number for number, line in enumerate(log.read_text(encoding="utf-8").splitlines(), start=1)
        if "error CS0246" in line
    )

    exit_code = main(["explain", "--log", str(log)])

    printed = capsys.readouterr().out
    assert exit_code == 0
    assert f"Found   C# / VB / F# compiler error (line {error_line_number})" in printed
    assert "When    09:02:31 UTC, 10.5 s into the task" in printed
    assert f"> {error_line_number} | " in printed
    assert "error CS0246" in printed


def test_explain_shows_how_long_a_stalled_step_was_silent(capsys):
    log = SCENARIOS_DIR / "timeout" / "logs" / "integration_tests" / "03_run_integration_tests.log"

    exit_code = main(["explain", "--log", str(log)])

    printed = capsys.readouterr().out
    assert exit_code == 0
    assert "Found   no output, likely a hang or timeout" in printed
    assert "When    02:00:31 UTC, then silent for 59 min 28 s until 02:59:58 UTC" in printed


def test_explain_reports_a_clean_log(capsys):
    log = SCENARIOS_DIR / "compile_error" / "logs" / "build" / "01_initialize_job.log"

    exit_code = main(["explain", "--log", str(log)])

    assert exit_code == 0
    assert "no error line found" in capsys.readouterr().out


def test_explain_missing_log_fails_clearly(tmp_path, capsys):
    exit_code = main(["explain", "--log", str(tmp_path / "missing.log")])

    assert exit_code == 1
    assert "is not a file" in capsys.readouterr().err


@pytest.fixture
def model_env(monkeypatch):
    """A clean, known environment for check-model; the local .env file is not read."""
    for name in (
        "WHYRED_PROVIDER",
        "WHYRED_MODEL_ID",
        "ANTHROPIC_API_KEY",
        "WHYRED_MAX_TOOL_CALLS",
        "WHYRED_MAX_LOG_BYTES",
        "WHYRED_TIMEOUT_SECONDS",
        "WHYRED_MAX_TOTAL_TOKENS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_REGION", "eu-central-1")
    monkeypatch.setattr("whyred.cli._load_env_file", lambda: None)
    return monkeypatch


def test_check_model_prints_reply_time_and_tokens(model_env, capsys):
    model_env.setattr(
        "whyred.cli.check_model",
        lambda settings: ModelCheck(reply="whyred model check OK", seconds=1.84, input_tokens=21, output_tokens=9),
    )

    exit_code = main(["check-model"])

    printed = capsys.readouterr().out
    assert exit_code == 0
    assert "Provider  bedrock (region eu-central-1)" in printed
    assert "Reply     whyred model check OK" in printed
    assert "Time      1.8 s" in printed
    assert "Tokens    21 in, 9 out" in printed


def test_check_model_explains_provider_errors(model_env, capsys):
    def fail(settings):
        raise RuntimeError("Unable to locate credentials")

    model_env.setattr("whyred.cli.check_model", fail)

    exit_code = main(["check-model"])

    error = capsys.readouterr().err
    assert exit_code == 1
    assert "RuntimeError: Unable to locate credentials" in error
    assert "aws login" in error


def test_check_model_rejects_bad_settings(model_env, capsys):
    model_env.setenv("WHYRED_PROVIDER", "openai")

    exit_code = main(["check-model"])

    assert exit_code == 2
    assert "WHYRED_PROVIDER" in capsys.readouterr().err


def test_redact_missing_path_fails_clearly(tmp_path, capsys):
    exit_code = main(["redact", str(tmp_path / "missing.log")])

    assert exit_code == 1
    assert "does not exist" in capsys.readouterr().err


def inspect_compile_error(*options: str) -> int:
    return main(["inspect", "--build", str(SCENARIOS_DIR / "compile_error"), *options])


def test_inspect_prints_the_job_list_and_the_bytes_used(model_env, capsys):
    exit_code = inspect_compile_error()

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "[log 5] Build solution: failed, 71 lines" in captured.out
    assert "First guess of the no-AI finder" in captured.out
    assert "Log bytes used: " in captured.err
    assert " of 200000" in captured.err


def test_inspect_searches_one_log(model_env, capsys):
    exit_code = inspect_compile_error("--log", "5", "--search", "OrderExporter")

    assert exit_code == 0
    assert "> 44 | 09:02:31 | " in capsys.readouterr().out


def test_inspect_searches_every_log_without_a_log_id(model_env, capsys):
    exit_code = inspect_compile_error("--search", "error|warning")

    assert exit_code == 0
    assert 'Search for "error | warning" (plain text, case ignored) in every log' in capsys.readouterr().out


def test_inspect_reads_a_line_range(model_env, capsys):
    exit_code = inspect_compile_error("--log", "5", "--lines", "44-45")

    assert exit_code == 0
    assert capsys.readouterr().out.splitlines()[1] == "log 5 (Build solution, job Build), lines 44-45 of 71:"


def test_inspect_log_alone_reads_from_the_first_line(model_env, capsys):
    exit_code = inspect_compile_error("--log", "5")

    assert exit_code == 0
    assert capsys.readouterr().out.splitlines()[1] == "log 5 (Build solution, job Build), lines 1-71 of 71:"


def test_inspect_shows_the_data_markers_the_agent_sees(model_env, capsys):
    exit_code = inspect_compile_error("--log", "5", "--lines", "44-45")

    lines = capsys.readouterr().out.splitlines()
    assert exit_code == 0
    assert re.fullmatch(r"<build-data-[0-9a-f]{16}>", lines[0])
    assert lines[-1] == "</" + lines[0][1:]


def test_inspect_uses_the_byte_budget_from_settings(model_env, capsys):
    model_env.setenv("WHYRED_MAX_LOG_BYTES", "100")

    exit_code = inspect_compile_error()

    captured = capsys.readouterr()
    assert exit_code == 0
    assert CUT_NOTE in captured.out
    assert "Log bytes used: 100 of 100" in captured.err


def test_inspect_lines_needs_a_log(model_env, capsys):
    exit_code = inspect_compile_error("--lines", "1-5")

    assert exit_code == 2
    assert "--lines needs --log" in capsys.readouterr().err


@pytest.mark.parametrize("options", [["--lines", "abc"], ["--lines", "5"], ["--search", "x", "--lines", "1-5"]])
def test_inspect_rejects_bad_options(options):
    with pytest.raises(SystemExit) as exit_info:
        inspect_compile_error("--log", "1", *options)

    assert exit_info.value.code == 2


def test_inspect_diff_lists_the_changed_files(model_env, capsys):
    exit_code = inspect_compile_error("--diff")

    lines = capsys.readouterr().out.splitlines()
    assert exit_code == 0
    assert lines[1] == "Pull request 43 changes 2 file(s):"
    assert lines[2] == (
        "  renamed  Contoso.Core/Orders/OrderExporter.cs -> Contoso.Core/Orders/OrderExportService.cs (+2 -2)"
    )
    assert lines[3] == "  modified Contoso.Core/Contoso.Core.csproj (+1 -1)"


def test_inspect_diff_with_a_path_shows_that_files_changes(model_env, capsys):
    exit_code = inspect_compile_error("--diff", "Contoso.Core/Orders/OrderExporter.cs")

    printed = capsys.readouterr().out
    assert exit_code == 0
    assert "OrderExporter.cs -> Contoso.Core/Orders/OrderExportService.cs, renamed (+2 -2):" in printed
    assert "@@ -6,9 +6,9 @@" in printed
    assert "public class OrderExportService" in printed


def test_inspect_reads_a_repository_file(model_env, capsys):
    exit_code = inspect_compile_error("--file", "Contoso.Web/Controllers/OrderController.cs", "--lines", "28-30")

    lines = capsys.readouterr().out.splitlines()
    assert exit_code == 0
    assert lines[1] == "Contoso.Web/Controllers/OrderController.cs, lines 28-30 of 34:"
    assert lines[3] == "29 |             var exporter = new OrderExporter(_db);"


def test_inspect_file_alone_reads_from_the_first_line(model_env, capsys):
    exit_code = inspect_compile_error("--file", "Contoso.Web\\Controllers\\OrderController.cs")

    assert exit_code == 0
    assert capsys.readouterr().out.splitlines()[1] == "Contoso.Web/Controllers/OrderController.cs, lines 1-34 of 34:"


@pytest.mark.parametrize(
    "options, message",
    [
        (["--file", "a.cs", "--search", "x"], "--search works on logs"),
        (["--log", "5", "--diff"], "--diff takes a path of its own"),
        (["--file", "a.cs", "--diff"], "--diff takes a path of its own"),
    ],
)
def test_inspect_rejects_options_that_do_not_go_together(model_env, capsys, options, message):
    exit_code = inspect_compile_error(*options)

    assert exit_code == 2
    assert message in capsys.readouterr().err


def test_inspect_missing_build_fails_clearly(model_env, tmp_path, capsys):
    exit_code = main(["inspect", "--build", str(tmp_path / "missing")])

    assert exit_code == 1
    assert "build.json not found" in capsys.readouterr().err


EXPLANATIONS_DIR = Path(__file__).parent / "fixtures" / "explanations"


def render_compile_error(explanation: Path) -> int:
    return main(["render", "--build", str(SCENARIOS_DIR / "compile_error"), "--explanation", str(explanation)])


def test_render_prints_the_pull_request_comment(capsys):
    exit_code = render_compile_error(EXPLANATIONS_DIR / "compile_error_high.json")

    printed = capsys.readouterr().out
    assert exit_code == 0
    assert printed.startswith("## Build 20261120.7 failed: compile error\n")
    assert "**Confidence:** High" in printed
    assert "44 | 09:02:31 | " in printed


def test_render_rejects_an_explanation_that_breaks_the_rules(tmp_path, capsys):
    explanation = tmp_path / "explanation.json"
    values = json.loads((EXPLANATIONS_DIR / "timeout_low.json").read_text(encoding="utf-8"))
    del values["not_sure"]
    explanation.write_text(json.dumps(values), encoding="utf-8")

    exit_code = render_compile_error(explanation)

    error = capsys.readouterr().err
    assert exit_code == 1
    assert "does not match the Explanation model" in error
    assert "fill not_sure" in error


def test_render_rejects_invalid_json(tmp_path, capsys):
    explanation = tmp_path / "explanation.json"
    explanation.write_text("{not json", encoding="utf-8")

    exit_code = render_compile_error(explanation)

    assert exit_code == 1
    assert "does not match the Explanation model" in capsys.readouterr().err


def test_render_missing_explanation_fails_clearly(tmp_path, capsys):
    exit_code = render_compile_error(tmp_path / "missing.json")

    assert exit_code == 1
    assert "is not a file" in capsys.readouterr().err


def sample_investigation(**changes) -> Investigation:
    explanation = Explanation.model_validate_json(
        (EXPLANATIONS_DIR / "compile_error_high.json").read_text(encoding="utf-8")
    )
    values = {
        "explanation": explanation,
        "answered_by_ai": True,
        "stop_reason": "end_turn",
        "tool_calls": 3,
        "tool_calls_refused": 0,
        "log_bytes": 4321,
        "input_tokens": 12000,
        "output_tokens": 800,
        "seconds": 21.37,
    }
    values.update(changes)
    return Investigation(**values)


def explain_compile_error() -> int:
    return main(["explain", "--build", str(SCENARIOS_DIR / "compile_error")])


def test_explain_build_prints_the_comment_and_run_details(model_env, capsys):
    seen = {}

    def fake_investigate(build, settings):
        seen["build"] = build
        return sample_investigation()

    model_env.setattr("whyred.cli.investigate", fake_investigate)

    exit_code = explain_compile_error()

    captured = capsys.readouterr()
    assert exit_code == 0
    assert seen["build"].info.build_number == "20261120.7"
    assert captured.out.startswith("## Build 20261120.7 failed: compile error\n")
    assert "Answer     AI" in captured.err
    assert "Stopped    answered" in captured.err
    assert "Tool calls 3 of 20" in captured.err
    assert "Log bytes  4321 of 200000" in captured.err
    assert "Tokens     12000 in, 800 out (limit 1000000 in total)" in captured.err
    assert "Time       21.4 s of 180 s" in captured.err


def test_explain_build_shows_cached_tokens(model_env, capsys):
    investigation = sample_investigation(cache_read_tokens=30000, cache_write_tokens=5000)
    model_env.setattr("whyred.cli.investigate", lambda build, settings: investigation)

    explain_compile_error()

    assert (
        "Tokens     12000 in, 800 out, 30000 read from cache, 5000 written to cache (limit 1000000 in total)"
        in capsys.readouterr().err
    )


def test_explain_build_says_when_the_answer_is_the_fallback(model_env, capsys):
    investigation = sample_investigation(answered_by_ai=False, stop_reason="cancelled", tool_calls_refused=2)
    model_env.setattr("whyred.cli.investigate", lambda build, settings: investigation)

    exit_code = explain_compile_error()

    error = capsys.readouterr().err
    assert exit_code == 0
    assert "Answer     no-AI fallback" in error
    assert "Stopped    cancelled" in error
    assert "Tool calls 3 of 20, 2 refused" in error


def test_explain_build_lists_why_the_answers_were_rejected(model_env, capsys):
    investigation = sample_investigation(
        answered_by_ai=False,
        stop_reason="limit_structured_output_attempts",
        rejected_answers=("Field 'evidence -> 0': too many lines", "Field 'summary': too long"),
    )
    model_env.setattr("whyred.cli.investigate", lambda build, settings: investigation)

    explain_compile_error()

    error = capsys.readouterr().err
    assert "Rejected 1 Field 'evidence -> 0': too many lines\nRejected 2 Field 'summary': too long\n---" in error


def test_rejection_reasons_cannot_run_logging_commands_in_a_pipeline(model_env, capsys):
    investigation = sample_investigation(rejected_answers=("path ##vso[task.setvariable variable=x]1 does not exist",))
    model_env.setattr("whyred.cli.investigate", lambda build, settings: investigation)
    model_env.setenv("TF_BUILD", "True")

    explain_compile_error()

    error = capsys.readouterr().err
    assert "##vso[" not in error
    assert "Rejected 1 path ## vso[task.setvariable" in error


def test_explain_build_explains_provider_errors(model_env, capsys):
    def fail(build, settings):
        raise RuntimeError("Unable to locate credentials")

    model_env.setattr("whyred.cli.investigate", fail)

    exit_code = explain_compile_error()

    error = capsys.readouterr().err
    assert exit_code == 1
    assert "RuntimeError: Unable to locate credentials" in error
    assert "aws login" in error


def test_explain_build_missing_folder_fails_clearly(model_env, tmp_path, capsys):
    exit_code = main(["explain", "--build", str(tmp_path / "missing")])

    assert exit_code == 1
    assert "build.json not found" in capsys.readouterr().err


def test_explain_build_takes_a_diff_and_a_repository_folder(model_env, capsys):
    seen = {}

    def fake_investigate(build, settings):
        seen["build"] = build
        return sample_investigation()

    model_env.setattr("whyred.cli.investigate", fake_investigate)
    compile_error = SCENARIOS_DIR / "compile_error"

    exit_code = main([
        "explain",
        "--build", str(SCENARIOS_DIR / "failing_test"),
        "--diff", str(compile_error / "pr.diff"),
        "--repo-dir", str(compile_error / "repo"),
    ])

    assert exit_code == 0
    assert [change.path for change in seen["build"].changes] == [
        "Contoso.Core/Orders/OrderExportService.cs",
        "Contoso.Core/Contoso.Core.csproj",
    ]
    assert seen["build"].sources.read("azure-pipelines.yml", 10_000) is not None
    assert seen["build"].pipeline_file == "azure-pipelines.yml"


def test_explain_build_with_a_missing_repository_folder_fails_clearly(model_env, tmp_path, capsys):
    exit_code = main(["explain", "--build", str(SCENARIOS_DIR / "compile_error"), "--repo-dir", str(tmp_path / "no")])

    assert exit_code == 1
    assert "repository folder" in capsys.readouterr().err


def test_explain_log_does_not_take_a_diff(capsys):
    log = SCENARIOS_DIR / "compile_error" / "logs" / "build" / "05_build_solution.log"

    exit_code = main(["explain", "--log", str(log), "--diff", "pr.diff"])

    assert exit_code == 2
    assert "--diff and --repo-dir work with --build only" in capsys.readouterr().err


@pytest.mark.parametrize("options", [[], ["--log", "a.log", "--build", "folder"]])
def test_explain_needs_exactly_one_of_log_or_build(options):
    with pytest.raises(SystemExit) as exit_info:
        main(["explain", *options])

    assert exit_info.value.code == 2
