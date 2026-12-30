from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_EVIDENCE_RANGES = 5
MAX_CODE_RANGES = 3
MAX_LINES_PER_RANGE = 15
MAX_SUMMARY_CHARS = 200
MAX_ROOT_CAUSE_CHARS = 800
MAX_SHOWS_CHARS = 200
MAX_PATH_CHARS = 300
MAX_NOTE_CHARS = 600

Category = Literal[
    "compile",
    "test",
    "dependency",
    "timeout",
    "out_of_memory",
    "configuration",
    "infrastructure",
    "other",
]
Confidence = Literal["high", "medium", "low"]


class EvidenceRange(BaseModel):
    """A few lines of one log that prove part of the explanation."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    log_id: int = Field(ge=1, description="The log ID from list_failed_jobs.")
    start_line: int = Field(ge=1, description="First line, numbered as read_log_range shows it.")
    end_line: int = Field(
        ge=1, description=f"Last line, included. At most {MAX_LINES_PER_RANGE} lines from start_line."
    )
    shows: str = Field(
        min_length=1,
        max_length=MAX_SHOWS_CHARS,
        description="What these lines prove, in one short sentence of at most "
        f"{MAX_SHOWS_CHARS} characters, e.g. 'the compiler cannot find OrderExporter'.",
    )

    @model_validator(mode="after")
    def _check_range(self) -> Self:
        _check_line_range(self.start_line, self.end_line)
        return self


class CodeRange(BaseModel):
    """A few lines of a repository file, at the pull request's commit, that show where the code is wrong."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    path: str = Field(
        min_length=1,
        max_length=MAX_PATH_CHARS,
        description="The file's path in the repository, as get_pr_diff or read_repo_file shows it, "
        "e.g. 'Contoso.Web/Controllers/OrderController.cs'.",
    )
    start_line: int = Field(ge=1, description="First line, numbered as read_repo_file shows it.")
    end_line: int = Field(
        ge=1, description=f"Last line, included. At most {MAX_LINES_PER_RANGE} lines from start_line."
    )
    shows: str = Field(
        min_length=1,
        max_length=MAX_SHOWS_CHARS,
        description="What these lines show, in one short sentence of at most "
        f"{MAX_SHOWS_CHARS} characters, e.g. 'still creates the renamed OrderExporter'.",
    )

    @model_validator(mode="after")
    def _check_range(self) -> Self:
        _check_line_range(self.start_line, self.end_line)
        return self


def _check_line_range(start_line: int, end_line: int) -> None:
    if end_line < start_line:
        raise ValueError(f"end_line ({end_line}) must not be before start_line ({start_line})")
    if end_line - start_line + 1 > MAX_LINES_PER_RANGE:
        raise ValueError(
            f"an evidence range holds at most {MAX_LINES_PER_RANGE} lines; "
            "pick only the lines that prove the point, or split it into two ranges"
        )


class Explanation(BaseModel):
    """Your final answer: why the build failed, for the developer who opened the pull request.

    Point to evidence by log ID and line numbers only; the real log lines are added for you.
    Prefer confidence low with an honest not_sure over a confident guess.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    summary: str = Field(
        min_length=1,
        max_length=MAX_SUMMARY_CHARS,
        description=f"One sentence of at most {MAX_SUMMARY_CHARS} characters a developer understands at a glance: "
        "what broke and why.",
    )
    category: Category = Field(description="The kind of failure.")
    root_cause: str = Field(
        min_length=1,
        max_length=MAX_ROOT_CAUSE_CHARS,
        description=f"Up to 3 sentences, at most {MAX_ROOT_CAUSE_CHARS} characters: the line that says why it "
        "failed, not the 'exited with code 1' alarm, and what led to it.",
    )
    evidence: list[EvidenceRange] = Field(
        max_length=MAX_EVIDENCE_RANGES,
        description=f"1 to {MAX_EVIDENCE_RANGES} log ranges that prove the root cause, most important first. "
        "Empty only when confidence is low and nothing in the logs points at a cause.",
    )
    code_evidence: list[CodeRange] = Field(
        max_length=MAX_CODE_RANGES,
        description=f"0 to {MAX_CODE_RANGES} ranges of repository files you have read with read_repo_file that "
        "show where the code is wrong, e.g. the line that still uses a renamed class. "
        "Empty when the cause is not in the code.",
    )
    suggested_fix: str | None = Field(
        default=None,
        max_length=MAX_NOTE_CHARS,
        description="What to change, as concretely as the evidence allows (file, line, value), "
        f"in at most {MAX_NOTE_CHARS} characters. Leave it out rather than guess.",
    )
    confidence: Confidence = Field(
        description="high: the evidence clearly shows the cause. medium: very likely, with one gap. "
        "low: not sure."
    )
    not_sure: str | None = Field(
        default=None,
        max_length=MAX_NOTE_CHARS,
        description=f"What is not certain and where a person should look next, in at most {MAX_NOTE_CHARS} "
        "characters. Required when confidence is low; use it for the gap when confidence is medium.",
    )

    @model_validator(mode="after")
    def _check_confidence(self) -> Self:
        if self.confidence == "low" and not self.not_sure:
            raise ValueError("confidence is low, so fill not_sure: say what is uncertain and where to look next")
        if self.confidence != "low" and not self.evidence:
            raise ValueError(
                f"confidence {self.confidence} needs at least one evidence range; "
                "with no evidence, set confidence to low and fill not_sure"
            )
        return self
