"""The hourly sync's stages must sum to less than its unit timeout.

`sb-outlook-sync` ran under `TimeoutStartSec=600` (20 minutes since
2026-09-11, catchup-timeout.conf). Its stages were budgeted
independently — some by count, some not at all — and bounding them one at a
time failed three times in a row on 2026-08-18: registration (#24), then Phase 2
by count (#27), then Phase 1 (#28). Each fix stopped one overrun and revealed
the next, because independent per-stage limits cannot sum to a guarantee. Every
scheduled run that day was SIGTERMed at ten minutes, with only the 90 s retry
completing.

This file is the missing guarantee: the budgets are asserted together, so
raising any one of them fails here rather than in production ten minutes later.

Both slow stages needed a wall-clock bound rather than a count, for opposite
reasons. Phase 1 varies by three orders of magnitude per item (a text part is
~0.1 s, OCR — the most common extraction_method in this corpus — or a 30 MB
.xlsb workbook runs for minutes). Phase 2 is network-bound, so 25 calls read as
modest and cost 6-8 minutes at ~15-25 s each. The giveaway on the last failed
run was 1 min 20 s of CPU across 11 min 30 s of wall clock.
"""

import pytest

from src.llm_deadline import _UNIT_TIMEOUT_SECONDS
from src.pipeline.sync import (
    CHUNK_EMBED_SYNC_DEADLINE_S,
    CONSOLIDATE_SYNC_DEADLINE_S,
    CONVERSATION_SYNC_DEADLINE_S,
    EXTRACT_DEADLINE_BY_UNIT_S,
    EXTRACT_SYNC_DEADLINE_S,
    IMAGE_CLASSIFY_SYNC_BUDGET_S,
    PHASE1_SYNC_DEADLINE_S,
    PHASE2_SYNC_DEADLINE_S,
    SYNC_FIXED_WORK_S,
    SYNC_UNIT_TIMEOUT_S,
    SYNC_WRAPPER_FETCH_OBSERVED_S,
)


def _sync_command_s(extract_s: float) -> float:
    """One `src.cli sync` with ``extract_s`` for Step 2."""
    return (
        SYNC_FIXED_WORK_S
        + extract_s
        + PHASE1_SYNC_DEADLINE_S
        + PHASE2_SYNC_DEADLINE_S
        + CONVERSATION_SYNC_DEADLINE_S
        + IMAGE_CLASSIFY_SYNC_BUDGET_S
        + CHUNK_EMBED_SYNC_DEADLINE_S
        + CONSOLIDATE_SYNC_DEADLINE_S
    )


def _worst_case_run_s() -> float:
    """The hourly unit: the wrapper's mail fetch, then the sync, one timeout.

    The fetch was once folded into SYNC_FIXED_WORK_S and then dropped from the
    sum because it runs before the command, although the unit pays for it."""
    return SYNC_WRAPPER_FETCH_OBSERVED_S + _sync_command_s(EXTRACT_SYNC_DEADLINE_S)


def test_all_stage_budgets_fit_inside_the_unit_timeout():
    worst = _worst_case_run_s()

    assert worst < SYNC_UNIT_TIMEOUT_S, (
        f"stages sum to {worst:.0f}s against a {SYNC_UNIT_TIMEOUT_S:.0f}s timeout"
    )


def test_the_sum_keeps_real_margin():
    """Landing just inside means one slow Vertex call reintroduces the timeout.
    The failures being guarded here were 15-90 s over, not milliseconds."""
    worst = _worst_case_run_s()

    assert worst < SYNC_UNIT_TIMEOUT_S * 0.85, (
        f"only {SYNC_UNIT_TIMEOUT_S - worst:.0f}s of headroom"
    )


def test_image_step_does_not_claim_most_of_the_run():
    """IMAGE_CLASSIFY_BUDGET_S defaults to 480 s because it was sized for the
    30-minute daily/catch-up units. Inherited unchanged it takes 80% of this
    unit, which is why runs still died once Step 6 was bounded."""
    assert IMAGE_CLASSIFY_SYNC_BUDGET_S < SYNC_UNIT_TIMEOUT_S * 0.25


def test_the_two_llm_bound_stages_are_budgeted_in_time_not_count():
    """Regression guard on the shape of the fix: these must stay floats used as
    deadlines. A count reintroduces the bug the moment per-item cost changes."""
    assert isinstance(PHASE1_SYNC_DEADLINE_S, float)
    assert isinstance(PHASE2_SYNC_DEADLINE_S, float)


def test_conversation_step_is_budgeted_in_time_not_count():
    """Step 7 was the last stage with no bound of any kind. The sum above only
    ever counted it because this file asserted a 30 s allowance that nothing in
    `cmd_sync` enforced, so the guarantee was arithmetic over a number that
    production was free to ignore. On 2026-09-05 it exported 32 conversations
    and extracted them one at a time with `limit=0`, which is how every run
    between 23:28 on 2026-09-04 and 05:03 the next morning was SIGTERMed at the
    600 s mark seconds after printing `Sync complete`."""
    assert isinstance(CONVERSATION_SYNC_DEADLINE_S, float)


