import json
import subprocess
import sys
from pathlib import Path

import pytest

from whyred import __version__
from whyred.cli import main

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


def test_redact_missing_path_fails_clearly(tmp_path, capsys):
    exit_code = main(["redact", str(tmp_path / "missing.log")])

    assert exit_code == 1
    assert "does not exist" in capsys.readouterr().err
