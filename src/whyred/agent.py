import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Self

from pydantic import model_validator
from strands import Agent
from strands.hooks import AfterToolCallEvent, BeforeToolCallEvent, HookProvider, HookRegistry
from strands.types.exceptions import MaxTokensReachedException, StructuredOutputException

from whyred.budget import LogBudget
from whyred.build import FAILED_RESULTS, BuildRecord
from whyred.config import Settings
from whyred.explanation import CodeRange, EvidenceRange
from whyred.explanation import Explanation as BaseExplanation
from whyred.log_tools import LogTools
from whyred.logs import find_first_error
from whyred.models import build_model
from whyred.prompts import TASK_PROMPT, new_data_tag, system_prompt
from whyred.repo_tools import RepoTools
from whyred.sources import SourceFileError, read_source_file

# Turns left after the tool limit: one to answer, two for Strands' structured output retries.
EXTRA_TURNS = 3
STRUCTURED_OUTPUT_ATTEMPTS = 3
MAX_NAME_CHARS = 80
MAX_REJECTION_CHARS = 400
# The rest of the token cap is kept for the answer and Strands' structured output retries.
TOOL_TOKEN_SHARE = 0.7
TOOL_LIMIT_MESSAGE = (
    "[whyred: the tool call limit is reached, so this call did not run. Do not call more tools; "
    "answer now with the Explanation tool, and lower your confidence if the evidence is incomplete.]"
)
TOKEN_LIMIT_MESSAGE = (
    "[whyred: most of the token budget is used, so this call did not run. Do not call more tools; "
    "answer now with the Explanation tool, and lower your confidence if the evidence is incomplete.]"
)


@dataclass(frozen=True)
class Investigation:
    explanation: BaseExplanation
    answered_by_ai: bool
    stop_reason: str
    tool_calls: int
    tool_calls_refused: int
    log_bytes: int
    input_tokens: int
    output_tokens: int
    seconds: float
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    rejected_answers: tuple[str, ...] = ()


class AnswerRejections(HookProvider):
    """Keeps the reason each time the Explanation tool rejects an answer, for the run report."""

    def __init__(self) -> None:
        self.reasons: list[str] = []

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(AfterToolCallEvent, self.record)

    def record(self, event: AfterToolCallEvent) -> None:
        if getattr(event.selected_tool, "tool_type", None) != "structured_output":
            return
        if event.result.get("status") != "error":
            return
        text = " ".join(block["text"] for block in event.result.get("content", []) if "text" in block)
        self.reasons.append(_one_line_reason(text))


class ToolCallLimit(HookProvider):
    """Refuses tool calls after max_calls, or once most of the token cap is used, so the agent stops reading
    and answers. The answer tool always runs."""

    def __init__(self, max_calls: int, max_total_tokens: int | None = None):
        self.max_calls = max_calls
        self.token_limit = None if max_total_tokens is None else int(max_total_tokens * TOOL_TOKEN_SHARE)
        self.calls = 0
        self.refused = 0
        # Strands may start several tool calls at once.
        self._lock = threading.Lock()

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeToolCallEvent, self.check)

    def check(self, event: BeforeToolCallEvent) -> None:
        if getattr(event.selected_tool, "tool_type", None) == "structured_output":
            return
        tokens_used = _tokens_used(event)
        with self._lock:
            if self.calls >= self.max_calls:
                refusal = TOOL_LIMIT_MESSAGE
            elif self.token_limit is not None and tokens_used >= self.token_limit:
                refusal = TOKEN_LIMIT_MESSAGE
            else:
                self.calls += 1
                return
            self.refused += 1
            event.cancel_tool = refusal


def investigate(build: BuildRecord, settings: Settings, create_agent: Callable[..., Any] = Agent) -> Investigation:
    """Let the agent find why the build failed. Always returns an explanation: the no-AI guess if a hard limit stops it."""
    budget = LogBudget(settings.max_log_bytes)
    data_tag = new_data_tag()
    tool_limit = ToolCallLimit(settings.max_tool_calls, settings.max_total_tokens)
    rejections = AnswerRejections()
    agent = create_agent(
        model=build_model(settings),
        system_prompt=system_prompt(data_tag),
        tools=LogTools(build, budget, data_tag).tools + RepoTools(build, budget, data_tag).tools,
        hooks=[tool_limit, rejections],
        callback_handler=None,
    )

    explanation: BaseExplanation | None = None
    usage: dict[str, int] = {}
    cancel = threading.Event()
    deadline = threading.Timer(settings.timeout_seconds, cancel.set)
    deadline.daemon = True
    started = time.perf_counter()
    deadline.start()
    try:
        result = agent(
            TASK_PROMPT,
            structured_output_model=explanation_model_for(build),
            limits={
                "turns": settings.max_tool_calls + EXTRA_TURNS,
                "total_tokens": settings.max_total_tokens,
                "structured_output_attempts": STRUCTURED_OUTPUT_ATTEMPTS,
            },
            cancel_signal=cancel,
        )
        explanation = result.structured_output
        stop_reason = str(result.stop_reason)
        usage = result.metrics.accumulated_usage
    except MaxTokensReachedException:
        stop_reason = "max_tokens"
    except StructuredOutputException:
        stop_reason = "no_structured_output"
    finally:
        deadline.cancel()
    seconds = time.perf_counter() - started

    answered_by_ai = explanation is not None
    if explanation is None:
        explanation = fallback_explanation(build, _why_stopped(stop_reason, settings))
    return Investigation(
        explanation=explanation,
        answered_by_ai=answered_by_ai,
        stop_reason=stop_reason,
        tool_calls=tool_limit.calls,
        tool_calls_refused=tool_limit.refused,
        log_bytes=budget.used,
        input_tokens=usage.get("inputTokens", 0),
        output_tokens=usage.get("outputTokens", 0),
        seconds=seconds,
        cache_read_tokens=usage.get("cacheReadInputTokens", 0),
        cache_write_tokens=usage.get("cacheWriteInputTokens", 0),
        rejected_answers=tuple(rejections.reasons),
    )


