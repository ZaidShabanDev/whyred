import threading

import pytest

from whyred.budget import CUT_NOTE, STOP_MESSAGE, LogBudget


def test_text_within_budget_comes_back_unchanged_and_is_charged_in_utf8_bytes():
    budget = LogBudget(100)

    assert budget.spend("café") == "café"
    assert (budget.used, budget.remaining) == (5, 95)


def test_text_that_fits_exactly_uses_the_whole_budget():
    budget = LogBudget(10)

    assert budget.spend("0123456789") == "0123456789"
    assert budget.remaining == 0


def test_text_that_does_not_fit_is_cut_at_a_line_end_with_a_note():
    budget = LogBudget(15)

    assert budget.spend("line one\nline two\nline three\n") == f"line one\n{CUT_NOTE}"
    assert budget.remaining == 0


def test_one_long_line_is_cut_inside_the_line():
    assert LogBudget(4).spend("abcdefgh") == f"abcd\n{CUT_NOTE}"


def test_cut_never_splits_a_multibyte_character():
    assert LogBudget(4).spend("aéé") == f"aé\n{CUT_NOTE}"


def test_used_up_budget_returns_the_stop_message_instead_of_raising():
    budget = LogBudget(10)
    budget.spend("0123456789")

    assert budget.spend("more") == STOP_MESSAGE
    assert budget.spend("and more") == STOP_MESSAGE
    assert budget.used == 10


def test_take_returns_the_text_and_the_note_apart():
    budget = LogBudget(15)

    assert budget.take("line one\n") == ("line one\n", None)
    assert budget.take("0123456789") == ("012345", CUT_NOTE)
    assert budget.take("more") == ("", STOP_MESSAGE)


def test_take_cuts_at_a_line_end():
    assert LogBudget(15).take("line one\nline two\nline three\n") == ("line one", CUT_NOTE)


def test_notes_tell_the_agent_to_answer_now():
    assert "answer now" in CUT_NOTE
    assert "answer now" in STOP_MESSAGE


@pytest.mark.parametrize("max_bytes", [0, -1])
def test_budget_must_be_above_zero(max_bytes):
    with pytest.raises(ValueError, match="above 0"):
        LogBudget(max_bytes)


def test_parallel_tool_calls_never_overspend():
    budget = LogBudget(1_000)
    chunk = "x" * 99 + "\n"
    start_together = threading.Barrier(30)
    results: list[str] = []

    def call_tool() -> None:
        start_together.wait()
        results.append(budget.spend(chunk))

    threads = [threading.Thread(target=call_tool) for _ in range(30)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert budget.used == 1_000
    assert results.count(chunk) == 10
    assert results.count(STOP_MESSAGE) == 20
