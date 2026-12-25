import functools
import json
import re
import ssl
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import quote

import httpx
import truststore

from whyred.build import DEFAULT_PIPELINE_FILE, FAILED_RESULTS, BuildData
from whyred.config import AdoSettings
from whyred.platforms.azure_devops_comments import PullRequest, create_thread, find_own_comment, update_comment
from whyred.platforms.base import PlatformError, PostedComment
from whyred.redact import redact

# Documented for every Azure DevOps Server 2022 release; see docs/Azure_DevOps_Integration/.
API_VERSION = "7.0"
REQUEST_TIMEOUT_SECONDS = 30
MAX_ERROR_CHARS = 300
MAX_DEFINITION_BYTES = 1_000_000
LOG_CUT_LINE = "[whyred: the rest of this log was not downloaded, because the download limit of {limit} bytes is reached]"
LOG_SKIPPED_MESSAGE = "[whyred] this task's log was not downloaded, because the download limit of {limit} bytes is reached"
_PULL_REQUEST_BRANCH = re.compile(r"^refs/pull/(\d+)/merge$")
_THREADS_PATH = r"git/repositories/[0-9A-Fa-f-]{36}/pullRequests/[0-9]+/threads"
# The only writes whyred can send: a new pull request thread, and new text for one comment.
_ALLOWED_WRITES = {
    "POST": re.compile(_THREADS_PATH),
    "PATCH": re.compile(_THREADS_PATH + r"/[0-9]+/comments/[0-9]+"),
}


class AzureDevOpsError(PlatformError):
    """A call to Azure DevOps failed. The message says why and what to check; it never holds the token."""


class ResponseTooLargeError(AzureDevOpsError):
    """The answer was bigger than the caller's limit, so whyred stopped reading it."""


def system_trust() -> ssl.SSLContext:
    """Check server certificates against the OS certificate store, so a company CA works like in a browser."""
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


