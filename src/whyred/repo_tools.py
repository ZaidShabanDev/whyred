from strands import tool
from strands.types.tools import AgentTool, ToolContext

from whyred.budget import LogBudget
from whyred.build import BuildRecord
from whyred.changes import DiffLine, FileChange
from whyred.log_tools import MAX_LINE_CHARS, MAX_LINES_PER_READ, shorten, tool_result
from whyred.sources import SourceFileError, clean_repo_path, read_source_file

MAX_DIFF_LINES_PER_FILE = 200
MAX_FILES_LISTED = 100
MAX_FILES_IN_HINT = 20
_MARKS = {"context": " ", "added": "+", "removed": "-"}
TIME_LIMIT_MESSAGE = "[whyred: the time limit is reached, so this call did not run.]"


class RepoTools:
    """The agent's read-only tools for the pull request's changes and the repository's files.

    They share the log tools' byte budget and data markers.
    """

    def __init__(self, build: BuildRecord, budget: LogBudget, data_tag: str | None = None):
        self._build = build
        self._budget = budget
        self._data_tag = data_tag

    @property
    def tools(self) -> list[AgentTool]:
        return [self.get_pr_diff, self.read_repo_file]

    # These tools may call the Azure DevOps API (up to 30 s each), so they skip the call once the deadline passed.
    @tool(context=True)
    def get_pr_diff(self, path: str | None = None, tool_context: ToolContext | None = None) -> str:
        """Show what the pull request changed.

        Without a path: every changed file with its change type and how many lines were added and removed.
        With a path: that file's changed lines. Each line looks like "+ old new | text": "+" added,
        "-" removed, " " unchanged context; old and new are the line numbers before and after the change.
        Code that uses something the pull request renamed or removed is often NOT in this list:
        read that file with read_repo_file.

        Args:
            path: A changed file's path, from the list. Leave it out to list the changed files.
        """
        if _time_is_up(tool_context):
            return TIME_LIMIT_MESSAGE
        return tool_result(self._budget, self._diff(path), self._data_tag)

    @tool(context=True)
    def read_repo_file(
        self,
        path: str,
        start_line: int = 1,
        end_line: int = MAX_LINES_PER_READ,
        tool_context: ToolContext | None = None,
    ) -> str:
        """Read numbered lines of a repository file at the pull request's commit.

        Each line looks like "29 | text". Quote these line numbers in code_evidence. Paths are relative to
        the repository root (e.g. "Contoso.Web/Controllers/OrderController.cs"); a full path from the log
        (e.g. "C:\\agent\\_work\\1\\s\\Contoso.Web\\...") works too. The pipeline YAML is a repository file.
        At most 200 lines come back per call; lines longer than 1000 characters are cut.

        Args:
            path: The file to read.
            start_line: First line to read; 1 is the first line of the file.
            end_line: Last line to read, included.
        """
        if _time_is_up(tool_context):
            return TIME_LIMIT_MESSAGE
        return tool_result(self._budget, self._read(path, start_line, end_line), self._data_tag)

    def _diff(self, path: str | None) -> str:
        changes = self._build.changes
        if changes is None:
            return f"This build has no pull request changes to show (build reason: {self._build.info.reason})."
        if not changes:
            return "The pull request changes no files."
        if path is None or not path.strip():
            return _change_list(changes, self._build.info.pull_request_id, self._build.changes_note)

        try:
            wanted = clean_repo_path(path)
        except SourceFileError as error:
            return f"get_pr_diff: {error}."
        change = next(
            (item for item in changes if wanted.lower() in (item.path.lower(), (item.old_path or "").lower())), None
        )
        if change is None:
            shown = ", ".join(item.path for item in changes[:MAX_FILES_IN_HINT])
            more = f" and {len(changes) - MAX_FILES_IN_HINT} more" if len(changes) > MAX_FILES_IN_HINT else ""
            return (
                f"{wanted} is not in the pull request's changes. Changed files: {shown}{more}. "
                "To read a file that did not change, use read_repo_file."
            )
        return _file_diff(self._build.with_lines(change), self._build.changes_note)

    def _read(self, path: str, start_line: int, end_line: int) -> str:
        try:
            source = read_source_file(self._build.sources, path)
        except SourceFileError as error:
            return f"read_repo_file: {error}."
        total = len(source.lines)
        if total == 0:
            return f"{source.path} is empty."
        if start_line > end_line:
            return f"start_line ({start_line}) is after end_line ({end_line}); ask for start_line <= end_line."
        first, last = max(1, start_line), min(total, end_line)
        if first > last:
            return f"Lines {start_line}-{end_line} are outside {source.path}, which has lines 1-{total}."

        last_shown = min(last, first + MAX_LINES_PER_READ - 1)
        width = len(str(last_shown))
        output = [f"{source.path}, lines {first}-{last_shown} of {total}:"]
        output += [
            f"{number:>{width}} | {shorten(source.lines[number - 1], MAX_LINE_CHARS)}".rstrip()
            for number in range(first, last_shown + 1)
        ]
        if last_shown < last:
            output.append(
                f"[Stopped after {MAX_LINES_PER_READ} lines. "
                f"To read on, call read_repo_file with start_line={last_shown + 1}.]"
            )
        return "\n".join(output)


