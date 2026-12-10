from collections.abc import Sequence

from strands import tool
from strands.types.tools import AgentTool

from whyred.budget import LogBudget
from whyred.build import FAILED_RESULTS, BuildRecord, Issue, JobRecord, TaskRecord
from whyred.logs import LogLine, find_first_error
from whyred.prompts import wrap_build_data

MAX_LINES_PER_READ = 200
MAX_LINE_CHARS = 1000
MAX_SUMMARY_CHARS = 300
MAX_ISSUES_PER_TYPE = 10
SEARCH_CONTEXT_LINES = 2
MAX_SEARCH_MATCHES = 30
MAX_SEARCH_TERMS = 10


class LogTools:
    """The agent's read-only log tools over one loaded build. Every result goes through one shared byte budget.

    With a data_tag, the build's text is wrapped in that run's data markers and budget notes stay outside them.
    """

    def __init__(self, build: BuildRecord, budget: LogBudget, data_tag: str | None = None):
        self._build = build
        self._budget = budget
        self._data_tag = data_tag

    @property
    def tools(self) -> list[AgentTool]:
        return [self.list_failed_jobs, self.search_log, self.read_log_range]

    @tool
    def list_failed_jobs(self) -> str:
        """List every job and task of the failed build with its result, log ID, line count, errors and warnings.

        Call this first. It shows all tasks, not only failed ones: a task that succeeded with warnings
        can hold the real clue, and a skipped task never ran, so it cannot be the cause.
        The end shows the no-AI finder's first guess for each failed task. The guess is NOT verified:
        read the lines around it with read_log_range before you trust it.
        """
        return self._respond(self._overview())

    @tool
    def search_log(self, pattern: str, log_id: int | None = None) -> str:
        """Find log lines that contain a text, in one log or in every log, with 2 lines of context.

        The pattern is plain text, not a regular expression, and case is ignored. Use | to search
        for several texts at once, e.g. "error|fail|exception|unable|not found". Matching lines are
        marked with ">". At most 30 matching lines are shown; use a narrower pattern or a log_id for more.
        Search every log to check tasks that did not fail: the trouble can start earlier.

        Args:
            pattern: Plain text to find. Separate alternatives with |, at most 10.
            log_id: The log to search, from list_failed_jobs. Leave it out to search every log.
        """
        return self._respond(self._search(pattern, log_id))

    @tool
    def read_log_range(self, log_id: int, start_line: int, end_line: int) -> str:
        """Read numbered lines of one log to see what happened around a line.

        Each line looks like "44 | 09:02:31 | text": the real line number, the time (UTC), the text.
        Quote these line numbers as evidence. The times show silences: a long gap means the step hung.
        Lines longer than 1000 characters are cut. At most 200 lines come back per call, so ask for
        a small range around the line you care about.

        Args:
            log_id: The log to read, from list_failed_jobs.
            start_line: First line to read; 1 is the first line of the log.
            end_line: Last line to read, included.
        """
        return self._respond(self._read(log_id, start_line, end_line))

    def _respond(self, text: str) -> str:
        return tool_result(self._budget, text, self._data_tag)

    def _overview(self) -> str:
        info = self._build.info
        branch = f"Branch: {info.source_branch or 'unknown'}"
        if info.target_branch:
            branch += f", target: {info.target_branch}"
        if info.pull_request_id is not None:
            branch += f", pull request {info.pull_request_id}"
        output = [f"Build {info.build_number} of pipeline {info.pipeline}, reason: {info.reason}", branch]
        if self._build.changes is not None:
            output.append(f"Pull request changes: {len(self._build.changes)} file(s); see get_pr_diff")
        if self._build.pipeline_file:
            output.append(f"Pipeline file: {self._build.pipeline_file} (read it with read_repo_file)")

        for job in self._build.jobs:
            output += ["", f"Job {job.name}: {job.result}"]
            output += _issue_lines(job.issues, indent="    ")
            for task in job.tasks:
                output.append(f"  {_task_line(task)}")
                output += _issue_lines(task.issues, indent="      ")

        output += ["", *self._first_guesses()]
        return "\n".join(output)

    def _first_guesses(self) -> list[str]:
        output = ["First guess of the no-AI finder (NOT verified; read the lines around it with read_log_range):"]
        failed = [(job, task) for job, task in self._build.tasks_with_logs() if task.result in FAILED_RESULTS]
        if not failed:
            output.append("  no failed task has a log")
        for _, task in failed:
            log_id = task.log.log_id
            finding = find_first_error(list(task.log.lines))
            if finding is None:
                output.append(f"  log {log_id} ({task.name}): no error line found")
                continue
            output += [
                f"  log {log_id} ({task.name}), line {finding.line.number}: {finding.title} ({finding.reason})",
                f"    {shorten(finding.line.text, MAX_SUMMARY_CHARS)}",
            ]
        return output

    def _search(self, pattern: str, log_id: int | None) -> str:
        terms = _search_terms(pattern)
        if not terms:
            return 'search_log needs some text to find, for example "error|warning".'
        if len(terms) > MAX_SEARCH_TERMS:
            return f"search_log takes at most {MAX_SEARCH_TERMS} texts separated by |; this pattern has {len(terms)}."

        if log_id is None:
            targets, scope = self._build.tasks_with_logs(), "every log"
        else:
            target = self._build.task_for_log(log_id)
            if target is None:
                return self._unknown_log(log_id)
            targets, scope = [target], f"log {log_id}"

        found: list[tuple[JobRecord, TaskRecord, list[int]]] = []
        for job, task in targets:
            numbers = [line.number for line in task.log.lines if _contains_any(line.text, terms)]
            if numbers:
                found.append((job, task, numbers))

        total = sum(len(numbers) for _, _, numbers in found)
        header = f'Search for "{" | ".join(terms.values())}" (plain text, case ignored) in {scope}: '
        if total == 0:
            return header + "no matching lines."

        output = [header + f"{total} matching line(s) in {len(found)} log(s)."]
        shown = 0
        not_shown: list[str] = []
        for job, task, numbers in found:
            visible = numbers[: MAX_SEARCH_MATCHES - shown]
            if len(visible) < len(numbers):
                not_shown.append(f"log {task.log.log_id} ({len(numbers) - len(visible)} lines)")
            if not visible:
                continue
            shown += len(visible)
            output += ["", f"log {task.log.log_id} ({task.name}, job {job.name}): {len(numbers)} matching line(s)"]
            output += _lines_with_context(task.log.lines, visible)

        if not_shown:
            output += [
                "",
                f"[Showing the first {MAX_SEARCH_MATCHES} of {total} matching lines. "
                f"Not shown: {', '.join(not_shown)}. Use a narrower pattern or pass a log_id.]",
            ]
        return "\n".join(output)

    def _read(self, log_id: int, start_line: int, end_line: int) -> str:
        target = self._build.task_for_log(log_id)
        if target is None:
            return self._unknown_log(log_id)
        job, task = target
        lines = task.log.lines
        total = len(lines)

        if total == 0:
            return f"log {log_id} ({task.name}) is empty."
        if start_line > end_line:
            return f"start_line ({start_line}) is after end_line ({end_line}); ask for start_line <= end_line."
        first, last = max(1, start_line), min(total, end_line)
        if first > last:
            return f"Lines {start_line}-{end_line} are outside log {log_id} ({task.name}), which has lines 1-{total}."

        last_shown = min(last, first + MAX_LINES_PER_READ - 1)
        width = len(str(last_shown))
        output = [f"log {log_id} ({task.name}, job {job.name}), lines {first}-{last_shown} of {total}:"]
        output += [_format_line(lines[number - 1], width) for number in range(first, last_shown + 1)]
        if last_shown < last:
            output.append(
                f"[Stopped after {MAX_LINES_PER_READ} lines. "
                f"To read on, call read_log_range with start_line={last_shown + 1}.]"
            )
        return "\n".join(output)

    def _unknown_log(self, log_id: int) -> str:
        known = ", ".join(str(task.log.log_id) for _, task in self._build.tasks_with_logs()) or "none"
        return f"There is no log {log_id}. Log IDs in this build: {known}. See list_failed_jobs."


