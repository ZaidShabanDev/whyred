"""A pull request's changed files and the repository's files, read through the Azure DevOps REST API.

Endpoints and what is not documented: docs/Azure_DevOps_Integration/azure_devops_integration_notes.md, section 5.
"""

import difflib
from typing import Any, Self

from whyred.changes import NOTE_PREFIX, FileChange, parse_unified_diff
from whyred.platforms.azure_devops import AzureDevOpsClient, AzureDevOpsError, ResponseTooLargeError
from whyred.platforms.azure_devops_comments import PullRequest
from whyred.redact import redact
from whyred.sources import BINARY_SNIFF_BYTES, MAX_FILE_BYTES, SourceFileError, is_secret_file

MAX_CHANGED_FILES = 2000
# JSON can write one character as \uXXXX, so a file's JSON answer can be up to 6 times its size.
JSON_SIZE_FACTOR = 6
CHANGED_AFTER_BUILD = (
    "the pull request changed after this build ran; these changes are from its newest version, "
    "so their line numbers may not match the logs"
)
NO_MERGE_COMMIT = (
    "the pull request has no merge commit; these changes compare its branch with the commit it started from, "
    "so their line numbers may not match the logs"
)
SECRET_FILE_NOTE = "a key or secret file: whyred does not download its contents"
NOT_SAVED_NOTE = "whyred saved the lines of the first {max_files} changed files only"


class BinaryFileError(SourceFileError):
    """The file is binary, so it has no lines to show."""


class AzureRepositoryFiles:
    """The repository's files at one commit, each downloaded the first time it is read."""

    def __init__(self, client: AzureDevOpsClient, repository_id: str, commit: str):
        self._client = client
        self._repository_id = repository_id
        self._commit = commit
        self._read: dict[str, bytes | None | SourceFileError] = {}

    def read(self, path: str, max_bytes: int) -> bytes | None:
        if path not in self._read:
            try:
                self._read[path] = read_file(self._client, self._repository_id, path, self._commit, max_bytes)
            except SourceFileError as error:
                self._read[path] = error
        result = self._read[path]
        if isinstance(result, SourceFileError):
            raise result
        return result


def read_file(client: AzureDevOpsClient, repository_id: str, path: str, commit: str, max_bytes: int) -> bytes | None:
    """One file's bytes at a commit, or None if it does not exist there. Problems become SourceFileError."""
    too_big = f"{path} is bigger than {max_bytes} bytes; whyred reads files up to {max_bytes} bytes"
    try:
        item = client.get_limited_json(
            f"git/repositories/{repository_id}/items",
            max_bytes * JSON_SIZE_FACTOR,
            {
                "path": f"/{path}",
                "includeContent": "true",
                "includeContentMetadata": "true",
                "versionDescriptor.version": commit,
                "versionDescriptor.versionType": "commit",
            },
        )
    except ResponseTooLargeError:
        raise SourceFileError(too_big) from None
    except AzureDevOpsError as error:
        raise SourceFileError(f"{path} could not be read from the server ({error})") from error

    # The docs' sample wraps the item in {"count": 1, "value": [...]}; the schema shows the item alone.
    if isinstance(item, dict) and isinstance(item.get("value"), list):
        item = item["value"][0] if item["value"] else None
    if not isinstance(item, dict) or item.get("isFolder") or str(item.get("gitObjectType") or "").lower() == "tree":
        return None
    if (item.get("contentMetadata") or {}).get("isBinary"):
        raise BinaryFileError(f"{path} is a binary file; whyred only reads text files")
    content = item.get("content")
    data = content.encode("utf-8") if isinstance(content, str) else b""
    if len(data) > max_bytes:
        raise SourceFileError(too_big)
    return data