class AzureDevOpsClient:
    """A REST client for one Azure DevOps project: GET only, except send_comment, which writes PR comments."""

    def __init__(self, settings: AdoSettings, transport: httpx.BaseTransport | None = None):
        self._project = settings.project
        self._collection_url = settings.collection_url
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
            verify=system_trust(),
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
        return self._json(response, path)

    def own_identity_id(self) -> str:
        """The ID of the identity the token belongs to: connectionData's authenticatedUser.

        See docs/Azure_DevOps_Integration/, section 6: the endpoint has no REST reference page.
        """
        path = "_apis/connectionData"
        try:
            # Collection level, and no api-version: no documented version to ask for.
            response = self._http.get(f"{self._collection_url}/{path}", headers={"Accept": "application/json"})
        except httpx.TransportError as error:
            raise self._unreachable(error) from error
        data = self._json(response, path)
        user = data.get("authenticatedUser") if isinstance(data, dict) else None
        identity_id = user.get("id") if isinstance(user, dict) else None
        if not isinstance(identity_id, str) or not identity_id:
            raise AzureDevOpsError(f"{path}: the answer has no authenticatedUser.id")
        return identity_id

    def send_comment(self, method: str, path: str, body: dict[str, Any]) -> Any:
        """Create a pull request thread (POST) or change one comment (PATCH). Any other write is refused."""
        allowed_path = _ALLOWED_WRITES.get(method)
        if allowed_path is None or not allowed_path.fullmatch(path):
            raise ValueError(f"whyred only writes pull request comments; refused {method} {path}")
        try:
            response = self._http.request(
                method, path, params=_with_version({}), json=body, headers={"Accept": "application/json"}
            )
        except httpx.TransportError as error:
            raise self._unreachable(error) from error
        return self._json(response, path)

    def get_text(self, path: str, max_bytes: int, **params: Any) -> tuple[str, int, bool]:
        """Download a text resource, stopping after max_bytes. Returns the text, the bytes read and whether it was cut."""
        try:
            with self._http.stream(
                "GET", path, params=_with_version(params), headers={"Accept": "text/plain"}
            ) as response:
                self._check(response, path)
                if "json" in response.headers.get("content-type", ""):
                    return _cut_text(_lines_from_json(response.read()), max_bytes)
                body = _read_at_most(response, max_bytes)
        except httpx.TransportError as error:
            raise self._unreachable(error) from error
        return _cut_text(body.decode("utf-8", errors="replace"), max_bytes)

    def get_limited_json(self, path: str, max_bytes: int, params: dict[str, Any]) -> Any | None:
        """Read a JSON answer of at most max_bytes. None when the server answers 404 (nothing there).

        params is a dict, not keywords, because the Items API has a query parameter called path.
        """
        try:
            with self._http.stream(
                "GET", path, params=_with_version(params), headers={"Accept": "application/json"}
            ) as response:
                if response.status_code == 404:
                    return None
                self._check(response, path)
                if "json" not in response.headers.get("content-type", ""):
                    raise _not_json(response, path)
                body = _read_at_most(response, max_bytes)
        except httpx.TransportError as error:
            raise self._unreachable(error) from error
        if len(body) > max_bytes:
            raise ResponseTooLargeError(f"{path}: the answer is bigger than {max_bytes} bytes")
        return json.loads(body)

    def _json(self, response: httpx.Response, path: str) -> Any:
        self._check(response, path)
        if "json" not in response.headers.get("content-type", ""):
            raise _not_json(response, path)
        return response.json()

    def _check(self, response: httpx.Response, path: str) -> None:
        status = response.status_code
        about_comments = "/threads" in path
        about_code = path.startswith("git/")
        if status in (401, 403):
            if about_comments:
                needed = "Pull Request Threads (Read & write), or for a build identity 'Contribute to pull requests'"
            elif about_code:
                needed = "Code (Read), or for a build identity Read on the repository"
            else:
                needed = "Build (Read)"
            raise AzureDevOpsError(
                f"{path}: HTTP {status}: the server did not accept the token. Check that it is valid and has "
                f"{needed} on project {self._project!r}."
            )
        if 300 <= status < 400:
            location = response.headers.get("location", "somewhere else")
            raise AzureDevOpsError(
                f"{path}: HTTP {status} redirect to {location}; whyred does not follow redirects with the token. "
                "Check WHYRED_ADO_COLLECTION_URL."
            )
        if status == 404:
            what = "pull request ID, that the token may read the repository" if about_code else "build ID"
            raise AzureDevOpsError(
                f"{path}: HTTP 404: not found. Check the {what}, WHYRED_ADO_PROJECT ({self._project!r}) "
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
    """Reads a build from Azure DevOps Server into whyred's saved-build format, and posts whyred's PR comment."""

    def __init__(self, client: AzureDevOpsClient, max_download_bytes: int):
        self._client = client
        self._max_download_bytes = max_download_bytes
        self.downloaded_bytes = 0
        self.warnings: list[str] = []

    @classmethod
    def from_settings(cls, settings: AdoSettings, transport: httpx.BaseTransport | None = None) -> Self:
        return cls(AzureDevOpsClient(settings, transport), settings.max_download_bytes)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._client.close()

    def fetch_build(self, build_id: int) -> BuildData:
        """Read one build. Logs are downloaded only for the tasks of failed jobs, failed tasks first, up to the limit.

        The pull request's changes and the repository's files are read later, while the platform is open.
        A problem reading the pull request becomes a warning, so the logs still get explained.
        """
        # Imported here because azure_devops_repo imports this module.
        from whyred.platforms.azure_devops_repo import AzurePullRequestChanges, AzureRepositoryFiles

        self.warnings = []
        build = self._client.get_json(f"build/builds/{build_id}")
        timeline = self._client.get_json(f"build/builds/{build_id}/timeline")
        jobs, logs_to_fetch = _jobs_from_timeline(timeline.get("records") or [])
        logs = self._download_logs(build_id, logs_to_fetch)
        info = _build_info(build)

        commit = build.get("sourceVersion") if isinstance(build.get("sourceVersion"), str) else None
        repository = build.get("repository") or {}
        sources = None
        if str(repository.get("type") or "").lower() == "tfsgit" and isinstance(repository.get("id"), str) and commit:
            sources = AzureRepositoryFiles(self._client, repository["id"], commit)
        changes = None
        try:
            pull_request = _pull_request(build, None)
            if pull_request is not None:
                changes = AzurePullRequestChanges.read(self._client, pull_request, commit)
                info["target_branch"] = changes.target_branch
        except AzureDevOpsError as error:
            self.warnings.append(f"the pull request's changes could not be read: {error}")

        data: dict[str, Any] = {"build": info, "jobs": jobs}
        pipeline_file = self._pipeline_file(build) if sources is not None else None
        if pipeline_file:
            data["pipeline_file"] = pipeline_file
        return BuildData(
            data=data,
            logs=logs,
            extra_files={"api/build.json": _redacted_json(build), "api/timeline.json": _redacted_json(timeline)},
            pull_request=changes,
            sources=sources,
        )

    def post_comment(
        self, build_id: int, comment: str, pull_request_id: int | None = None, dry_run: bool = False
    ) -> PostedComment | None:
        """Update whyred's open thread for this pipeline on the build's pull request, or start a new one."""
        build = self._client.get_json(f"build/builds/{build_id}")
        pull_request = _pull_request(build, pull_request_id)
        if pull_request is None:
            return None

        own = find_own_comment(self._client, pull_request, functools.cache(self._own_identity_id))
        if own is None:
            thread_id = None if dry_run else create_thread(self._client, pull_request, comment)
            return PostedComment(pull_request.number, thread_id, updated=False)
        if not dry_run:
            update_comment(self._client, pull_request, own, comment)
        return PostedComment(pull_request.number, own.thread_id, updated=True)

    def _own_identity_id(self) -> str | None:
        try:
            return self._client.own_identity_id()
        except AzureDevOpsError as error:
            self.warnings.append(f"whyred could not read its own identity, so it starts a new thread: {error}")
            return None

    def _pipeline_file(self, build: dict[str, Any]) -> str | None:
        """The pipeline's YAML file from its definition; None for a classic pipeline or a deleted definition.

        `process.yamlFilename` is not documented; see docs/Azure_DevOps_Integration/, section 5.
        """
        definition_id = (build.get("definition") or {}).get("id")
        if not isinstance(definition_id, int):
            return None
        try:
            definition = self._client.get_limited_json(
                f"build/definitions/{definition_id}", MAX_DEFINITION_BYTES, {}
            )
        except (AzureDevOpsError, ValueError) as error:
            self.warnings.append(
                f"the pipeline's YAML file name could not be read, so whyred guesses {DEFAULT_PIPELINE_FILE}: {error}"
            )
            return None
        process = definition.get("process") if isinstance(definition, dict) else None
        file_name = _clean(process.get("yamlFilename")) if isinstance(process, dict) else None
        if file_name is None:
            return None
        return file_name.replace("\\", "/").lstrip("/") or None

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
        # The target branch is not on the build; fetch_build reads it from the pull request.
        "target_branch": None,
        "pull_request_id": int(pull_request[1]) if pull_request else None,
        "commit": _clean(build.get("sourceVersion")),
    }