def test_cmd_sync_actually_passes_the_conversation_deadline():
    """The constant existing is not the fix; `cmd_sync` handing it to
    `run_conversation_extraction` is. The old call site took no arguments at
    all, so the default `limit=0` ran the whole pending list unbounded."""
    import inspect

    from src.pipeline import sync

    src = inspect.getsource(sync.run)

    assert "run_conversation_extraction(" in src
    assert "CONVERSATION_SYNC_DEADLINE_S" in src


def test_conversation_extraction_accepts_a_deadline():
    """The parameter has to exist on the callee for the call site to mean
    anything. Asserted separately so a rename fails here and names the reason."""
    import inspect

    from src.extract.local import run_conversation_extraction

    params = inspect.signature(run_conversation_extraction).parameters

    assert "deadline_s" in params


# --- The Teams sync has the same shape and the same unit timeout -------------
# Bounding only its pull was not enough: the run still died because Step 5 ran
# with limit=0 and 804 threads came up pending the moment the full chat corpus
# was restored. Asserting the sum is what stops that being discovered in
# production ten minutes at a time.

from src.pipeline.teams_sync import (  # noqa: E402
    TEAMS_BOUND_OBSERVED_S,
    TEAMS_DISCOVER_OBSERVED_S,
    TEAMS_EMBED_OBSERVED_S,
    TEAMS_EXTRACT_DEADLINE_S,
    TEAMS_MRI_OBSERVED_S,
    TEAMS_PULL_DEADLINE_S,
    TEAMS_SHADOW_BUDGET_S,
    TEAMS_UNIT_TIMEOUT_S,
)


def _worst_case_teams_run_s() -> float:
    return (
        TEAMS_DISCOVER_OBSERVED_S
        + TEAMS_PULL_DEADLINE_S
        + TEAMS_BOUND_OBSERVED_S
        + TEAMS_MRI_OBSERVED_S
        + TEAMS_EXTRACT_DEADLINE_S
        + TEAMS_EMBED_OBSERVED_S
        + TEAMS_SHADOW_BUDGET_S
    )


def test_teams_stage_budgets_fit_inside_the_unit_timeout():
    worst = _worst_case_teams_run_s()

    assert worst < TEAMS_UNIT_TIMEOUT_S, (
        f"teams stages sum to {worst:.0f}s against a {TEAMS_UNIT_TIMEOUT_S:.0f}s timeout"
    )


def test_teams_sum_keeps_real_margin():
    worst = _worst_case_teams_run_s()

    assert worst < TEAMS_UNIT_TIMEOUT_S * 0.85, (
        f"only {TEAMS_UNIT_TIMEOUT_S - worst:.0f}s of headroom"
    )


def test_teams_discover_is_budgeted_even_though_it_is_unbounded():
    """Step 1 has no internal limit and measured 86.4 s against 1,219 chats. It
    still has to be counted, or the sum silently understates the run."""
    assert TEAMS_DISCOVER_OBSERVED_S >= 86.4


def test_the_modelled_timeout_is_the_one_llm_deadline_budgets_against():
    """Two copies of one number is how both went stale at 600 while the unit
    ran at 1200."""
    assert _UNIT_TIMEOUT_SECONDS["sb-outlook-sync"] == SYNC_UNIT_TIMEOUT_S


@pytest.mark.parametrize("unit", ["sb-daily-sync", "sb-noon-catchup"])
def test_the_backlog_units_extraction_slice_fits_their_timeout(unit):
    """Neither wrapper fetches mail. sb-daily-sync runs its backup first, inside the
    same unit; that time comes out of the extraction slice, because
    _extract_deadline_s caps Step 2 by what is left of the unit."""
    assert _sync_command_s(EXTRACT_DEADLINE_BY_UNIT_S[unit]) < _UNIT_TIMEOUT_SECONDS[unit] * 0.85


def test_the_hourly_unit_uses_the_hourly_slice():
    assert EXTRACT_DEADLINE_BY_UNIT_S["sb-outlook-sync"] == EXTRACT_SYNC_DEADLINE_S


def test_the_embedding_pass_is_handed_its_chunk_deadline():
    """Step 9 cuts and embeds new long documents. The sum above counts the 60 s only because
    the call site hands it to build_index, which stops sending chunks when it is spent."""
    import inspect

    from src.pipeline import sync

    assert "chunk_deadline_s=CHUNK_EMBED_SYNC_DEADLINE_S" in inspect.getsource(sync.run)
    assert isinstance(CHUNK_EMBED_SYNC_DEADLINE_S, float)
