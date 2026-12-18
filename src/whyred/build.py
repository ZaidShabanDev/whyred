import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from itertools import count
from pathlib import Path
from typing import Any

from whyred.changes import FileChange, PullRequestChanges, parse_unified_diff
from whyred.logs import LogLine, parse_log
from whyred.redact import redact
from whyred.sources import FolderSourceFiles, SourceFiles

# Values of the TaskResult enum in Azure DevOps' Timeline API (api-version 7.0).
FAILED_RESULTS = frozenset({"failed", "canceled", "abandoned"})
DEFAULT_PIPELINE_FILE = "azure-pipelines.yml"
MAX_DIFF_BYTES = 5_000_000
MAX_SAVED_DIFF_FILES = 100
SAVED_DIFF_FILE = "pr.diff"


class BuildLoadError(ValueError):
    """A saved build folder is missing a file or holds a value whyred cannot use."""


@dataclass(frozen=True)
class Issue:
    type: str
    message: str


@dataclass(frozen=True)
class TaskLog:
    log_id: int
    lines: tuple[LogLine, ...]


@dataclass(frozen=True)
class TaskRecord:
    name: str
    result: str
    issues: tuple[Issue, ...]
    log: TaskLog | None


@dataclass(frozen=True)
class JobRecord:
    name: str
    result: str
    issues: tuple[Issue, ...]
    tasks: tuple[TaskRecord, ...]


@dataclass(frozen=True)
class BuildInfo:
    pipeline: str
    build_number: str
    reason: str
    source_branch: str | None
    target_branch: str | None
    pull_request_id: int | None
    commit: str | None


@dataclass(frozen=True)
class BuildRecord:
    """One failed build as the agent's tools see it: redacted text only, never a test's expected answer.

    changes is None when there is no pull request diff; sources is None when no repository files are available.
    changes_note warns that the changes may not match the build.
    """

    info: BuildInfo
    jobs: tuple[JobRecord, ...]
    changes: tuple[FileChange, ...] | None = None
    sources: SourceFiles | None = None
    pipeline_file: str | None = None
    changes_note: str | None = None
    diff_loader: Callable[[FileChange], FileChange] | None = field(default=None, compare=False, repr=False)

    def with_lines(self, change: FileChange) -> FileChange:
        """The change with its changed lines, downloading them now if they were not loaded yet."""
        if change.loaded or self.diff_loader is None:
            return change
        return self.diff_loader(change)

    def tasks_with_logs(self) -> list[tuple[JobRecord, TaskRecord]]:
        return [(job, task) for job in self.jobs for task in job.tasks if task.log is not None]

    def task_for_log(self, log_id: int) -> tuple[JobRecord, TaskRecord] | None:
        return next(((job, task) for job, task in self.tasks_with_logs() if task.log.log_id == log_id), None)