def explanation_model_for(build: BuildRecord) -> type[BaseExplanation]:
    """The Explanation schema plus a check that every evidence range exists in this build's logs and repository.

    Strands sends a failed check back to the model, so it fixes a wrong log ID, path or line itself.
    """
    line_counts = {task.log.log_id: len(task.log.lines) for _, task in build.tasks_with_logs()}

    # Same class name, because Strands names the answer tool after the class.
    class Explanation(BaseExplanation):
        __doc__ = BaseExplanation.__doc__

        @model_validator(mode="after")
        def _check_evidence_exists(self) -> Self:
            problems = [problem for item in self.evidence if (problem := _evidence_problem(item, line_counts))]
            problems += [problem for item in self.code_evidence if (problem := _code_problem(item, build))]
            if problems:
                raise ValueError("; ".join(problems))
            return self

    return Explanation


def fallback_explanation(build: BuildRecord, why_stopped: str) -> BaseExplanation:
    """A low-confidence answer from the no-AI finder, for when the agent stopped without one."""
    stopped = f"The AI investigation stopped early: {why_stopped}."
    for job, task in build.tasks_with_logs():
        if task.result not in FAILED_RESULTS:
            continue
        finding = find_first_error(list(task.log.lines))
        if finding is None:
            continue
        return BaseExplanation(
            summary=f"whyred could not finish; the first suspicious line is in {_clip(task.name)}.",
            category="other",
            root_cause=f"{stopped} The no-AI finder's best guess is a {finding.title} on line {finding.line.number}.",
            evidence=[
                EvidenceRange(
                    log_id=task.log.log_id,
                    start_line=finding.context[0].number,
                    end_line=finding.context[-1].number,
                    shows=f"the no-AI finder's guess: {finding.title}",
                )
            ],
            code_evidence=[],
            confidence="low",
            not_sure="This line was found without AI and nobody checked it. Read the lines around it in the build log.",
        )
    return BaseExplanation(
        summary="whyred could not explain this failure; check the logs of the failed tasks.",
        category="other",
        root_cause=f"{stopped} The no-AI finder found no error line in the failed tasks.",
        evidence=[],
        code_evidence=[],
        confidence="low",
        not_sure="Nothing was checked. Open the logs of the failed tasks and start at the first error.",
    )


def _evidence_problem(item: EvidenceRange, line_counts: dict[int, int]) -> str | None:
    line_count = line_counts.get(item.log_id)
    if line_count is None:
        known = ", ".join(str(log_id) for log_id in sorted(line_counts)) or "none"
        return f"evidence log_id {item.log_id} does not exist; the log IDs in this build are {known}"
    if item.end_line > line_count:
        return (
            f"evidence lines {item.start_line}-{item.end_line} are outside log {item.log_id}, "
            f"which has lines 1-{line_count}"
        )
    return None


def _code_problem(item: CodeRange, build: BuildRecord) -> str | None:
    try:
        source = read_source_file(build.sources, item.path)
    except SourceFileError as error:
        return f"code_evidence path {item.path!r}: {error}"
    if item.end_line > len(source.lines):
        return (
            f"code_evidence lines {item.start_line}-{item.end_line} are outside {source.path}, "
            f"which has lines 1-{len(source.lines)}"
        )
    return None


def _why_stopped(stop_reason: str, settings: Settings) -> str:
    reasons = {
        "cancelled": f"it ran longer than the {settings.timeout_seconds} s time limit",
        "limit_turns": f"it reached the limit of {settings.max_tool_calls + EXTRA_TURNS} turns",
        "limit_total_tokens": f"it reached the limit of {settings.max_total_tokens} tokens",
        "limit_structured_output_attempts": "it could not produce a valid answer",
        "no_structured_output": "it could not produce a valid answer",
        "max_tokens": "the model's answer was too long",
    }
    return reasons.get(stop_reason, f"it stopped for an unexpected reason ({stop_reason})")


def _clip(text: str) -> str:
    return text if len(text) <= MAX_NAME_CHARS else text[: MAX_NAME_CHARS - 3] + "..."


def _tokens_used(event: BeforeToolCallEvent) -> int:
    # The same total the total_tokens limit checks: the whole call so far, cached tokens included.
    context = event.invocation_context
    return 0 if context is None else context.usage.get("totalTokens", 0)


def _one_line_reason(text: str) -> str:
    # Strands writes "Validation failed for X. Please fix the following errors:" and then one "- " line per error.
    _, found, details = text.partition("Please fix the following errors:")
    lines = (line.strip().removeprefix("- ").strip() for line in (details if found else text).splitlines())
    reason = "; ".join(line for line in lines if line) or "no reason given"
    return reason if len(reason) <= MAX_REJECTION_CHARS else reason[: MAX_REJECTION_CHARS - 3] + "..."
