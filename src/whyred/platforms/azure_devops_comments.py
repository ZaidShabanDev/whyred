"""whyred's own pull request thread, and the build summary used when there is no pull request.

Endpoints and what is not documented: docs/Azure_DevOps_Integration/azure_devops_integration_notes.md, section 6.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from whyred.platforms.azure_devops import AzureDevOpsClient

# The value is the pipeline ID, so two pipelines on one pull request never overwrite each other's comment.
PIPELINE_PROPERTY = "whyred.pipeline"
COMMENT_START = "## Build "
RESOLVED_STATUSES = frozenset({"fixed", "wontfix", "closed", "bydesign"})
_LOGGING_COMMAND = re.compile(r"##vso\[", re.IGNORECASE)


@dataclass(frozen=True)
class PullRequest:
    repository_id: str
    number: int
    pipeline_id: int

    @property
    def threads_path(self) -> str:
        return f"git/repositories/{self.repository_id}/pullRequests/{self.number}/threads"


@dataclass(frozen=True)
class OwnComment:
    thread_id: int
    comment_id: int


def find_own_comment(
    client: AzureDevOpsClient, pull_request: PullRequest, own_identity_id: Callable[[], str | None]
) -> OwnComment | None:
    """Find the first comment of whyred's newest open thread for this pipeline.

    Anyone can copy the marker and the heading, so the opening comment must also be written by whyred's
    own identity. own_identity_id is called only when a thread looks like whyred's; None means unknown.
    A thread that someone resolved is left alone, so a new failure starts a new, visible thread.
    """
    threads = client.get_json(pull_request.threads_path).get("value") or []
    for thread in sorted(threads, key=lambda item: item.get("id") or 0, reverse=True):
        if thread.get("isDeleted") or _pipeline_of(thread) != str(pull_request.pipeline_id):
            continue
        if str(thread.get("status") or "").lower() in RESOLVED_STATUSES:
            continue
        comment = _first_comment(thread)
        if comment is not None and _written_by(comment, own_identity_id()):
            return OwnComment(thread["id"], comment["id"])
    return None


def create_thread(client: AzureDevOpsClient, pull_request: PullRequest, comment: str) -> int:
    body = {
        "comments": [{"parentCommentId": 0, "content": comment, "commentType": "text"}],
        "status": "active",
        "properties": {PIPELINE_PROPERTY: {"$type": "System.String", "$value": str(pull_request.pipeline_id)}},
    }
    return client.send_comment("POST", pull_request.threads_path, body)["id"]


def update_comment(client: AzureDevOpsClient, pull_request: PullRequest, own: OwnComment, comment: str) -> None:
    path = f"{pull_request.threads_path}/{own.thread_id}/comments/{own.comment_id}"
    client.send_comment("PATCH", path, {"content": comment})


def save_build_summary(comment: str, folder: Path, build_id: int) -> str:
    """Write the comment to a Markdown file and return the logging command that adds it to the build summary."""
    path = (folder / f"whyred_build_{build_id}.md").resolve()
    path.write_text(comment, encoding="utf-8", newline="\n")
    return f"##vso[task.uploadsummary]{path}"


def disarm_logging_commands(text: str) -> str:
    """Break every ##vso[ in text, because the pipeline agent would run it when whyred prints a log line."""
    return _LOGGING_COMMAND.sub("## vso[", text)


def _pipeline_of(thread: dict[str, Any]) -> str | None:
    value = (thread.get("properties") or {}).get(PIPELINE_PROPERTY)
    if isinstance(value, dict):
        value = value.get("$value")
    return None if value is None else str(value)


def _written_by(comment: dict[str, Any], identity_id: str | None) -> bool:
    author = comment.get("author")
    author_id = author.get("id") if isinstance(author, dict) else None
    return identity_id is not None and isinstance(author_id, str) and author_id.lower() == identity_id.lower()


def _first_comment(thread: dict[str, Any]) -> dict[str, Any] | None:
    """The thread's opening comment, only if it still looks like whyred's; replies are never touched."""
    comments = thread.get("comments") or []
    first = min(comments, key=lambda item: item.get("id") or 0, default=None)
    if first is None or first.get("isDeleted") or not str(first.get("content") or "").startswith(COMMENT_START):
        return None
    return first
