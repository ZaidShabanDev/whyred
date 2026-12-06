import json
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import Any

from whyred.logs import LogLine, parse_log
from whyred.redact import redact

# Values of the TaskResult enum in Azure DevOps' Timeline API (api-version 7.0).
FAILED_RESULTS = frozenset({"failed", "canceled", "abandoned"})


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
    """One failed build as the agent's tools see it: redacted text only, never a test's expected answer."""

    info: BuildInfo
    jobs: tuple[JobRecord, ...]

    def tasks_with_logs(self) -> list[tuple[JobRecord, TaskRecord]]:
        return [(job, task) for job in self.jobs for task in job.tasks if task.log is not None]

    def task_for_log(self, log_id: int) -> tuple[JobRecord, TaskRecord] | None:
        return next(((job, task) for job, task in self.tasks_with_logs() if task.log.log_id == log_id), None)


def load_build_folder(folder: Path) -> BuildRecord:
    """Load a saved build (build.json plus one log per task), redacting every text on the way in.

    Only known keys are read, so the fixtures' test-only keys (expected, planted_secrets, description)
    never reach the agent. Log IDs are numbered 1..N in task order.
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

    info = _load_info(_mapping(data, "build", "build.json"))
    log_ids = count(1)
    jobs = tuple(_load_job(folder, job, log_ids) for job in _list(data, "jobs", "build.json"))
    return BuildRecord(info=info, jobs=jobs)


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


def _load_job(folder: Path, job: dict[str, Any], log_ids: Iterator[int]) -> JobRecord:
    where = f"job {job.get('name')!r}"
    return JobRecord(
        name=_required_text(job, "name", where),
        result=_required_text(job, "result", where),
        issues=_load_issues(job, where),
        tasks=tuple(_load_task(folder, task, log_ids, where) for task in _list(job, "tasks", where)),
    )


def _load_task(folder: Path, task: dict[str, Any], log_ids: Iterator[int], job_where: str) -> TaskRecord:
    where = f"task {task.get('name')!r} in {job_where}"
    log_path = task.get("log")
    if log_path is not None and not isinstance(log_path, str):
        raise BuildLoadError(f"{where}: 'log' must be a relative path or null, not {log_path!r}")
    log = None
    if log_path:
        log = TaskLog(log_id=next(log_ids), lines=tuple(parse_log(redact(_read_log(folder, log_path)).text)))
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