def load_build_folder(folder: Path, diff: Path | None = None, repo_dir: Path | None = None) -> BuildRecord:
    """Load a saved build (build.json plus one log per task), redacting every text on the way in.

    Only known keys are read, so the fixtures' test-only keys (expected, planted_secrets, description)
    never reach the agent. Log IDs are numbered 1..N in task order. The pull request diff and the repository
    folder come from build.json's "diff" and "repo" keys; the diff and repo_dir arguments replace them.
    """
    build_file = folder / "build.json"
    if not build_file.is_file():
        raise BuildLoadError(f"{build_file} not found")
    try:
        data = json.loads(build_file.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as error:
        raise BuildLoadError(f"{build_file} is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise BuildLoadError(f"{build_file} must hold a JSON object")

    diff_file = diff if diff is not None else _optional_inside(folder, data, "diff")
    repo = repo_dir if repo_dir is not None else _optional_inside(folder, data, "repo")
    return _record_from_data(
        data,
        read_log=lambda relative_path: _read_log(folder, relative_path),
        changes=_load_changes(diff_file),
        sources=_load_sources(repo),
    )


@dataclass(frozen=True)
class BuildData:
    """A build in the saved-folder format, held in memory: build.json's content and each log's text.

    A platform fetcher returns this with every text already redacted, so a saved copy never holds a secret.
    pull_request and sources read from the server while they are used, so use them before the platform closes.
    """

    data: dict[str, Any]
    logs: dict[str, str]
    extra_files: dict[str, str] = field(default_factory=dict)
    pull_request: PullRequestChanges | None = None
    sources: SourceFiles | None = None

    def to_record(self) -> BuildRecord:
        record = _record_from_data(
            self.data, read_log=lambda relative_path: _log_from(self.logs, relative_path), sources=self.sources
        )
        if self.pull_request is None:
            return record
        return replace(
            record,
            changes=self.pull_request.files,
            changes_note=self.pull_request.note,
            diff_loader=self.pull_request.load,
        )

    def save(self, folder: Path) -> None:
        """Write build.json, the logs, pr.diff and the extra files, so load_build_folder can read the folder back.

        Repository files are not saved; give a checkout with --repo-dir to read them later.
        """
        data = dict(self.data)
        files: dict[str, str] = {}
        if self.pull_request is not None:
            files[SAVED_DIFF_FILE] = self.pull_request.unified_diff(MAX_SAVED_DIFF_FILES)
            data["diff"] = SAVED_DIFF_FILE
            if self.pull_request.note:
                data["changes_note"] = self.pull_request.note
        files["build.json"] = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        files.update(self.logs)
        files.update(self.extra_files)
        for relative_path, text in files.items():
            path = (folder / relative_path).resolve()
            if not path.is_relative_to(folder.resolve()):
                raise BuildLoadError(f"file path {relative_path!r} points outside {folder}")
            path.parent.mkdir(parents=True, exist_ok=True)
            # newline="" keeps each log's own line endings, so the saved file matches the downloaded text.
            path.write_text(text, encoding="utf-8", newline="")


def _record_from_data(
    data: dict[str, Any],
    read_log: Callable[[str], str],
    changes: tuple[FileChange, ...] | None = None,
    sources: SourceFiles | None = None,
) -> BuildRecord:
    info = _load_info(_mapping(data, "build", "build.json"))
    log_ids = count(1)
    jobs = tuple(_load_job(job, log_ids, read_log) for job in _list(data, "jobs", "build.json"))
    pipeline_file = _optional_text(data, "pipeline_file") or (DEFAULT_PIPELINE_FILE if sources is not None else None)
    return BuildRecord(
        info=info,
        jobs=jobs,
        changes=changes,
        sources=sources,
        pipeline_file=pipeline_file,
        changes_note=_optional_text(data, "changes_note") if changes is not None else None,
    )


def _log_from(logs: Mapping[str, str], relative_path: str) -> str:
    if relative_path not in logs:
        raise BuildLoadError(f"log {relative_path!r} is missing from the fetched build")
    return logs[relative_path]


def _load_changes(diff_file: Path | None) -> tuple[FileChange, ...] | None:
    if diff_file is None:
        return None
    if not diff_file.is_file():
        raise BuildLoadError(f"diff file {diff_file} not found")
    size = diff_file.stat().st_size
    if size > MAX_DIFF_BYTES:
        raise BuildLoadError(f"diff file {diff_file} is {size} bytes; whyred reads diffs up to {MAX_DIFF_BYTES} bytes")
    # Redact before parsing; redaction keeps the line count, so diff line numbers stay right.
    return parse_unified_diff(redact(diff_file.read_text(encoding="utf-8-sig", errors="replace")).text)


def _load_sources(repo: Path | None) -> FolderSourceFiles | None:
    if repo is None:
        return None
    if not repo.is_dir():
        raise BuildLoadError(f"repository folder {repo} not found")
    return FolderSourceFiles(repo)


def _optional_inside(folder: Path, data: dict[str, Any], key: str) -> Path | None:
    relative_path = data.get(key)
    if relative_path is None:
        return None
    if not isinstance(relative_path, str) or not relative_path.strip():
        raise BuildLoadError(f"build.json: '{key}' must be a relative path or null, not {relative_path!r}")
    path = (folder / relative_path).resolve()
    if not path.is_relative_to(folder.resolve()):
        raise BuildLoadError(f"build.json: '{key}' path {relative_path!r} points outside {folder}")
    return path


def _load_info(info: dict[str, Any]) -> BuildInfo:
    pull_request_id = info.get("pull_request_id")
    if pull_request_id is not None and not isinstance(pull_request_id, int):
        raise BuildLoadError(f"build.pull_request_id must be a number or null, not {pull_request_id!r}")
    return BuildInfo(
        pipeline=_required_text(info, "pipeline", "build"),
        build_number=_required_text(info, "build_number", "build"),
        reason=_required_text(info, "reason", "build"),
        source_branch=_optional_text(info, "source_branch"),
        target_branch=_optional_text(info, "target_branch"),
        pull_request_id=pull_request_id,
        commit=_optional_text(info, "commit"),
    )


def _load_job(job: dict[str, Any], log_ids: Iterator[int], read_log: Callable[[str], str]) -> JobRecord:
    where = f"job {job.get('name')!r}"
    return JobRecord(
        name=_required_text(job, "name", where),
        result=_required_text(job, "result", where),
        issues=_load_issues(job, where),
        tasks=tuple(_load_task(task, log_ids, read_log, where) for task in _list(job, "tasks", where)),
    )


def _load_task(
    task: dict[str, Any], log_ids: Iterator[int], read_log: Callable[[str], str], job_where: str
) -> TaskRecord:
    where = f"task {task.get('name')!r} in {job_where}"
    log_path = task.get("log")
    if log_path is not None and not isinstance(log_path, str):
        raise BuildLoadError(f"{where}: 'log' must be a relative path or null, not {log_path!r}")
    log = None
    if log_path:
        log = TaskLog(log_id=next(log_ids), lines=tuple(parse_log(redact(read_log(log_path)).text)))
    return TaskRecord(
        name=_required_text(task, "name", where),
        result=_required_text(task, "result", where),
        issues=_load_issues(task, where),
        log=log,
    )


def _load_issues(item: dict[str, Any], where: str) -> tuple[Issue, ...]:
    return tuple(
        Issue(type=_required_text(issue, "type", where), message=_required_text(issue, "message", where))
        for issue in _list(item, "issues", where)
    )


def _read_log(folder: Path, relative_path: str) -> str:
    path = (folder / relative_path).resolve()
    if not path.is_relative_to(folder.resolve()):
        raise BuildLoadError(f"log path {relative_path!r} points outside {folder}")
    if not path.is_file():
        raise BuildLoadError(f"log file {relative_path!r} not found in {folder}")
    # utf-8-sig drops the BOM that Windows tools often add; bad bytes become U+FFFD instead of crashing.
    return path.read_text(encoding="utf-8-sig", errors="replace")


def _required_text(item: dict[str, Any], key: str, where: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise BuildLoadError(f"{where}: '{key}' must be non-empty text, not {value!r}")
    return redact(value).text


def _optional_text(item: dict[str, Any], key: str) -> str | None:
    value = item.get(key)
    return redact(value).text if isinstance(value, str) and value.strip() else None


def _mapping(item: dict[str, Any], key: str, where: str) -> dict[str, Any]:
    value = item.get(key)
    if not isinstance(value, dict):
        raise BuildLoadError(f"{where}: '{key}' must be an object")
    return value


def _list(item: dict[str, Any], key: str, where: str) -> list[dict[str, Any]]:
    value = item.get(key) or []
    if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
        raise BuildLoadError(f"{where}: '{key}' must be a list of objects")
    return value
