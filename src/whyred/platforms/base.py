from dataclasses import dataclass
from typing import Protocol

from whyred.build import BuildData


@dataclass(frozen=True)
class PostedComment:
    """Where whyred's comment is. thread_id is None only for a dry run that would start a new thread."""

    pull_request_id: int
    thread_id: int | None
    updated: bool


class CIPlatform(Protocol):
    """What whyred needs from a CI system. The agent never sees a platform, only the BuildRecord made from it."""

    def fetch_build(self, build_id: int) -> BuildData:
        """Read one build's jobs, tasks and logs, with every text already redacted. Read-only."""
        ...

    def post_comment(
        self, build_id: int, comment: str, pull_request_id: int | None = None, dry_run: bool = False
    ) -> PostedComment | None:
        """Create or update whyred's own pull request comment; None when the build has no pull request.

        A dry run only reads, and returns what a real run would do.
        """
        ...