class AzurePullRequestChanges:
    """A pull request's changed files. Each file's lines are downloaded and diffed the first time they are asked for.

    The diff compares the target branch with the merge commit that was built, so its new line numbers match the
    logs and read_repo_file.
    """

    def __init__(
        self,
        client: AzureDevOpsClient,
        repository_id: str,
        files: tuple[FileChange, ...],
        base_commit: str,
        head_commit: str,
        note: str | None = None,
        target_branch: str | None = None,
    ):
        self._client = client
        self._repository_id = repository_id
        self.files = files
        self._base_commit = base_commit
        self._head_commit = head_commit
        self.note = note
        self.target_branch = target_branch
        self._diff_texts: dict[str, str] = {}

    @classmethod
    def read(cls, client: AzureDevOpsClient, pull_request: PullRequest, built_commit: str | None) -> Self:
        """Read the changed file list and which commits to compare; no file contents yet."""
        details = client.get_json(f"git/pullrequests/{pull_request.number}")
        iterations_path = f"git/repositories/{pull_request.repository_id}/pullRequests/{pull_request.number}/iterations"
        iterations = _values(client.get_json(iterations_path))
        if not iterations:
            raise AzureDevOpsError(f"pull request {pull_request.number} has no iterations")
        last = max(iterations, key=lambda iteration: iteration.get("id") or 0)
        files, cut = _changed_files(client, f"{iterations_path}/{last.get('id')}/changes")

        base = _commit_id(details.get("lastMergeTargetCommit"))
        head = _commit_id(details.get("lastMergeCommit"))
        notes = []
        if base and head:
            if head != built_commit:
                notes.append(CHANGED_AFTER_BUILD)
        else:
            base, head = _commit_id(last.get("commonRefCommit")), _commit_id(last.get("sourceRefCommit"))
            notes.append(NO_MERGE_COMMIT)
        if not base or not head:
            raise AzureDevOpsError(f"pull request {pull_request.number}: the server did not say which commits to compare")
        if cut:
            notes.append(f"only the first {MAX_CHANGED_FILES} changed files are listed")

        target = details.get("targetRefName")
        return cls(
            client,
            pull_request.repository_id,
            files,
            base,
            head,
            note="; ".join(notes) or None,
            target_branch=redact(target).text if isinstance(target, str) else None,
        )

    def load(self, change: FileChange) -> FileChange:
        if change.loaded:
            return change
        parsed = parse_unified_diff(self._diff_text(change))
        return parsed[0] if parsed else FileChange(change.path, change.old_path, change.change_type)

    def unified_diff(self, max_files: int) -> str:
        parts = []
        for index, change in enumerate(self.files):
            if index < max_files:
                parts.append(self._diff_text(change))
            else:
                parts.append(_with_note(_git_header(change), NOT_SAVED_NOTE.format(max_files=max_files)))
        return "".join(parts)

    def _diff_text(self, change: FileChange) -> str:
        if change.path not in self._diff_texts:
            self._diff_texts[change.path] = self._make_diff_text(change)
        return self._diff_texts[change.path]

    def _make_diff_text(self, change: FileChange) -> str:
        header = _git_header(change)
        old_path = change.old_path or change.path
        if is_secret_file(change.path) or is_secret_file(old_path):
            return _with_note(header, SECRET_FILE_NOTE)
        try:
            before = [] if change.change_type == "added" else self._lines(old_path, self._base_commit)
            after = [] if change.change_type == "deleted" else self._lines(change.path, self._head_commit)
        except BinaryFileError:
            return "\n".join([*header, f"Binary files a/{old_path} and b/{change.path} differ"]) + "\n"
        except SourceFileError as error:
            return _with_note(header, str(error))

        old_name = "/dev/null" if change.change_type == "added" else f"a/{old_path}"
        new_name = "/dev/null" if change.change_type == "deleted" else f"b/{change.path}"
        diff = list(difflib.unified_diff(before, after, old_name, new_name, lineterm=""))
        if not diff and change.change_type == "modified":
            return _with_note(header, "no changed lines between the target branch and the commit that was built")
        return "\n".join([*header, *diff]) + "\n"

    def _lines(self, path: str, commit: str) -> list[str]:
        data = read_file(self._client, self._repository_id, path, commit, MAX_FILE_BYTES)
        if data is None:
            return []
        if b"\0" in data[:BINARY_SNIFF_BYTES]:
            raise BinaryFileError(path)
        # Redaction keeps the line count, so the diff's line numbers stay right.
        lines = redact(data.decode("utf-8-sig", errors="replace")).text.split("\n")
        if lines[-1] == "":
            lines.pop()
        return [line.rstrip("\r") for line in lines]


def _changed_files(client: AzureDevOpsClient, changes_path: str) -> tuple[tuple[FileChange, ...], bool]:
    """Every changed file, page by page; True when the list stopped at MAX_CHANGED_FILES."""
    files: list[FileChange] = []
    skip = 0
    while True:
        # $compareTo=0 compares with the commit the branch started from: the whole pull request.
        page = client.get_json(changes_path, **{"$top": MAX_CHANGED_FILES, "$skip": skip, "$compareTo": 0})
        files += [change for change in map(_file_change, page.get("changeEntries") or []) if change is not None]
        next_skip = page.get("nextSkip") or 0
        has_more = next_skip > skip
        if len(files) >= MAX_CHANGED_FILES or not has_more:
            cut = len(files) > MAX_CHANGED_FILES or (len(files) == MAX_CHANGED_FILES and has_more)
            return tuple(files[:MAX_CHANGED_FILES]), cut
        skip = next_skip


def _file_change(entry: dict[str, Any]) -> FileChange | None:
    item = entry.get("item") or {}
    if item.get("isFolder") or str(item.get("gitObjectType") or "").lower() == "tree":
        return None
    path = _repo_path(item.get("path"))
    if path is None:
        return None
    # changeType may hold several values, e.g. "edit, rename"; that is not documented, so all are read.
    kinds = {part.strip().lower() for part in str(entry.get("changeType") or "").split(",")}
    original = _repo_path(entry.get("originalPath"))
    if "delete" in kinds:
        return FileChange(path, None, "deleted", loaded=False)
    if "add" in kinds:
        return FileChange(path, None, "added", loaded=False)
    if original and original != path:
        return FileChange(path, original, "renamed", loaded=False)
    return FileChange(path, None, "modified", loaded=False)


def _git_header(change: FileChange) -> list[str]:
    old_path = change.old_path or change.path
    header = [f"diff --git a/{old_path} b/{change.path}"]
    if change.change_type == "added":
        header.append("new file mode 100644")
    elif change.change_type == "deleted":
        header.append("deleted file mode 100644")
    elif change.change_type == "renamed":
        header += [f"rename from {old_path}", f"rename to {change.path}"]
    return header


def _with_note(header: list[str], note: str) -> str:
    return "\n".join([*header, f"{NOTE_PREFIX}{note}"]) + "\n"


def _repo_path(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip().lstrip("/") or None


def _commit_id(commit: Any) -> str | None:
    value = commit.get("commitId") if isinstance(commit, dict) else None
    return value if isinstance(value, str) and value else None


def _values(data: Any) -> list[dict[str, Any]]:
    """List answers come as a bare array or as {"count": n, "value": [...]}; the docs show both."""
    values = data.get("value") if isinstance(data, dict) else data
    return [value for value in values or [] if isinstance(value, dict)]