def _pull_request(build: dict[str, Any], pull_request_id: int | None) -> PullRequest | None:
    """The build's pull request; pull_request_id replaces the one in the build's branch name."""
    repository = build.get("repository") or {}
    # A GitHub repository's builds use refs/pull/<n>/merge too, but its pull requests are not on this server.
    in_azure_repos = str(repository.get("type") or "").lower() == "tfsgit"
    if pull_request_id is None:
        branch = _PULL_REQUEST_BRANCH.match(str(build.get("sourceBranch") or ""))
        if branch is None or not in_azure_repos:
            return None
        pull_request_id = int(branch[1])
    elif not in_azure_repos:
        raise AzureDevOpsError(f"build {build.get('id')}: its repository is not an Azure Repos Git repository")

    repository_id = repository.get("id")
    pipeline_id = (build.get("definition") or {}).get("id")
    if not isinstance(repository_id, str) or not isinstance(pipeline_id, int):
        raise AzureDevOpsError(f"build {build.get('id')}: the server did not say which repository or pipeline it uses")
    return PullRequest(repository_id, pull_request_id, pipeline_id)


def _job_name(job: dict[str, Any], by_id: dict[str, dict[str, Any]], several_stages: bool) -> str:
    name = _clean(job.get("name")) or "unnamed job"
    if not several_stages:
        return name
    stage = _ancestor(job, by_id, "stage")
    stage_name = _clean(stage.get("name")) if stage else None
    if not stage_name or stage_name.casefold() == name.casefold():
        return name
    return f"{stage_name} - {name}"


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


def _read_at_most(response: httpx.Response, max_bytes: int) -> bytes:
    """Read the body, stopping after the first chunk that goes past max_bytes."""
    chunks: list[bytes] = []
    size = 0
    for chunk in response.iter_bytes():
        chunks.append(chunk)
        size += len(chunk)
        if size > max_bytes:
            break
    return b"".join(chunks)


def _not_json(response: httpx.Response, path: str) -> AzureDevOpsError:
    return AzureDevOpsError(
        f"{path}: expected JSON but got {response.headers.get('content-type') or 'no content type'} "
        "(often a sign-in page): the server did not accept the token"
    )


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
