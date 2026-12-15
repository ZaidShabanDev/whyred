import json
import re
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import quote

import httpx

from whyred.build import FAILED_RESULTS, BuildData
from whyred.config import AdoSettings
from whyred.redact import redact

# Documented for every Azure DevOps Server 2022 release; see docs/Azure_DevOps_Integration/.
API_VERSION = "7.0"
REQUEST_TIMEOUT_SECONDS = 30
MAX_ERROR_CHARS = 300
LOG_CUT_LINE = "[whyred: the rest of this log was not downloaded, because the download limit of {limit} bytes is reached]"
LOG_SKIPPED_MESSAGE = "[whyred] this task's log was not downloaded, because the download limit of {limit} bytes is reached"
_PULL_REQUEST_BRANCH = re.compile(r"^refs/pull/(\d+)/merge$")


class AzureDevOpsError(RuntimeError):
    """A call to Azure DevOps failed. The message says why and what to check; it never holds the token."""


class AzureDevOpsClient:
    """A read-only REST client for one Azure DevOps project. It has no method that sends anything but GET."""

    def __init__(self, settings: AdoSettings, transport: httpx.BaseTransport | None = None):
        self._project = settings.project
        base_url = f"{settings.collection_url}/{quote(settings.project, safe='')}/_apis/"
        auth = httpx.BasicAuth("", settings.token) if settings.auth == "basic" else None
        headers = {"Authorization": f"Bearer {settings.token}"} if settings.auth == "bearer" else None
        # A redirect is usually a sign-in page; following it would send the token somewhere else.
        self._http = httpx.Client(
            base_url=base_url,
            auth=auth,
            headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
            follow_redirects=False,
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def get_json(self, path: str, **params: Any) -> Any:
        try:
            response = self._http.get(path, params=_with_version(params), headers={"Accept": "application/json"})
        except httpx.TransportError as error:
            raise self._unreachable(error) from error
        self._check(response, path)
        if "json" not in response.headers.get("content-type", ""):
            raise AzureDevOpsError(
                f"{path}: expected JSON but got {response.headers.get('content-type') or 'no content type'} "
                "(often a sign-in page): the server did not accept the token"
            )
        return response.json()

    def get_text(self, path: str, max_bytes: int, **params: Any) -> tuple[str, int, bool]:
        """Download a text resource, stopping after max_bytes. Returns the text, the bytes read and whether it was cut."""
        try:
            with self._http.stream(
                "GET", path, params=_with_version(params), headers={"Accept": "text/plain"}
            ) as response:
                self._check(response, path)
                if "json" in response.headers.get("content-type", ""):
                    return _cut_text(_lines_from_json(response.read()), max_bytes)
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > max_bytes:
                        break
        except httpx.TransportError as error:
            raise self._unreachable(error) from error
        return _cut_text(b"".join(chunks).decode("utf-8", errors="replace"), max_bytes)

    def _check(self, response: httpx.Response, path: str) -> None:
        status = response.status_code
        if status in (401, 403):
            raise AzureDevOpsError(
                f"{path}: HTTP {status}: the server did not accept the token. Check that it is valid and has "
                f"Build (Read) on project {self._project!r}."
            )
        if 300 <= status < 400:
            location = response.headers.get("location", "somewhere else")
            raise AzureDevOpsError(
                f"{path}: HTTP {status} redirect to {location}; whyred does not follow redirects with the token. "
                "Check WHYRED_ADO_COLLECTION_URL."
            )
        if status == 404:
            raise AzureDevOpsError(
                f"{path}: HTTP 404: not found. Check the build ID, WHYRED_ADO_PROJECT ({self._project!r}) "
                "and WHYRED_ADO_COLLECTION_URL."
            )
        if status == 203:
            raise AzureDevOpsError(f"{path}: HTTP 203 (a sign-in page): the server did not accept the token")
        if status >= 400:
            raise AzureDevOpsError(f"{path}: HTTP {status}: {_server_message(response)}")

    def _unreachable(self, error: httpx.TransportError) -> AzureDevOpsError:
        return AzureDevOpsError(f"could not reach {self._http.base_url}: {type(error).__name__}: {error}")


@dataclass
class _LogToFetch:
    log_id: int
    task: dict[str, Any]
    failed: bool


class AzureDevOpsPlatform:
    """Reads a build from Azure DevOps Server (build, timeline, task logs) into whyred's saved-build format."""

    def __init__(self, client: AzureDevOpsClient, max_download_bytes: int):
        self._client = client
        self._max_download_bytes = max_download_bytes
        self.downloaded_bytes = 0

    @classmethod
    def from_settings(cls, settings: AdoSettings, transport: httpx.BaseTransport | None = None) -> Self:
        return cls(AzureDevOpsClient(settings, transport), settings.max_download_bytes)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._client.close()

    def fetch_build(self, build_id: int) -> BuildData:
        """Read one build. Logs are downloaded only for the tasks of failed jobs, failed tasks first, up to the limit."""
        build = self._client.get_json(f"build/builds/{build_id}")
        timeline = self._client.get_json(f"build/builds/{build_id}/timeline")
        jobs, logs_to_fetch = _jobs_from_timeline(timeline.get("records") or [])
        logs = self._download_logs(build_id, logs_to_fetch)
        return BuildData(
            data={"build": _build_info(build), "jobs": jobs},
            logs=logs,
            extra_files={"api/build.json": _redacted_json(build), "api/timeline.json": _redacted_json(timeline)},
        )

    def _download_logs(self, build_id: int, logs_to_fetch: list[_LogToFetch]) -> dict[str, str]:
        logs: dict[str, str] = {}
        self.downloaded_bytes = 0
        limit = self._max_download_bytes
        for item in sorted(logs_to_fetch, key=lambda entry: not entry.failed):
            remaining = limit - self.downloaded_bytes
            if remaining <= 0:
                item.task["log"] = None
                item.task["issues"].append({"type": "warning", "message": LOG_SKIPPED_MESSAGE.format(limit=limit)})
                continue
            text, size, cut = self._client.get_text(f"build/builds/{build_id}/logs/{item.log_id}", remaining)
            self.downloaded_bytes += size
            if cut:
                text += LOG_CUT_LINE.format(limit=limit) + "\n"
            logs[item.task["log"]] = redact(text).text
        return logs


def _jobs_from_timeline(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[_LogToFetch]]:
    """Turn timeline records into build.json jobs. Records that are not completed (whyred's own job) are left out.

    The record types (Stage, Phase, Job, Task) are not documented; see docs/Azure_DevOps_Integration/.
    """
    by_id = {record["id"]: record for record in records if record.get("id")}
    completed = [record for record in records if str(record.get("state") or "").lower() == "completed"]
    several_stages = sum(_kind(record) == "stage" for record in records) > 1
    tasks_by_job: dict[str, list[dict[str, Any]]] = {}
    for record in completed:
        if _kind(record) == "task":
            tasks_by_job.setdefault(record.get("parentId"), []).append(record)

    jobs: list[dict[str, Any]] = []
    logs_to_fetch: list[_LogToFetch] = []
    for job_record in sorted((r for r in completed if _kind(r) == "job"), key=lambda r: _position(r, by_id)):
        job_failed = _result(job_record) in FAILED_RESULTS
        tasks = []
        for task_record in sorted(tasks_by_job.get(job_record.get("id"), []), key=lambda r: r.get("order") or 0):
            log_id = (task_record.get("log") or {}).get("id")
            task = {
                "name": _clean(task_record.get("name")) or "unnamed task",
                "result": _result(task_record),
                "log": f"logs/{log_id}.log" if job_failed and isinstance(log_id, int) else None,
                "issues": _issues(task_record),
            }
            tasks.append(task)
            if task["log"]:
                logs_to_fetch.append(_LogToFetch(log_id, task, failed=task["result"] in FAILED_RESULTS))
        jobs.append(
            {
                "name": _job_name(job_record, by_id, several_stages),
                "result": _result(job_record),
                "issues": _issues(job_record),
                "tasks": tasks,
            }
        )
    return jobs, logs_to_fetch


def _build_info(build: dict[str, Any]) -> dict[str, Any]:
    branch = _clean(build.get("sourceBranch"))
    pull_request = _PULL_REQUEST_BRANCH.match(branch or "")
    return {
        "pipeline": _clean((build.get("definition") or {}).get("name")) or "unknown pipeline",
        "build_number": _clean(build.get("buildNumber")) or str(build.get("id", "unknown")),
        "reason": _clean(build.get("reason")) or "unknown",
        "source_branch": branch,
        # The target branch is not on the build; Day 11b reads it from the pull request.
        "target_branch": None,
        "pull_request_id": int(pull_request[1]) if pull_request else None,
        "commit": _clean(build.get("sourceVersion")),
    }


def _job_name(job: dict[str, Any], by_id: dict[str, dict[str, Any]], several_stages: bool) -> str:
    name = _clean(job.get("name")) or "unnamed job"
    if not several_stages:
        return name
    stage = _ancestor(job, by_id, "stage")
    stage_name = _clean(stage.get("name")) if stage else None
    return f"{stage_name} - {name}" if stage_name else name


def _ancestor(record: dict[str, Any], by_id: dict[str, dict[str, Any]], kind: str) -> dict[str, Any] | None:
    seen = {record.get("id")}
    current = by_id.get(record.get("parentId"))
    while current is not None and current.get("id") not in seen:
        if _kind(current) == kind:
            return current
        seen.add(current.get("id"))
        current = by_id.get(current.get("parentId"))
    return None


def _position(record: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> tuple[int, ...]:
    """The record's place in the run: the `order` of each ancestor from the stage down."""
    orders = []
    seen: set[str] = set()
    current: dict[str, Any] | None = record
    while current is not None and current.get("id") not in seen:
        seen.add(current.get("id"))
        orders.append(current.get("order") or 0)
        current = by_id.get(current.get("parentId"))
    return tuple(reversed(orders))


def _issues(record: dict[str, Any]) -> list[dict[str, str]]:
    issues = []
    for issue in record.get("issues") or []:
        message = _clean(issue.get("message"))
        if message:
            issues.append({"type": _clean(issue.get("type")) or "error", "message": message})
    return issues


def _kind(record: dict[str, Any]) -> str:
    return str(record.get("type") or "").lower()


def _result(record: dict[str, Any]) -> str:
    return _clean(record.get("result")) or "unknown"


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return redact(value).text.strip() or None


def _redacted_json(value: Any) -> str:
    return redact(json.dumps(value, indent=2, ensure_ascii=False)).text + "\n"


def _with_version(params: dict[str, Any]) -> dict[str, Any]:
    return {**params, "api-version": API_VERSION}


def _cut_text(text: str, max_bytes: int) -> tuple[str, int, bool]:
    text = text.removeprefix("﻿")
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text, len(data), False
    kept = data[:max_bytes].decode("utf-8", errors="ignore")
    kept = kept[: kept.rfind("\n") + 1]
    return kept, max_bytes, True


def _lines_from_json(body: bytes) -> str:
    """Some servers answer a log request with JSON: {"count": n, "value": ["line", ...]}."""
    lines = json.loads(body).get("value") or []
    return "".join(f"{line}\n" for line in lines)


def _server_message(response: httpx.Response) -> str:
    response.read()
    message = response.reason_phrase or "error"
    if "json" in response.headers.get("content-type", ""):
        try:
            message = response.json().get("message") or message
        except (ValueError, AttributeError):
            pass
    message = redact(str(message)).text
    return message if len(message) <= MAX_ERROR_CHARS else message[: MAX_ERROR_CHARS - 3] + "..."
