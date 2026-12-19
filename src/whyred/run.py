"""`whyred run`: fetch a failed build, let the agent explain it, and post the comment, in one go.

Only the CIPlatform interface is used here; what to print and the exit rules are in cli.py (decision #42).
"""

from dataclasses import dataclass

from whyred.agent import Investigation, fallback_explanation, investigate
from whyred.build import FAILED_RESULTS, BuildRecord
from whyred.config import Settings
from whyred.platforms.base import CIPlatform, PlatformError, PostedComment
from whyred.redact import redact
from whyred.render import render_comment

MODEL_FAILED = "the AI model could not be used"


@dataclass(frozen=True)
class RunResult:
    """What one run did.

    posted is None when the build has no pull request, or when posting failed (post_error says why).
    model_error is set when the comment holds the no-AI answer because the model could not be used.
    """

    comment: str
    investigation: Investigation
    posted: PostedComment | None
    model_error: str | None = None
    post_error: str | None = None


def run_build(platform: CIPlatform, build_id: int, settings: Settings, dry_run: bool = False) -> RunResult | None:
    """Fetch, investigate, render and post. None when no job failed, so there is nothing to explain.

    A fetch problem raises PlatformError or BuildLoadError. A model or posting problem does not: the comment
    is still made, so the caller can post or print it.
    """
    build = platform.fetch_build(build_id).to_record()
    if not any(job.result in FAILED_RESULTS for job in build.jobs):
        return None

    model_error = None
    try:
        investigation = investigate(build, settings)
    except Exception as error:
        # Any provider error (no credentials, no model access, throttling) still gets the no-AI answer.
        model_error = redact(f"{type(error).__name__}: {error}").text
        investigation = _without_ai(build)

    comment = render_comment(investigation.explanation, build)
    try:
        posted = platform.post_comment(build_id, comment, dry_run=dry_run)
    except PlatformError as error:
        return RunResult(comment, investigation, None, model_error, post_error=str(error))
    return RunResult(comment, investigation, posted, model_error)


def _without_ai(build: BuildRecord) -> Investigation:
    return Investigation(
        explanation=fallback_explanation(build, MODEL_FAILED),
        answered_by_ai=False,
        stop_reason="model_error",
        tool_calls=0,
        tool_calls_refused=0,
        log_bytes=0,
        input_tokens=0,
        output_tokens=0,
        seconds=0.0,
    )
