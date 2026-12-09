"""M3-A3 (issue #223): options are ranked and guarded on the settle horizon (the window's trains until they
have left the section), with the window's measure beside it."""

from __future__ import annotations

import pytest

from raildss_hitl.lifecycle import Status
from raildss_orchestrator.model import KPI_RANK, Candidate, judge_horizon, rank_delta
from raildss_params import load
from raildss_twin.sandbox import A5_SETTLED, C2_SETTLED

from .test_loop import MIN, NOW0, FakeConflict, candidate, make


def _judged(name: str, window: float, settled: float, hold_until: float) -> Candidate:
    cand = candidate(name, window, hold_until=hold_until)
    cand.g3.kpis["delta"] |= {A5_SETTLED: settled, C2_SETTLED: 0.5}
    return cand


def test_the_register_ranks_by_the_settled_a5_and_settles_for_at_most_its_limit() -> None:
    kpi, how = judge_horizon(load())
    assert kpi == A5_SETTLED and how is not None
    assert how.step_s > 0 and how.max_s >= how.step_s
    assert rank_delta({KPI_RANK: -3.0, A5_SETTLED: 4.0}, A5_SETTLED) == 4.0
    assert rank_delta({KPI_RANK: -3.0}, A5_SETTLED) == -3.0  # judged without the settle horizon: the window's


def test_the_m2_setting_judges_the_window_and_does_not_settle() -> None:
    reg = load()
    params = dict(reg.parameters)
    m2 = {"kpi": KPI_RANK, "step_min": 15, "max_min": 0}
    params["opt.judge_horizon"] = params["opt.judge_horizon"].model_copy(update={"value": m2})
    assert judge_horizon(reg.model_copy(update={"parameters": params})) == (KPI_RANK, None)
    bad = dict(m2, kpi="passenger_arrival_delay_min", max_min=60)
    params["opt.judge_horizon"] = params["opt.judge_horizon"].model_copy(update={"value": bad})
    with pytest.raises(ValueError):
        judge_horizon(reg.model_copy(update={"parameters": params}))


def test_an_option_that_gains_only_after_the_window_is_released() -> None:
    """SCN-02's case: nothing changes inside the window, the gain comes once the trains have left."""
    later = _judged("greedy", 0.0, -25.0, NOW0 + 3 * MIN)
    orch, dss, _ = make([later])
    dss.script = {NOW0: [FakeConflict(2, ("A", "B"), "S1~S2")]}
    cycle = orch.tick(NOW0)
    assert cycle is not None and [o.status for o in cycle.released] == [str(Status.ORDER_ISSUED)]
    assert cycle.released[0].kpi_delta[A5_SETTLED] == -25.0 and cycle.released[0].kpi_delta[C2_SETTLED] == 0.5


def test_options_are_ranked_by_the_settled_a5_not_the_window() -> None:
    window_best = _judged("greedy", -40.0, 30.0, NOW0 + 3 * MIN)  # better in the window, worse for the day
    day_best = _judged("cpsat", -5.0, -20.0, NOW0 + 6 * MIN)
    orch, dss, _ = make([window_best, day_best])
    dss.script = {NOW0: [FakeConflict(2, ("A", "B"), "S1~S2")]}
    cycle = orch.tick(NOW0)
    assert cycle is not None
    assert [o.candidate for o in cycle.released] == ["cpsat"]  # greedy loses the day: the guard drops it