def tool_result(budget: LogBudget, text: str, data_tag: str | None) -> str:
    """Charge text to the budget; wrap what fits in the run's data markers and add whyred's note outside them."""
    kept, note = budget.take(text)
    if kept and data_tag:
        kept = wrap_build_data(kept, data_tag)
    return "\n".join(part for part in (kept, note) if part)


def _task_line(task: TaskRecord) -> str:
    if task.log is None:
        return f"[no log] {task.name}: {task.result}"
    line_count = len(task.log.lines)
    return f"[log {task.log.log_id}] {task.name}: {task.result}, {line_count} line{'' if line_count == 1 else 's'}"


def _issue_lines(issues: Sequence[Issue], indent: str) -> list[str]:
    types = ["error", "warning"] + sorted({issue.type for issue in issues} - {"error", "warning"})
    output = []
    for issue_type in types:
        matching = [issue for issue in issues if issue.type == issue_type]
        output += [
            f"{indent}{issue_type}: {shorten(issue.message, MAX_SUMMARY_CHARS)}"
            for issue in matching[:MAX_ISSUES_PER_TYPE]
        ]
        hidden = len(matching) - MAX_ISSUES_PER_TYPE
        if hidden > 0:
            output.append(f"{indent}... and {hidden} more {issue_type}(s); use search_log to find them")
    return output


def _search_terms(pattern: str) -> dict[str, str]:
    """Map each case-folded search term to how it was written, dropping blanks and duplicates."""
    terms: dict[str, str] = {}
    for part in pattern.split("|"):
        part = part.strip()
        if part:
            terms.setdefault(part.casefold(), part)
    return terms


def _contains_any(text: str, folded_terms: dict[str, str]) -> bool:
    folded_text = text.casefold()
    return any(term in folded_text for term in folded_terms)


def _lines_with_context(lines: Sequence[LogLine], matched_numbers: list[int]) -> list[str]:
    matched = set(matched_numbers)
    shown = sorted(
        {
            number
            for match in matched_numbers
            for number in range(max(1, match - SEARCH_CONTEXT_LINES), min(len(lines), match + SEARCH_CONTEXT_LINES) + 1)
        }
    )
    width = len(str(shown[-1]))
    output = []
    previous = None
    for number in shown:
        if previous is not None and number > previous + 1:
            output.append("  --")
        output.append(_format_line(lines[number - 1], width, marked=number in matched))
        previous = number
    return output


def _format_line(line: LogLine, width: int, marked: bool = False) -> str:
    marker = ">" if marked else " "
    clock = f"{line.timestamp:%H:%M:%S}" if line.timestamp else " " * 8
    return f"{marker} {line.number:>{width}} | {clock} | {shorten(line.text, MAX_LINE_CHARS)}".rstrip()


def shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]} [... {len(text) - limit} more characters cut]"
