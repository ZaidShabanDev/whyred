import re
from dataclasses import dataclass, field
from typing import Literal, Protocol

ChangeType = Literal["added", "deleted", "renamed", "modified"]
LineKind = Literal["context", "added", "removed"]

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_NO_FILE = "/dev/null"
# whyred's own line in a diff it writes, e.g. for a file whose lines it did not download.
NOTE_PREFIX = "# whyred: "


@dataclass(frozen=True)
class DiffLine:
    kind: LineKind
    old_number: int | None
    new_number: int | None
    text: str


@dataclass(frozen=True)
class Hunk:
    header: str
    lines: tuple[DiffLine, ...]


@dataclass(frozen=True)
class FileChange:
    """One changed file of a pull request, the same shape whether it comes from a diff file or Azure DevOps.

    loaded is False while only the path is known: Azure DevOps lists changed files first, lines on request.
    """

    path: str
    old_path: str | None
    change_type: ChangeType
    hunks: tuple[Hunk, ...] = ()
    binary: bool = False
    note: str | None = None
    loaded: bool = True

    @property
    def added(self) -> int:
        return sum(line.kind == "added" for hunk in self.hunks for line in hunk.lines)

    @property
    def removed(self) -> int:
        return sum(line.kind == "removed" for hunk in self.hunks for line in hunk.lines)


class PullRequestChanges(Protocol):
    """A pull request's changed files whose lines are downloaded only when asked for."""

    files: tuple[FileChange, ...]
    note: str | None

    def load(self, change: FileChange) -> FileChange:
        """The same file with its changed lines, or with a note saying why there are none."""
        ...

    def unified_diff(self, max_files: int) -> str:
        """The first max_files files as one unified diff, already redacted; the rest only by name."""
        ...


@dataclass
class _FileDraft:
    old_path: str | None = None
    new_path: str | None = None
    added: bool = False
    deleted: bool = False
    binary: bool = False
    note: str | None = None
    hunks: list[Hunk] = field(default_factory=list)


def parse_unified_diff(text: str) -> tuple[FileChange, ...]:
    """Read a unified diff (`git diff` or `diff -u`) into file changes with old and new line numbers."""
    drafts: list[_FileDraft] = []
    current: _FileDraft | None = None
    lines = text.replace("\r\n", "\n").split("\n")
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1

        if line.startswith("diff --git "):
            current = _FileDraft()
            current.old_path, current.new_path = _git_header_paths(line)
            drafts.append(current)
        elif line.startswith("--- ") and (current is None or current.hunks):
            current = _FileDraft()
            drafts.append(current)
            current.old_path = _header_path(line)
        elif current is None:
            continue
        elif line.startswith("--- "):
            current.old_path = _header_path(line)
        elif line.startswith("+++ "):
            current.new_path = _header_path(line)
        elif line.startswith("new file mode"):
            current.added = True
        elif line.startswith("deleted file mode"):
            current.deleted = True
        elif line.startswith("rename from "):
            current.old_path = _clean(line.removeprefix("rename from "))
        elif line.startswith("rename to "):
            current.new_path = _clean(line.removeprefix("rename to "))
        elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            current.binary = True
        elif line.startswith(NOTE_PREFIX):
            current.note = line.removeprefix(NOTE_PREFIX).strip()
        elif match := _HUNK_HEADER.match(line):
            hunk, index = _read_hunk(line, match, lines, index)
            current.hunks.append(hunk)

    return tuple(_finish(draft) for draft in drafts if draft.old_path or draft.new_path)


def _read_hunk(header: str, match: re.Match[str], lines: list[str], index: int) -> tuple[Hunk, int]:
    old_number, old_left = int(match[1]), int(match[2] or 1)
    new_number, new_left = int(match[3]), int(match[4] or 1)
    body: list[DiffLine] = []
    while index < len(lines) and (old_left > 0 or new_left > 0):
        line = lines[index]
        if line.startswith("\\"):
            index += 1
            continue
        sign, text = line[:1], line[1:]
        if sign == "+" and new_left > 0:
            body.append(DiffLine("added", None, new_number, text))
            new_number, new_left = new_number + 1, new_left - 1
        elif sign == "-" and old_left > 0:
            body.append(DiffLine("removed", old_number, None, text))
            old_number, old_left = old_number + 1, old_left - 1
        elif sign in (" ", "") and old_left > 0 and new_left > 0:
            # An empty line is a context line whose single space an editor trimmed.
            body.append(DiffLine("context", old_number, new_number, text))
            old_number, new_number = old_number + 1, new_number + 1
            old_left, new_left = old_left - 1, new_left - 1
        else:
            break
        index += 1
    # A "\ No newline at end of file" marker can follow the last line.
    while index < len(lines) and lines[index].startswith("\\"):
        index += 1
    return Hunk(header=header, lines=tuple(body)), index


def _finish(draft: _FileDraft) -> FileChange:
    added = draft.added or draft.old_path in (None, _NO_FILE)
    deleted = draft.deleted or draft.new_path in (None, _NO_FILE)
    if added:
        path, old_path, change_type = draft.new_path, None, "added"
    elif deleted:
        path, old_path, change_type = draft.old_path, None, "deleted"
    elif draft.old_path != draft.new_path:
        path, old_path, change_type = draft.new_path, draft.old_path, "renamed"
    else:
        path, old_path, change_type = draft.new_path, None, "modified"
    return FileChange(
        path=path,
        old_path=old_path,
        change_type=change_type,
        hunks=tuple(draft.hunks),
        binary=draft.binary,
        note=draft.note,
    )


def _git_header_paths(line: str) -> tuple[str | None, str | None]:
    rest = line.removeprefix("diff --git ")
    old, separator, new = rest.rpartition(" b/")
    if not separator or not old.startswith("a/"):
        return None, None
    return _clean(old[2:]), _clean(new)


def _header_path(line: str) -> str:
    path = line[4:].split("\t", 1)[0].strip()
    if path == _NO_FILE:
        return _NO_FILE
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return _clean(path)


def _clean(path: str) -> str:
    return path.strip().strip('"').replace("\\", "/")
