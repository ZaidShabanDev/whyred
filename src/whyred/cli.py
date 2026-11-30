import argparse
import sys
from pathlib import Path

from whyred import __version__
from whyred.redact import RedactionResult, redact

LOG_SUFFIXES = {".log", ".txt"}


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

    if args.command == "redact":
        return run_redact(args.path, args.output)

    parser.print_help()
    return 0


def run_redact(source: Path, output: Path | None) -> int:
    if not source.exists():
        return _fail(f"{source} does not exist", exit_code=1)
    if output is not None and output.resolve() == source.resolve():
        return _fail("--output must be different from PATH, so the original stays untouched")

    if source.is_dir():
        if output is None:
            return _fail("--output is required when PATH is a folder")
        if output.resolve().is_relative_to(source.resolve()):
            return _fail("--output must not be inside PATH")
        return _redact_folder(source, output)

    result = redact(_read_log(source))
    if output is None:
        _write_stdout(result.text)
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(result.text, encoding="utf-8")
    print(f"{source.name}: {_describe(result)}", file=sys.stderr)
    return 0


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


def _read_log(path: Path) -> str:
    # utf-8-sig drops the BOM that Windows tools often add; bad bytes become U+FFFD instead of crashing.
    return path.read_text(encoding="utf-8-sig", errors="replace")


def _write_stdout(text: str) -> None:
    # A Windows console may not be UTF-8; replace characters it cannot show instead of crashing.
    encoding = sys.stdout.encoding or "utf-8"
    sys.stdout.write(text.encode(encoding, errors="replace").decode(encoding))


def _describe(result: RedactionResult) -> str:
    if not result.total:
        return "no secrets found"
    details = ", ".join(f"{name} x{count}" for name, count in sorted(result.counts.items()))
    return f"{result.total} secret(s) hidden ({details})"


def _fail(message: str, exit_code: int = 2) -> int:
    print(f"whyred redact: error: {message}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
