"""An attachment whose reply is not readable JSON is asked once more.

Phase 2 never re-selects a failed row, and the malformed reply is a matter of sampling
(an unescaped quote, a second object after the first), so one bad reply used to cost the
document its summary for good.
"""

import pytest

from src.extract import attachment_pipeline as ap
from src.llm_cost import TokenBudget
from tests.test_attachment_call_shape_v2 import _row, model, reply, response, v2  # noqa: F401

TWO_OBJECTS = reply() + "\n\n" + reply("Another.")


def _ask(budget=None):
    return ap._complete_and_parse(ap._attachment_prompt(ap._Phase2Row(*_row()), _row()[2]), budget)


@pytest.mark.parametrize("shape", ["v1", "v2"])
def test_a_malformed_reply_is_asked_once_more_and_both_calls_are_charged(
    shape,
    model,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setenv("BRAIN_EXTRACT_CALL_SHAPE", shape)
    replies = iter([response(TWO_OBJECTS, tokens=(100, 50))])
    model.answer = lambda kwargs: next(replies, response(reply(), tokens=(100, 50)))
    budget = TokenBudget(1_000_000)

    assert _ask(budget)["summary"] == "A summary."
    assert (len(model.calls), budget.calls, budget.spent) == (2, 2, 300)


def test_a_second_malformed_reply_fails_the_attachment(v2, model):  # noqa: F811
    model.answer = lambda kwargs: response(TWO_OBJECTS)

    _ac, _email, extraction, error, _verdict = ap._extract_one_attachment(_row())

    assert len(model.calls) == 2
    assert extraction is None and "Failed to parse JSON" in error


def test_a_refusal_is_not_asked_again(v2, model):  # noqa: F811
    model.answer = lambda kwargs: response("", stop="refusal", category="cyber")

    ap._extract_one_attachment(_row())

    assert len(model.calls) == 1
