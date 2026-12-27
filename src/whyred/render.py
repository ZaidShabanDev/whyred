import re
from collections.abc import Sequence
from pathlib import PurePosixPath

from whyred.build import BuildRecord
from whyred.explanation import CodeRange, EvidenceRange, Explanation
from whyred.logs import LogLine
from whyred.sources import SourceFileError, read_source_file

MAX_EVIDENCE_LINE_CHARS = 500
# Azure DevOps does not document its own limit; see docs/Azure_DevOps_Integration/, section 6.
MAX_COMMENT_CHARS = 30_000
COMMENT_CUT_NOTE = "\n*The rest was left out to keep this comment short.*\n"
# Any line of 3+ dashes is a Markdown horizontal rule; a long one is also easy to see in the raw text.
SECTION_LINE = "-" * 40
SECTION_RULE = f"\n\n{SECTION_LINE}\n\n"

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
CODE_LANGUAGES = {
    ".cs": "csharp",
    ".vb": "vbnet",
    ".fs": "fsharp",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".json": "json",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".xml": "xml",
    ".csproj": "xml",
    ".vbproj": "xml",
    ".props": "xml",
    ".targets": "xml",
    ".config": "xml",
    ".ps1": "powershell",
    ".sql": "sql",
    ".py": "python",
    ".html": "html",
    ".css": "css",
    ".scss": "scss",
}

_CODE_SPAN = re.compile(r"(`[^`]+`)")
# Characters that could start a link, image, HTML tag, mention-like syntax or work item link (#123, !123).
_MARKDOWN_SPECIALS = re.compile(r"([\\`*_\[\]<>#!|~])")
_LIST_MARKER = re.compile(r"^(\d+)([.)])(?=\s|$)")
# Azure DevOps turns bare URLs into links, so a prompt-injected log could make the model write a phishing link.
_LINK_START = re.compile(r"\b(?:([a-z][a-z0-9+.-]*)://|(www)\.)", re.IGNORECASE)


def render_comment(explanation: Explanation, build: BuildRecord, max_chars: int = MAX_COMMENT_CHARS) -> str:
    """Render an explanation as Markdown for an Azure DevOps pull request comment, at most max_chars long.

    Evidence shows the real redacted lines from the build's logs and the repository, never text written
    by the model. Only Markdown documented for Azure DevOps Server 2022 PR comments is used: no HTML.
    """
    evidence = [_log_evidence(item, build) for item in explanation.evidence]
    evidence += [_code_evidence(item, build) for item in explanation.code_evidence]
    comment = _assemble(explanation, build, evidence)
    for left_out in range(1, len(evidence) + 1):
        if len(comment) <= max_chars:
            break
        blocks = "block was" if left_out == 1 else "blocks were"
        note = f"*{left_out} more evidence {blocks} left out to keep this comment short.*"
        comment = _assemble(explanation, build, [*evidence[: len(evidence) - left_out], note])
    return comment if len(comment) <= max_chars else _cut_at_line_end(comment, max_chars)


def _cut_at_line_end(comment: str, max_chars: int) -> str:
    # Only whole lines are cut: half a line could leave a `code span` open and make its text live Markdown.
    kept = comment[: max_chars - len(COMMENT_CUT_NOTE)]
    return kept[: kept.rfind("\n") + 1] + COMMENT_CUT_NOTE


def _assemble(explanation: Explanation, build: BuildRecord, evidence: list[str]) -> str:
    top = [_heading(explanation, build), f"**{_prose(explanation.summary)}**"]
    where = _where(explanation, build)
    if where:
        top.append(f"**Where:** {where}")
    top.append(f"**Confidence:** {CONFIDENCE_LABELS[explanation.confidence]}")

    sections = ["\n\n".join(top), _section("Root cause", _prose(explanation.root_cause))]
    if explanation.not_sure:
        sections.append(_section("What is not certain", _prose(explanation.not_sure)))
    if evidence:
        sections.append(_section("Evidence", *evidence))
    if explanation.suggested_fix:
        sections.append(_section("Suggested fix", _prose(explanation.suggested_fix)))
    return SECTION_RULE.join(sections) + "\n"


def _section(title: str, *blocks: str) -> str:
    return "\n\n".join([f"### {title}", *blocks])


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


def _log_evidence(item: EvidenceRange, build: BuildRecord) -> str:
    shows = _prose(item.shows)
    asked = _line_label(item.start_line, item.end_line)
    target = build.task_for_log(item.log_id)
    if target is None:
        return f"**Log {item.log_id}**, {asked}: {shows} *(this log is not in the build)*"

    job, task = target
    lines = task.log.lines
    first, last = max(1, item.start_line), min(len(lines), item.end_line)
    place = f"**Log: {_prose(job.name)} / {_prose(task.name)}**"
    if first > last:
        return f"{place}, {asked}: {shows} *(the log has only {len(lines)} lines)*"
    return _block(f"{place}, {_line_label(first, last)}: {shows}", _log_lines(lines[first - 1 : last]), "text")


def _code_evidence(item: CodeRange, build: BuildRecord) -> str:
    shows = _prose(item.shows)
    asked = _line_label(item.start_line, item.end_line)
    try:
        source = read_source_file(build.sources, item.path)
    except SourceFileError as error:
        return f"**Code: {_prose(item.path)}**, {asked}: {shows} *({_prose(str(error))})*"

    place = f"**Code: {_prose(source.path)}**"
    first, last = max(1, item.start_line), min(len(source.lines), item.end_line)
    if first > last:
        return f"{place}, {asked}: {shows} *(the file has only {len(source.lines)} lines)*"
    width = len(str(last))
    body = [
        f"{number:>{width}} | {_shorten(source.lines[number - 1])}".rstrip() for number in range(first, last + 1)
    ]
    language = CODE_LANGUAGES.get(PurePosixPath(source.path).suffix.lower(), "text")
    return _block(f"{place}, {_line_label(first, last)}: {shows}", body, language)


def _block(label: str, body: list[str], language: str) -> str:
    fence = "`" * max(3, _longest_backtick_run(body) + 1)
    return "\n".join([label, "", f"{fence}{language}", *body, fence])


def _line_label(start: int, end: int) -> str:
    return f"line {start}" if start == end else f"lines {start}-{end}"


def _log_lines(lines: Sequence[LogLine]) -> list[str]:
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
    """Show text on one line as written: `code spans` stay, every other Markdown character is escaped.

    Links are broken (https[:]//, www[.]) everywhere, code spans included, so none can be clicked.
    """
    parts = _CODE_SPAN.split(_break_links(" ".join(text.split())))
    escaped = "".join(part if index % 2 else _MARKDOWN_SPECIALS.sub(r"\\\1", part) for index, part in enumerate(parts))
    if escaped[:1] in ("-", "+"):
        return "\\" + escaped
    return _LIST_MARKER.sub(r"\1\\\2", escaped)


def _break_links(text: str) -> str:
    return _LINK_START.sub(lambda match: f"{match[1]}[:]//" if match[1] else f"{match[2]}[.]", text)
