"""Per-cycle attribution of the predicted against the realised A5 change (issue #221)."""

from __future__ import annotations

from typing import Any

import pytest

from raildss_orchestrator.attribution import A5, Attribution, attribute, cycle_of_orders, markdown, spearman
from raildss_orchestrator.loop import CycleRecord, InForce, OptionRecord, RunSummary, commitments_of
from raildss_orchestrator.scenarios import with_loop
from raildss_twin import run, scenario


def test_spearman_ranks_with_ties_and_needs_two_varying_pairs() -> None:
    assert spearman([1.0, 2.0, 3.0], [10.0, 20.0, 30.0]) == pytest.approx(1.0)
    assert spearman([1.0, 2.0, 3.0], [3.0, 2.0, 1.0]) == pytest.approx(-1.0)
    assert spearman([1.0, 2.0, 2.0, 4.0], [1.0, 3.0, 2.0, 4.0]) == pytest.approx(0.9487, abs=1e-3)
    assert spearman([1.0], [1.0]) is None and spearman([1.0, 2.0], [5.0, 5.0]) is None


def test_a_later_order_at_a_train_and_station_replaces_an_earlier_one() -> None:
    orders = [
        InForce("o1", "r1", 100.0, "T1", "VZM", hold_until_s=500.0),
        InForce("o2", "r2", 200.0, "T1", "VZM", hold_until_s=700.0),
        InForce("o3", "r2", 200.0, "T2", "CPP", line_no=3),
        InForce("o4", "r3", 300.0, "T3", "PSA", ends=True),
    ]
    holds, lines, ends = commitments_of(orders)
    assert holds == {("T1", "VZM"): 700.0} and lines == {("T2", "CPP"): 3} and ends == {"T3": "PSA"}
    assert commitments_of(orders[:1])[0] == {("T1", "VZM"): 500.0}


def _cycle(k: int, now_s: float, recs: list[str]) -> CycleRecord:
    opts = [
        OptionRecord(
            rec_id=r, context="c", rank=1, candidate="greedy", actions=["a"], kpi_delta={}, status="x"
        )
        for r in recs
    ]
    return CycleRecord.model_construct(cycle=k, now_s=now_s, released=opts, candidates=[])


def test_an_order_goes_to_the_cycle_that_released_its_recommendation() -> None:
    summary = RunSummary.model_construct(cycles=[_cycle(0, 100.0, ["r1"]), _cycle(1, 400.0, ["r2"])])
    orders = [
        InForce("o1", "r1", 100.0, "T1", "VZM", hold_until_s=1.0),
        InForce("o2", "r2", 400.0, "T2", "VZM", hold_until_s=1.0),
        InForce("o3", "replan-r1", 450.0, "T3", "VZM", hold_until_s=1.0),  # re-planned: last cycle before
    ]
    assert cycle_of_orders(summary, orders) == {"o1": 0, "o2": 1, "o3": 1}


def test_the_realised_gains_add_up_to_bl0_minus_the_arm_on_a_short_window() -> None:
    world = run.load_world()
    sc = next(s for s in scenario.load_library_v1() if s.id == "SCN-10")
    summary, comp = with_loop(world, sc, "BL-1", 240.0, attribution=True)  # two cycles of the greedy loop
    att: Attribution = comp["attribution"]
    assert summary.orders > 0 and att.rows
    assert att.notes == []  # the replay under every order is the arm's own day
    assert att.a5_all == pytest.approx(comp["arms"]["BL-1"][A5])
    assert att.a5_none == pytest.approx(comp["arms"]["BL-0"][A5])
    assert sum(r.realised_min for r in att.rows) == pytest.approx(att.realised_total)
    accepted = [r for r in att.rows if r.orders_issued]
    assert accepted and all(
        r.predicted_min is not None and r.decisions >= r.orders_in_force for r in accepted
    )
    text = markdown(att, "SCN-10")
    assert "| Cycle | Time | Option |" in text and "Spearman" in text
    again = Attribution.from_dict(att.as_dict())
    assert again.as_dict() == att.as_dict()


def test_the_replays_are_deterministic() -> None:
    world = run.load_world()
    sc = next(s for s in scenario.load_library_v1() if s.id == "SCN-10")
    from raildss_orchestrator.scenarios import loop_for

    loop, a, b, known = loop_for(world, sc, "BL-1", 240.0)
    summary = loop.run(a, b, 120.0)
    kw: dict[str, Any] = {
        "closures": known["closures"],
        "exit_windows": known["exits"],
        "incidents": known["incidents"],
        "entry_delays": known["delays"],
    }
    first = attribute(world, sc.wtt_date, loop, summary, **kw)
    again = attribute(world, sc.wtt_date, loop, summary, fork=False, **kw)  # in process: the same numbers
    assert first.as_dict() == again.as_dict()
