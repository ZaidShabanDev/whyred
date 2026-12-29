import argparse
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import httpx
from dotenv import find_dotenv, load_dotenv
from pydantic import ValidationError

from whyred import __version__
from whyred.agent import Investigation, investigate
from whyred.budget import LogBudget
from whyred.build import BuildLoadError, load_build_folder
from whyred.config import (
    AdoSettings,
    Settings,
    SettingsError,
    load_ado_settings,
    load_pipeline_build_id,
    load_settings,
)
from whyred.explanation import Explanation
from whyred.log_tools import MAX_LINES_PER_READ, LogTools
from whyred.logs import ErrorFinding, LogLine, find_first_error, parse_log
from whyred.models import check_model
from whyred.platforms.azure_devops import AzureDevOpsError, AzureDevOpsPlatform
from whyred.platforms.azure_devops_comments import disarm_logging_commands, save_build_summary
from whyred.platforms.base import PlatformError, PostedComment
from whyred.prompts import new_data_tag
from whyred.redact import RedactionResult, redact
from whyred.render import render_comment
from whyred.repo_tools import RepoTools
from whyred.run import RunResult, run_build

LOG_SUFFIXES = {".log", ".txt"}
DEFAULT_FETCH_DIR = "real_logs"
UNLIMITED_BYTES = 1_000_000_000