def _time_is_up(tool_context: ToolContext | None) -> bool:
    return tool_context is not None and tool_context.cancel_signal.is_set()


def _change_list(changes: tuple[FileChange, ...], pull_request_id: int | None, note: str | None = None) -> str:
    who = f"Pull request {pull_request_id}" if pull_request_id is not None else "The pull request"
    output = [f"Note: {note}"] if note else []
    output.append(f"{who} changes {len(changes)} file(s):")
    for change in changes[:MAX_FILES_LISTED]:
        output.append(f"  {change.change_type:<8} {_describe_path(change)}{_counts(change)}")
    if len(changes) > MAX_FILES_LISTED:
        output.append(f"  ... and {len(changes) - MAX_FILES_LISTED} more file(s)")
    output.append("Call get_pr_diff with a path to see its changed lines.")
    return "\n".join(output)


def _file_diff(change: FileChange, note: str | None = None) -> str:
    header = f"{_describe_path(change)}, {change.change_type}{_counts(change)}:"
    if note:
        header = f"Note: {note}\n{header}"
    if change.note:
        return f"{header}\n{change.note}"
    if change.binary:
        return f"{header}\nThis is a binary file; there are no lines to show."
    if not change.hunks:
        return f"{header}\nNo changed lines (only the name or the file mode changed)."

    lines = [diff_line for hunk in change.hunks for diff_line in hunk.lines]
    width = max([3, *(len(str(n)) for line in lines for n in (line.old_number, line.new_number) if n)])
    output = [header, f"  {'old':>{width}} {'new':>{width}}"]
    shown = 0
    for hunk in change.hunks:
        if shown >= MAX_DIFF_LINES_PER_FILE:
            break
        output.append(hunk.header)
        for line in hunk.lines[: MAX_DIFF_LINES_PER_FILE - shown]:
            output.append(_format_diff_line(line, width))
        shown += min(len(hunk.lines), MAX_DIFF_LINES_PER_FILE - shown)
    if shown < len(lines):
        output.append(
            f"[Stopped after {MAX_DIFF_LINES_PER_FILE} of {len(lines)} diff lines. "
            "Read the file itself with read_repo_file.]"
        )
    return "\n".join(output)


def _format_diff_line(line: DiffLine, width: int) -> str:
    old = str(line.old_number) if line.old_number else ""
    new = str(line.new_number) if line.new_number else ""
    text = shorten(line.text, MAX_LINE_CHARS)
    return f"{_MARKS[line.kind]} {old:>{width}} {new:>{width}} | {text}".rstrip()


def _describe_path(change: FileChange) -> str:
    if change.change_type == "renamed":
        return f"{change.old_path} -> {change.path}"
    return change.path


def _counts(change: FileChange) -> str:
    if change.binary:
        return " (binary)"
    if not change.loaded or change.note:
        return ""
    return f" (+{change.added} -{change.removed})"
