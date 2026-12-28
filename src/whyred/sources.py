import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from whyred.redact import redact

MAX_FILE_BYTES = 1_000_000
BINARY_SNIFF_BYTES = 8192
SECRET_FILE_SUFFIXES = frozenset(
    {".pfx", ".p12", ".pem", ".key", ".snk", ".jks", ".keystore", ".publishsettings", ".kdbx"}
)
SECRET_FILE_NAMES = frozenset(
    {
        ".env",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        ".npmrc",
        ".git-credentials",
        "local.settings.json",
        "secrets.json",
    }
)
SECRET_FILE_ENDINGS = (".tfstate", ".tfstate.backup", ".pubxml.user")

# The agent's sources folder in a log path: C:\agent\_work\1\s\... (self-hosted) or /home/vsts/work/1/s/... (hosted).
_AGENT_SOURCES_PREFIX = re.compile(r"^.*?/_?work/\d+/s/", re.IGNORECASE)
_DRIVE = re.compile(r"^[A-Za-z]:")


class SourceFileError(ValueError):
    """A repository file can't be read; the message tells the agent why and what to do instead."""


class SourceFiles(Protocol):
    """Read-only access to the repository at the build's commit."""

    def read(self, path: str, max_bytes: int) -> bytes | None:
        """Return the bytes of a checked, repository-relative path, or None if there is no such file.

        Raises SourceFileError if the file is bigger than max_bytes.
        """
        ...


class FolderSourceFiles:
    """Repository files from a local folder (a test fixture or a checkout)."""

    def __init__(self, root: Path):
        self.root = root.resolve()

    def read(self, path: str, max_bytes: int) -> bytes | None:
        full_path = (self.root / path).resolve()
        if not full_path.is_relative_to(self.root) or not full_path.is_file():
            return None
        size = full_path.stat().st_size
        if size > max_bytes:
            raise SourceFileError(f"{path} is {size} bytes; whyred reads files up to {max_bytes} bytes")
        return full_path.read_bytes()


@dataclass(frozen=True)
class SourceFile:
    path: str
    lines: tuple[str, ...]


def clean_repo_path(raw_path: str) -> str:
    """Turn a path from the agent or a log into a safe repository path with '/' separators, or raise SourceFileError.

    Log paths under the agent's sources folder (C:\\agent\\_work\\1\\s\\...) are accepted and shortened.
    """
    path = raw_path.strip().strip("\"'").replace("\\", "/")
    if "\0" in path:
        raise SourceFileError("the path contains a NUL character")
    if path.startswith("/") or _DRIVE.match(path):
        shortened = _AGENT_SOURCES_PREFIX.sub("", path, count=1)
        if shortened == path:
            raise SourceFileError(
                f"{raw_path!r} is an absolute path outside the build's sources folder; "
                "use a path relative to the repository root, e.g. src/App/Program.cs"
            )
        path = shortened

    parts = [part for part in path.split("/") if part not in ("", ".")]
    if not parts:
        raise SourceFileError("the path is empty; use a path relative to the repository root, e.g. src/App/Program.cs")
    for part in parts:
        if part == "..":
            raise SourceFileError(f"{raw_path!r} goes outside the repository ('..' is not allowed)")
        # Windows drops trailing dots and spaces, so "id_rsa." or ".git." would open id_rsa or .git.
        if part != part.rstrip(". "):
            raise SourceFileError(f"{raw_path!r} has a name that ends in '.' or a space, which is not allowed")
        if part.lower() == ".git":
            raise SourceFileError("whyred does not read the .git folder")
        if ":" in part:
            raise SourceFileError(f"{raw_path!r} is not a valid repository path (':' is not allowed)")

    if is_secret_file(parts[-1]):
        raise SourceFileError(f"whyred does not read key or secret files such as {parts[-1]}")
    return "/".join(parts)


def is_secret_file(path: str) -> bool:
    name = path.replace("\\", "/").rsplit("/", 1)[-1].lower().rstrip(". ")
    return (
        name in SECRET_FILE_NAMES
        or name.startswith(".env.")
        or name.endswith(SECRET_FILE_ENDINGS)
        or Path(name).suffix in SECRET_FILE_SUFFIXES
    )


def read_source_file(sources: SourceFiles | None, raw_path: str) -> SourceFile:
    """Read one repository file as redacted, numbered-ready lines, or raise SourceFileError with the reason."""
    if sources is None:
        raise SourceFileError("no repository files are available for this build")
    path = clean_repo_path(raw_path)
    data = sources.read(path, MAX_FILE_BYTES)
    if data is None:
        raise SourceFileError(
            f"{path} does not exist at this commit; paths are relative to the repository root, "
            "e.g. src/App/Program.cs (get_pr_diff lists the changed files)"
        )
    if b"\0" in data[:BINARY_SNIFF_BYTES]:
        raise SourceFileError(f"{path} is a binary file; whyred only reads text files")

    text = redact(data.decode("utf-8-sig", errors="replace")).text
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return SourceFile(path=path, lines=tuple(line.rstrip("\r") for line in lines))
