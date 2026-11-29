import subprocess
import sys

import pytest

from whyred import __version__
from whyred.cli import main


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