class InputFileError(ValueError):
    """A file given on the command line is missing or cannot be used."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="whyred",
        description="Explain why a CI pipeline failed.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="show the version and exit",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    explain_command = commands.add_parser(
        "explain",
        help="explain why a build failed (--build, with AI) or point at a log's error line (--log, no AI)",
        description=(
            "--build: the AI agent investigates a saved build folder and prints the pull request comment; "
            "run details go to stderr. --log: no AI; print one log's most specific error line with the lines "
            "around it. Both redact secrets first."
        ),
    )
    source = explain_command.add_mutually_exclusive_group(required=True)
    source.add_argument("--build", type=Path, help="a saved build folder with build.json (uses the AI model)")
    source.add_argument("--log", type=Path, help="one task log file (no AI)")
    explain_command.add_argument(
        "--diff", type=Path, help="the pull request as a unified diff file; replaces build.json's 'diff' (--build only)"
    )
    explain_command.add_argument(
        "--repo-dir", type=Path, help="the repository folder; replaces build.json's 'repo' (--build only)"
    )

    commands.add_parser(
        "check-model",
        help="send one test prompt to the configured AI model",
        description="Check that the model in your settings (.env or environment) answers, and show time and tokens.",
    )

    redact_command = commands.add_parser(
        "redact",
        help="remove secrets from a log file or a folder of logs",
        description="Write a copy of the log(s) with every secret replaced by [REDACTED:<type>].",
    )
    redact_command.add_argument("path", type=Path, help="a log file, or a folder of .log/.txt files")
    redact_command.add_argument(
        "--output",
        "-o",
        type=Path,
        help="where to write the result; required for a folder, stdout for a file if left out",
    )

    inspect_command = commands.add_parser(
        "inspect",
        help="show what the agent's tools return for a saved build",
        description=(
            "Load a saved build folder (build.json, its logs, diff and repository, redacted) and print one tool's "
            "result exactly as the agent sees it. Only --build: list_failed_jobs. --search: search_log. "
            "--log with --lines (or --log alone): read_log_range. --diff [PATH]: get_pr_diff. "
            "--file PATH with --lines (or alone): read_repo_file. Bytes used go to stderr."
        ),
    )
    inspect_command.add_argument("--build", type=Path, required=True, help="a saved build folder with build.json")
    target = inspect_command.add_mutually_exclusive_group()
    target.add_argument("--log", type=int, metavar="ID", help="a log ID from the job list")
    target.add_argument("--file", metavar="PATH", help="a repository file, e.g. src/App/Program.cs")
    lookup = inspect_command.add_mutually_exclusive_group()
    lookup.add_argument(
        "--search", metavar="TEXT", help='plain text to find; separate alternatives with |, e.g. "error|warning"'
    )
    lookup.add_argument(
        "--lines", type=_line_range, metavar="START-END", help="lines to read, e.g. 40-60; needs --log or --file"
    )
    lookup.add_argument(
        "--diff", nargs="?", const="", metavar="PATH", help="the pull request's changed files, or one file's changes"
    )

    fetch_command = commands.add_parser(
        "fetch",
        help="download a build from Azure DevOps Server into a local build folder (read-only)",
        description=(
            "Read one build (build, timeline and the logs of failed jobs) from Azure DevOps Server, redact it, and "
            "save it as a build folder that inspect, render and explain can read. Settings: WHYRED_ADO_* (.env)."
        ),
    )
    fetch_command.add_argument("--build-id", type=int, required=True, help="the build ID from the build's URL")
    fetch_command.add_argument(
        "--output", type=Path, help=f"where to save it; default: {DEFAULT_FETCH_DIR}/build_<ID> (git-ignored)"
    )

    render_command = commands.add_parser(
        "render",
        help="print the pull request comment for a saved build and an explanation file",
        description=(
            "Check an explanation JSON file against the Explanation model, then print the Markdown comment "
            "whyred would post. Evidence lines come from the saved build, redacted."
        ),
    )
    render_command.add_argument("--build", type=Path, required=True, help="a saved build folder with build.json")
    render_command.add_argument(
        "--explanation", type=Path, required=True, help="a JSON file shaped like the Explanation model"
    )

    post_command = commands.add_parser(
        "post",
        help="post whyred's comment on the build's pull request (dry run unless --send)",
        description=(
            "Render the comment like 'render' does, then create or update whyred's own thread on the build's pull "
            "request. Without a pull request, the comment goes to the build summary (only inside a pipeline). "
            "Without --send it only reads and says what it would do. No AI. Settings: WHYRED_ADO_* (.env)."
        ),
    )
    post_command.add_argument("--build-id", type=int, required=True, help="the build ID on the server")
    post_command.add_argument("--build", type=Path, required=True, help="a saved build folder with build.json")
    post_command.add_argument(
        "--explanation", type=Path, required=True, help="a JSON file shaped like the Explanation model"
    )
    post_command.add_argument(
        "--pull-request",
        type=int,
        metavar="ID",
        help="post on this pull request of the build's repository instead of the build's own (for testing)",
    )
    post_command.add_argument("--send", action="store_true", help="really post; without it nothing is written")

    run_command = commands.add_parser(
        "run",
        help="explain a failed build on Azure DevOps Server and post the comment (fetch, AI, post)",
        description=(
            "Read the build, let the AI agent find why it failed, and create or update whyred's comment on the "
            "build's pull request. Without a pull request, the comment goes to the build summary (only inside a "
            "pipeline). In a pipeline the build ID and the server come from the predefined variables, and a "
            "problem of whyred's own becomes a warning, never a failed step. Settings: WHYRED_* (.env)."
        ),
    )
    run_command.add_argument("--build-id", type=int, help="the build ID; default: BUILD_BUILDID, set in a pipeline")
    run_command.add_argument(
        "--dry-run", action="store_true", help="print the comment and what would be posted; write nothing"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the whyred command line and return the process exit code.

    argv excludes the program name; None reads the real command line.
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.version:
        print(f"whyred {__version__}")
        return 0

    if args.command == "explain":
        if args.log and (args.diff or args.repo_dir):
            return _fail("explain", "--diff and --repo-dir work with --build only")
        return run_explain(args.log) if args.log else run_investigation(args.build, args.diff, args.repo_dir)
    if args.command == "check-model":
        return run_check_model()
    if args.command == "redact":
        return run_redact(args.path, args.output)
    if args.command == "inspect":
        return run_inspect(args.build, args.log, args.search, args.lines, args.diff, args.file)
    if args.command == "render":
        return run_render(args.build, args.explanation)
    if args.command == "fetch":
        return run_fetch(args.build_id, args.output)
    if args.command == "post":
        return run_post(args.build_id, args.build, args.explanation, args.pull_request, args.send)
    if args.command == "run":
        return run_end_to_end(args.build_id, args.dry_run)

    parser.print_help()
    return 0


def run_explain(log: Path) -> int:
    if not log.is_file():
        return _fail("explain", f"{log} is not a file", exit_code=1)

    lines = parse_log(redact(_read_log(log)).text)
    finding = find_first_error(lines)
    if finding is None:
        _write_stdout(f"{log.name}: no error line found.\n")
    else:
        _write_stdout(_format_finding(log.name, finding, lines))
    return 0


def run_investigation(build_dir: Path, diff: Path | None = None, repo_dir: Path | None = None) -> int:
    _load_env_file()
    try:
        settings = load_settings()
    except SettingsError as error:
        return _fail("explain", str(error))
    try:
        build = load_build_folder(build_dir, diff=diff, repo_dir=repo_dir)
    except BuildLoadError as error:
        return _fail("explain", str(error), exit_code=1)

    try:
        investigation = investigate(build, settings)
    except Exception as error:
        # Any provider error (no credentials, no model access, throttling) must end in a readable message.
        message = f"{type(error).__name__}: {error}\n{_model_hint(settings)}"
        return _fail("explain", message, exit_code=1)

    _write_stdout(render_comment(investigation.explanation, build))
    print(_describe_investigation(investigation, settings), file=sys.stderr)
    return 0


def run_check_model() -> int:
    _load_env_file()
    try:
        settings = load_settings()
    except SettingsError as error:
        return _fail("check-model", str(error))

    try:
        check = check_model(settings)
    except Exception as error:
        # Any provider error (no credentials, no model access, wrong region) must end in a readable message.
        message = f"{type(error).__name__}: {error}\n{_model_hint(settings)}"
        return _fail("check-model", message, exit_code=1)

    rule = "-" * 72
    region = settings.aws_region or "from your AWS profile"
    provider = f"bedrock (region {region})" if settings.provider == "bedrock" else settings.provider
    _write_stdout(
        "\n".join(
            [
                "whyred check-model",
                rule,
                f"Provider  {provider}",
                f"Model     {settings.model_id}",
                f"Reply     {check.reply}",
                f"Time      {check.seconds:.1f} s",
                f"Tokens    {check.input_tokens} in, {check.output_tokens} out",
                rule,
            ]
        )
        + "\n"
    )
    return 0


def run_redact(source: Path, output: Path | None) -> int:
    if not source.exists():
        return _fail("redact", f"{source} does not exist", exit_code=1)
    if output is not None and output.resolve() == source.resolve():
        return _fail("redact", "--output must be different from PATH, so the original stays untouched")

    if source.is_dir():
        if output is None:
            return _fail("redact", "--output is required when PATH is a folder")
        if output.resolve().is_relative_to(source.resolve()):
            return _fail("redact", "--output must not be inside PATH")
        return _redact_folder(source, output)

    result = redact(_read_log(source))
    if output is None:
        _write_stdout(result.text)
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(result.text, encoding="utf-8")
    print(f"{source.name}: {_describe(result)}", file=sys.stderr)
    return 0


def run_inspect(
    build_dir: Path,
    log_id: int | None,
    search: str | None,
    line_range: tuple[int, int] | None,
    diff: str | None = None,
    file: str | None = None,
) -> int:
    if line_range is not None and log_id is None and file is None:
        return _fail("inspect", "--lines needs --log ID or --file PATH")
    if file is not None and search is not None:
        return _fail("inspect", "--search works on logs; use --log, not --file")
    if diff is not None and (log_id is not None or file is not None):
        return _fail("inspect", "--diff takes a path of its own; leave out --log and --file")

    _load_env_file()
    try:
        settings = load_settings()
    except SettingsError as error:
        return _fail("inspect", str(error))
    try:
        build = load_build_folder(build_dir)
    except BuildLoadError as error:
        return _fail("inspect", str(error), exit_code=1)

    budget = LogBudget(settings.max_log_bytes)
    data_tag = new_data_tag()
    tools = LogTools(build, budget, data_tag)
    repo_tools = RepoTools(build, budget, data_tag)
    start, end = line_range or (1, MAX_LINES_PER_READ)
    if diff is not None:
        output = repo_tools.get_pr_diff(diff or None)
    elif file is not None:
        output = repo_tools.read_repo_file(file, start, end)
    elif search is not None:
        output = tools.search_log(search, log_id)
    elif log_id is not None:
        output = tools.read_log_range(log_id, start, end)
    else:
        output = tools.list_failed_jobs()

    _write_stdout(output + "\n")
    print(f"Log bytes used: {budget.used} of {budget.max_bytes}", file=sys.stderr)
    return 0


def run_render(build_dir: Path, explanation_file: Path) -> int:
    try:
        comment = _render_files(build_dir, explanation_file)
    except (InputFileError, BuildLoadError) as error:
        return _fail("render", str(error), exit_code=1)

    _write_stdout(comment)
    return 0


def run_post(
    build_id: int,
    build_dir: Path,
    explanation_file: Path,
    pull_request_id: int | None = None,
    send: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> int:
    _load_env_file()
    try:
        comment = _render_files(build_dir, explanation_file)
    except (InputFileError, BuildLoadError) as error:
        return _fail("post", str(error), exit_code=1)
    try:
        settings = load_ado_settings()
    except SettingsError as error:
        return _fail("post", str(error))
    _warn_about_plain_http("post", settings)

    try:
        with AzureDevOpsPlatform.from_settings(settings, transport) as platform:
            posted = platform.post_comment(build_id, comment, pull_request_id, dry_run=not send)
            warnings = platform.warnings
    except AzureDevOpsError as error:
        return _fail("post", str(error), exit_code=1)

    for warning in warnings:
        print(f"whyred post: warning: {_safe_to_print(warning)}", file=sys.stderr)

    if posted is None:
        _post_build_summary(build_id, comment, send)
    else:
        _write_stdout(_describe_posted(posted, len(comment), send))
    return 0


def _post_build_summary(build_id: int, comment: str, send: bool) -> None:
    if not _in_pipeline() or not send:
        _write_stdout(
            f"Build {build_id} has no pull request. Nothing was written: the build summary needs --send inside a "
            "pipeline.\n"
        )
        return
    _save_build_summary(build_id, comment)


def _save_build_summary(build_id: int, comment: str) -> None:
    folder = Path(os.environ.get("AGENT_TEMPDIRECTORY") or tempfile.gettempdir())
    _print_logging_command(save_build_summary(comment, folder, build_id))


def _describe_posted(posted: PostedComment, size: int, send: bool, how_to_send: str = "Add --send to post it.") -> str:
    where = f"pull request {posted.pull_request_id} ({size} characters)"
    if send:
        action = "Updated" if posted.updated else "Created"
        return f"{action} thread {posted.thread_id} on {where}.\n"
    action = f"update thread {posted.thread_id}" if posted.updated else "create a new thread"
    return f"Dry run: would {action} on {where}. {how_to_send}\n"


def run_end_to_end(build_id: int | None, dry_run: bool = False, transport: httpx.BaseTransport | None = None) -> int:
    _load_env_file()
    try:
        build_id = build_id if build_id is not None else load_pipeline_build_id()
        settings = load_settings()
        ado_settings = load_ado_settings()
    except SettingsError as error:
        return _run_problem(str(error), exit_code=2)
    _warn_about_plain_http("run", ado_settings)

    try:
        with AzureDevOpsPlatform.from_settings(ado_settings, transport) as platform:
            result = run_build(platform, build_id, settings, dry_run)
            warnings = platform.warnings
    except (PlatformError, BuildLoadError) as error:
        return _run_problem(str(error), exit_code=1)
    except Exception as error:
        # A bug must not turn the step red either; outside a pipeline the traceback is more useful.
        if not _in_pipeline():
            raise
        return _run_problem(redact(f"unexpected {type(error).__name__}: {error}").text, exit_code=1)

    for warning in warnings:
        print(f"whyred run: warning: {_safe_to_print(warning)}", file=sys.stderr)
    if result is None:
        _write_stdout(f"Build {build_id} has no failed job, so there is nothing to explain.\n")
        return 0

    print(_describe_investigation(result.investigation, settings), file=sys.stderr)
    if result.post_error is not None:
        _write_stdout(result.comment)
        return _run_problem(f"the comment could not be posted, so it is printed above: {result.post_error}", 1)
    _report_run(build_id, result, dry_run)
    if result.model_error is not None:
        message = f"the AI model could not be used, so the comment holds the no-AI answer: {result.model_error}"
        return _run_problem(f"{message}\n{_model_hint(settings)}", exit_code=1)
    return 0


def _report_run(build_id: int, result: RunResult, dry_run: bool) -> None:
    size = len(result.comment)
    if dry_run:
        _write_stdout(result.comment)
        if result.posted is None:
            message = (
                f"Dry run: build {build_id} has no pull request; a real run in a pipeline writes the build summary.\n"
            )
        else:
            message = _describe_posted(result.posted, size, send=False, how_to_send="Leave out --dry-run to post it.")
        sys.stderr.write(message)
    elif result.posted is not None:
        _write_stdout(_describe_posted(result.posted, size, send=True))
    elif _in_pipeline():
        _save_build_summary(build_id, result.comment)
    else:
        _write_stdout(result.comment)
        sys.stderr.write(
            f"Build {build_id} has no pull request, and the build summary needs a pipeline, so the comment is printed "
            "above.\n"
        )


def _run_problem(message: str, exit_code: int) -> int:
    """Outside a pipeline: an error and the exit code. Inside: a warning and an orange step, never a red one."""
    _fail("run", message, exit_code)
    if not _in_pipeline():
        return exit_code
    one_line = " ".join(_safe_to_print(message).split())
    _print_logging_command(f"##vso[task.logissue type=warning]whyred could not finish its job: {one_line}")
    _print_logging_command("##vso[task.complete result=SucceededWithIssues;]whyred finished with a problem")
    return 0


def _print_logging_command(command: str) -> None:
    # Not through _write_stdout, which breaks every ##vso[; the console may not be UTF-8.
    encoding = sys.stdout.encoding or "utf-8"
    print(command.encode(encoding, errors="replace").decode(encoding))


def _render_files(build_dir: Path, explanation_file: Path) -> str:
    if not explanation_file.is_file():
        raise InputFileError(f"{explanation_file} is not a file")
    build = load_build_folder(build_dir)
    try:
        explanation = Explanation.model_validate_json(explanation_file.read_text(encoding="utf-8-sig"))
    except ValidationError as error:
        raise InputFileError(f"{explanation_file} does not match the Explanation model:\n{error}") from error
    return render_comment(explanation, build)


def run_fetch(build_id: int, output: Path | None, transport: httpx.BaseTransport | None = None) -> int:
    _load_env_file()
    try:
        settings = load_ado_settings()
    except SettingsError as error:
        return _fail("fetch", str(error))
    output = output or Path(DEFAULT_FETCH_DIR) / f"build_{build_id}"
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        return _fail("fetch", f"{output} already exists and is not empty; delete it or pick another --output")
    _warn_about_plain_http("fetch", settings)

    try:
        with AzureDevOpsPlatform.from_settings(settings, transport) as platform:
            build_data = platform.fetch_build(build_id)
            build = build_data.to_record()
            # Saving downloads the pull request's diffs, so it must happen while the platform is open.
            build_data.save(output)
            downloaded = platform.downloaded_bytes
            warnings = platform.warnings
    except (AzureDevOpsError, BuildLoadError) as error:
        return _fail("fetch", str(error), exit_code=1)

    budget = LogBudget(UNLIMITED_BYTES)
    _write_stdout(LogTools(build, budget).list_failed_jobs() + "\n")
    for warning in warnings:
        print(f"whyred fetch: warning: {_safe_to_print(warning)}", file=sys.stderr)
    changes = f", {len(build.changes)} changed file(s) in pr.diff" if build.changes is not None else ""
    print(
        f"Saved to {output} ({downloaded} bytes of logs downloaded, limit {settings.max_download_bytes}{changes}).\n"
        f"Next: uv run whyred inspect --build {output}",
        file=sys.stderr,
    )
    return 0


def _describe_investigation(investigation: Investigation, settings: Settings) -> str:
    rule = "-" * 72
    answer = "AI" if investigation.answered_by_ai else "no-AI fallback (the agent stopped without an answer)"
    # Strands reports "tool_use" when the answer tool ends the run.
    stopped = "answered" if investigation.answered_by_ai else investigation.stop_reason
    refused = f", {investigation.tool_calls_refused} refused" if investigation.tool_calls_refused else ""
    cache = ""
    if investigation.cache_read_tokens or investigation.cache_write_tokens:
        cache = (
            f", {investigation.cache_read_tokens} read from cache, "
            f"{investigation.cache_write_tokens} written to cache"
        )
    # The reasons quote paths the model wrote, so they are printed like any other untrusted text.
    rejected = [
        f"{f'Rejected {number}':<10} {_safe_to_print(reason)}"
        for number, reason in enumerate(investigation.rejected_answers, start=1)
    ]
    return "\n".join(
        [
            rule,
            f"Answer     {answer}",
            f"Stopped    {stopped}",
            f"Tool calls {investigation.tool_calls} of {settings.max_tool_calls}{refused}",
            f"Log bytes  {investigation.log_bytes} of {settings.max_log_bytes}",
            f"Tokens     {investigation.input_tokens} in, {investigation.output_tokens} out{cache} "
            f"(limit {settings.max_total_tokens} in total)",
            f"Time       {investigation.seconds:.1f} s of {settings.timeout_seconds} s",
            *rejected,
            rule,
        ]
    )


def _line_range(text: str) -> tuple[int, int]:
    start, separator, end = text.partition("-")
    if not separator or not start.strip().isdigit() or not end.strip().isdigit():
        raise argparse.ArgumentTypeError(f"expected START-END, e.g. 40-60, not {text!r}")
    return int(start), int(end)


def _redact_folder(source: Path, output: Path) -> int:
    log_files = sorted(path for path in source.rglob("*") if path.is_file() and path.suffix.lower() in LOG_SUFFIXES)
    secrets_hidden = 0

    for log_file in log_files:
        relative_path = log_file.relative_to(source)
        result = redact(_read_log(log_file))
        target = output / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(result.text, encoding="utf-8")
        secrets_hidden += result.total
        if result.total:
            print(f"{relative_path}: {_describe(result)}", file=sys.stderr)

    print(
        f"Redacted {len(log_files)} file(s) into {output}: {secrets_hidden} secret(s) hidden in total.",
        file=sys.stderr,
    )
    return 0


def _format_finding(log_name: str, finding: ErrorFinding, lines: list[LogLine]) -> str:
    rule = "-" * 72
    output = [
        f"whyred explain: {log_name}",
        rule,
        f"Found   {finding.title} (line {finding.line.number})",
    ]
    when = _describe_when(finding, lines)
    if when:
        output.append(f"When    {when}")
    output += [f"Why     {finding.reason}", rule]

    width = len(str(finding.context[-1].number))
    for line in finding.context:
        marker = ">" if line.number == finding.line.number else " "
        output.append(f"{marker} {line.number:>{width}} | {line.text}")
    return "\n".join(output) + "\n"


def _describe_when(finding: ErrorFinding, lines: list[LogLine]) -> str:
    moment = finding.line.timestamp
    if moment is None:
        return ""
    clock = f"{moment:%H:%M:%S} UTC"

    if finding.kind == "stall":
        next_output = next(
            (line.timestamp for line in lines[finding.line.number :] if line.timestamp and line.text.strip()),
            None,
        )
        if next_output is not None:
            return f"{clock}, then silent for {_format_duration(next_output - moment)} until {next_output:%H:%M:%S} UTC"

    task_start = next((line.timestamp for line in lines if line.timestamp), moment)
    return f"{clock}, {_format_duration(moment - task_start)} into the task"


def _format_duration(duration: timedelta) -> str:
    seconds = duration.total_seconds()
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, seconds = divmod(round(seconds), 60)
    if minutes < 60:
        return f"{minutes} min {seconds} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


def _load_env_file() -> None:
    # In a pipeline a .env in the workspace may come from the PR's code, and could point the token elsewhere.
    if _in_pipeline():
        return
    # Real environment variables win over .env; search starts at the current folder, not the package folder.
    load_dotenv(find_dotenv(usecwd=True), override=False)


def _model_hint(settings: Settings) -> str:
    if settings.provider == "anthropic":
        return "Hint: check ANTHROPIC_API_KEY and WHYRED_MODEL_ID."
    return (
        "Hint: sign in with `aws login` (or set AWS_PROFILE), check AWS_REGION, and make sure your "
        f"account has Bedrock access to {settings.model_id} in that region."
    )


def _read_log(path: Path) -> str:
    # utf-8-sig drops the BOM that Windows tools often add; bad bytes become U+FFFD instead of crashing.
    return path.read_text(encoding="utf-8-sig", errors="replace")


def _write_stdout(text: str) -> None:
    # A Windows console may not be UTF-8; replace characters it cannot show instead of crashing.
    encoding = sys.stdout.encoding or "utf-8"
    sys.stdout.write(_safe_to_print(text).encode(encoding, errors="replace").decode(encoding))


def _safe_to_print(text: str) -> str:
    return disarm_logging_commands(text) if _in_pipeline() else text


def _in_pipeline() -> bool:
    return os.environ.get("TF_BUILD", "").lower() == "true"


def _warn_about_plain_http(command: str, settings: AdoSettings) -> None:
    if settings.collection_url.lower().startswith("http://"):
        print(
            f"whyred {command}: warning: the server uses plain HTTP, so the token is sent unencrypted. "
            "Use it only inside your network.",
            file=sys.stderr,
        )


def _describe(result: RedactionResult) -> str:
    if not result.total:
        return "no secrets found"
    details = ", ".join(f"{name} x{count}" for name, count in sorted(result.counts.items()))
    return f"{result.total} secret(s) hidden ({details})"


def _fail(command: str, message: str, exit_code: int = 2) -> int:
    print(f"whyred {command}: error: {_safe_to_print(message)}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
