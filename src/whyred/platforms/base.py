from typing import Protocol

from whyred.build import BuildData


class CIPlatform(Protocol):
    """What whyred needs from a CI system. The agent never sees a platform, only the BuildRecord made from it."""

    def fetch_build(self, build_id: int) -> BuildData:
        """Read one build's jobs, tasks and logs, with every text already redacted. Read-only."""
        ...
