import re
from collections.abc import Sequence

from whyred.build import BuildRecord
from whyred.explanation import EvidenceRange, Explanation
from whyred.logs import LogLine

MAX_EVIDENCE_LINE_CHARS = 500

CATEGORY_TITLES = {
    "compile": "compile error",
    "test": "failing test",
    "dependency": "dependency problem",
    "timeout": "timeout",
    "out_of_memory": "out of memory",
    "configuration": "configuration problem",
    "infrastructure": "agent or infrastructure problem",
    "other": "",
}
CONFIDENCE_LABELS = {"high": "High", "medium": "Medium", "low": "Low (not sure)"}

_CODE_SPAN = re.compile(r"(`[^`]+`)")
# Characters that could start a link, image, HTML tag, mention-like syntax or work item link (#123, !123).
_MARKDOWN_SPECIALS = re.compile(r"([\\`*_\[\]<>#!|~])")
_LIST_MARKER = re.compile(r"^(\d+)([.)])(?=\s|$)")


def render_comment(explanation: Explanation, build: BuildRecord) -> str:
    """Render an explanation as Markdown for an Azure DevOps pull request comment.

    Evidence shows the real redacted log lines from the build, never text written by the model.
    Only Markdown documented for Azure DevOps Server 2022 PR comments is used: no HTML.
    """
    sections = [_heading(explanation, build), f"**{_prose(explanation.summary)}**"]
    where = _where(explanation, build)
    if where:
        sections.append(f"**Where:** {where}")
    sections.append(f"**Confidence:** {CONFIDENCE_LABELS[explanation.confidence]}")
    sections += ["### Root cause", _prose(explanation.root_cause)]
    if explanation.not_sure:
        sections += ["### What is not certain", _prose(explanation.not_sure)]
    if explanation.evidence:
        sections.append("### Evidence")
        sections += [_evidence(item, build) for item in explanation.evidence]
    if explanation.suggested_fix:
        sections += ["### Suggested fix", _prose(explanation.suggested_fix)]
    return "\n\n".join(sections) + "\n"


def _heading(explanation: Explanation, build: BuildRecord) -> str:
    heading = f"## Build {_prose(build.info.build_number)} failed"
    title = CATEGORY_TITLES[explanation.category]
    return f"{heading}: {title}" if title else heading


def _where(explanation: Explanation, build: BuildRecord) -> str:
    places: list[str] = []
    for item in explanation.evidence:
        target = build.task_for_log(item.log_id)
        if target is None:
            continue
        job, task = target
        place = f"{_prose(job.name)} / {_prose(task.name)}"
        if place not in places:
            places.append(place)
    return ", ".join(places)


def _evidence(item: EvidenceRange, build: BuildRecord) -> str:
    shows = _prose(item.shows)
    asked = _line_label(item.start_line, item.end_line)
    target = build.task_for_log(item.log_id)
    if target is None:
        return f"Log {item.log_id}, {asked}: {shows} *(this log is not in the build)*"

    job, task = target
    lines = task.log.lines
    first, last = max(1, item.start_line), min(len(lines), item.end_line)
    place = f"**{_prose(job.name)} / {_prose(task.name)}**"
    if first > last:
        return f"{place}, {asked}: {shows} *(the log has only {len(lines)} lines)*"

    shown = lines[first - 1 : last]
    body = _code_lines(shown)
    fence = "`" * max(3, _longest_backtick_run(body) + 1)
    return "\n".join([f"{place}, {_line_label(first, last)}: {shows}", "", f"{fence}text", *body, fence])


def _line_label(start: int, end: int) -> str:
    return f"line {start}" if start == end else f"lines {start}-{end}"


def _code_lines(lines: Sequence[LogLine]) -> list[str]:
    width = len(str(lines[-1].number))
    has_times = any(line.timestamp for line in lines)
    output = []
    for line in lines:
        text = _shorten(line.text)
        if has_times:
            clock = f"{line.timestamp:%H:%M:%S}" if line.timestamp else " " * 8
            output.append(f"{line.number:>{width}} | {clock} | {text}".rstrip())
        else:
            output.append(f"{line.number:>{width}} | {text}".rstrip())
    return output


def _longest_backtick_run(lines: Sequence[str]) -> int:
    return max((len(run) for line in lines for run in re.findall(r"`+", line)), default=0)


def _shorten(text: str) -> str:
    if len(text) <= MAX_EVIDENCE_LINE_CHARS:
        return text
    return f"{text[:MAX_EVIDENCE_LINE_CHARS]} [... {len(text) - MAX_EVIDENCE_LINE_CHARS} more characters cut]"


def _prose(text: str) -> str:
    """Show text on one line exactly as written: `code spans` stay, every other Markdown character is escaped."""
    parts = _CODE_SPAN.split(" ".join(text.split()))
    escaped = "".join(part if index % 2 else _MARKDOWN_SPECIALS.sub(r"\\\1", part) for index, part in enumerate(parts))
    if escaped[:1] in ("-", "+"):
        return "\\" + escaped
    return _LIST_MARKER.sub(r"\1\\\2", escaped)
