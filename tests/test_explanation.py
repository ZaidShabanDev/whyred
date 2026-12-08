import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from strands.tools.structured_output import convert_pydantic_to_tool_spec

from whyred.explanation import MAX_EVIDENCE_RANGES, MAX_LINES_PER_RANGE, Explanation

SAMPLES = sorted((Path(__file__).parent / "fixtures" / "explanations").glob("*.json"))


def evidence(start_line: int = 44, end_line: int = 44, log_id: int = 5) -> dict:
    return {"log_id": log_id, "start_line": start_line, "end_line": end_line, "shows": "the compiler error"}


def answer(**changes) -> dict:
    values = {
        "summary": "OrderController still uses the renamed class OrderExporter.",
        "category": "compile",
        "root_cause": "The compiler cannot find OrderExporter.",
        "evidence": [evidence()],
        "suggested_fix": "Use OrderExportService.",
        "confidence": "high",
    }
    values.update(changes)
    return values


def rejection(values: dict) -> str:
    with pytest.raises(ValidationError) as error_info:
        Explanation.model_validate(values)
    return str(error_info.value)


@pytest.mark.parametrize("sample", SAMPLES, ids=lambda path: path.stem)
def test_sample_explanations_are_valid(sample):
    Explanation.model_validate_json(sample.read_text(encoding="utf-8"))


def test_there_is_a_sample_for_each_confidence():
    confidences = {json.loads(sample.read_text(encoding="utf-8"))["confidence"] for sample in SAMPLES}

    assert confidences == {"high", "medium", "low"}


def test_a_full_answer_is_accepted():
    explanation = Explanation.model_validate(answer())

    assert explanation.confidence == "high"
    assert explanation.evidence[0].log_id == 5
    assert explanation.not_sure is None


def test_text_is_stripped():
    explanation = Explanation.model_validate(answer(summary="  The build broke.  \n"))

    assert explanation.summary == "The build broke."


@pytest.mark.parametrize("not_sure", [None, "", "   "])
def test_low_confidence_needs_not_sure(not_sure):
    message = rejection(answer(confidence="low", not_sure=not_sure))

    assert "fill not_sure" in message


def test_low_confidence_may_have_no_evidence():
    explanation = Explanation.model_validate(
        answer(confidence="low", evidence=[], not_sure="No error in the logs; check the agent.")
    )

    assert explanation.evidence == []


@pytest.mark.parametrize("confidence", ["high", "medium"])
def test_high_and_medium_confidence_need_evidence(confidence):
    message = rejection(answer(confidence=confidence, evidence=[]))

    assert "needs at least one evidence range" in message


def test_evidence_range_must_not_end_before_it_starts():
    message = rejection(answer(evidence=[evidence(start_line=50, end_line=40)]))

    assert "must not be before start_line" in message


def test_evidence_range_has_a_line_limit():
    Explanation.model_validate(answer(evidence=[evidence(start_line=10, end_line=10 + MAX_LINES_PER_RANGE - 1)]))

    message = rejection(answer(evidence=[evidence(start_line=10, end_line=10 + MAX_LINES_PER_RANGE)]))

    assert f"at most {MAX_LINES_PER_RANGE} lines" in message


def test_evidence_has_a_range_limit():
    message = rejection(answer(evidence=[evidence()] * (MAX_EVIDENCE_RANGES + 1)))

    assert "evidence" in message


@pytest.mark.parametrize("field", ["log_id", "start_line"])
def test_evidence_numbers_start_at_one(field):
    item = evidence()
    item[field] = 0

    assert field in rejection(answer(evidence=[item]))


@pytest.mark.parametrize("summary", ["", "   ", "x" * 201])
def test_summary_must_be_one_short_sentence(summary):
    assert "summary" in rejection(answer(summary=summary))


@pytest.mark.parametrize("field, value", [("category", "network"), ("confidence", "very high")])
def test_unknown_choices_are_rejected(field, value):
    assert field in rejection(answer(**{field: value}))


def test_unknown_fields_are_rejected():
    assert "Extra inputs are not permitted" in rejection(answer(comment_markdown="## Hello"))


def test_strands_tool_spec_shows_the_model_every_rule():
    spec = convert_pydantic_to_tool_spec(Explanation)
    schema = spec["inputSchema"]["json"]
    spec_text = json.dumps(spec)

    assert spec["name"] == "Explanation"
    assert "Your final answer" in spec["description"]
    assert {"summary", "category", "root_cause", "evidence", "confidence"} <= set(schema["required"])
    assert "Required when confidence is low" in spec_text
    assert "$ref" not in spec_text
