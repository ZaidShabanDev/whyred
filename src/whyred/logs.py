import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

_TIMESTAMP = re.compile(r"^(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(?P<fraction>\d+))?Z(?: |$)")
_COLOR_CODE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_WRAPPER = re.compile(
    r"exited with code|failed with exit code|nuget command failed|task failed\b|"
    r"Packages failed to restore|The operation was canceled",
    re.IGNORECASE,
)
_GENERIC_RANK = 1

STALL_THRESHOLD = timedelta(minutes=10)
CONTEXT_LINES = 3

FindingKind = Literal["error", "stall", "generic"]


@dataclass(frozen=True)
class LogLine:
    number: int
    timestamp: datetime | None
    text: str


@dataclass(frozen=True)
class ErrorFinding:
    kind: FindingKind
    title: str
    reason: str
    line: LogLine
    context: tuple[LogLine, ...]


@dataclass(frozen=True)
class ErrorPattern:
    rank: int
    description: str
    regex: re.Pattern[str]


# Highest rank first: lines that say WHY beat lines that only say THAT something failed.
ERROR_PATTERNS: tuple[ErrorPattern, ...] = (
    ErrorPattern(4, "C# / VB / F# compiler error", re.compile(r"\berror (?:CS|BC|FS)\d{4}:", re.IGNORECASE)),
    ErrorPattern(4, "MSBuild error", re.compile(r"\berror MSB\d{4}:", re.IGNORECASE)),
    ErrorPattern(4, "NuGet error", re.compile(r"\berror NU\d{4}:|Unable to find (?:version '[^']+' of )?package")),
    ErrorPattern(4, "TypeScript error", re.compile(r"\bTS\d{4}:")),
    ErrorPattern(4, "test assertion failed", re.compile(r"\bAssert\.\w+ failed\b|\bAssertionError\b")),
    ErrorPattern(
        4,
        "fatal runtime error",
        re.compile(r"\bFATAL ERROR:|\bOutOfMemoryException\b|JavaScript heap out of memory"),
    ),
    ErrorPattern(3, "failed test", re.compile(r"^\s*Failed\s+\S+\s+\[[^\]]*\]\s*$|\[FAIL\]")),
    ErrorPattern(
        3,
        "unhandled exception",
        re.compile(r"\bUnhandled exception\b|^\s*[\w.]*Exception: "),
    ),
    ErrorPattern(3, "npm error", re.compile(r"^npm (?:ERR!|error)\b")),
    ErrorPattern(2, "error line", re.compile(r"^##\[error\]|^\s*(?:error|fatal)\b", re.IGNORECASE)),
)


def parse_log(text: str) -> list[LogLine]:
    """Split an Azure Pipelines log into numbered lines; numbers match the line numbers in the file."""
    raw_lines = text.split("\n")
    if raw_lines[-1] == "":
        raw_lines.pop()
    return [_parse_line(number, raw.rstrip("\r")) for number, raw in enumerate(raw_lines, start=1)]


def find_first_error(lines: list[LogLine]) -> ErrorFinding | None:
    """Return the most specific error line (first one if tied), a stalled step, or None."""
    best_line: LogLine | None = None
    best_rank = 0
    best_description = ""
    for line in lines:
        rank, description = _rank(line.text)
        if rank > best_rank:
            best_line, best_rank, best_description = line, rank, description

    if best_line is not None and best_rank > _GENERIC_RANK:
        return _finding("error", best_description, "the most specific error line in this log", best_line, lines)

    stall = _find_stall(lines)
    if stall is not None:
        return stall

    if best_line is not None:
        reason = "nothing more specific was found; the real cause may be in another task's log"
        return _finding("generic", "generic failure line", reason, best_line, lines)
    return None


def _parse_line(number: int, raw: str) -> LogLine:
    timestamp = None
    match = _TIMESTAMP.match(raw)
    if match:
        timestamp = _to_datetime(match["stamp"], match["fraction"])
        raw = raw[match.end() :]
    return LogLine(number=number, timestamp=timestamp, text=_COLOR_CODE.sub("", raw))


def _to_datetime(stamp: str, fraction: str | None) -> datetime:
    # Azure writes 7 fraction digits; datetime only holds 6.
    moment = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    if fraction:
        moment += timedelta(microseconds=int(fraction[:6].ljust(6, "0")))
    return moment


def _rank(text: str) -> tuple[int, str]:
    for pattern in ERROR_PATTERNS:
        if pattern.regex.search(text):
            if pattern.rank < 4 and _WRAPPER.search(text):
                return _GENERIC_RANK, "generic failure line"
            return pattern.rank, pattern.description
    return 0, ""


def _find_stall(lines: list[LogLine]) -> ErrorFinding | None:
    timed_lines = [line for line in lines if line.timestamp is not None and line.text.strip()]
    longest_gap = timedelta(0)
    line_before_gap: LogLine | None = None
    for previous, current in zip(timed_lines, timed_lines[1:]):
        gap = current.timestamp - previous.timestamp
        if gap > longest_gap:
            longest_gap, line_before_gap = gap, previous

    if line_before_gap is None or longest_gap < STALL_THRESHOLD:
        return None
    minutes = round(longest_gap.total_seconds() / 60)
    reason = f"no output for about {minutes} minutes after this line, then the step was stopped"
    return _finding("stall", "no output, likely a hang or timeout", reason, line_before_gap, lines)


def _finding(kind: FindingKind, title: str, reason: str, line: LogLine, lines: list[LogLine]) -> ErrorFinding:
    index = line.number - 1
    start = max(0, index - CONTEXT_LINES)
    return ErrorFinding(
        kind=kind,
        title=title,
        reason=reason,
        line=line,
        context=tuple(lines[start : index + CONTEXT_LINES + 1]),
    )
