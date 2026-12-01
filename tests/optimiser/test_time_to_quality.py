"""Latency on the full section and time-to-quality curves (issue #158; DSC-06, DSC-07).

The summary and the report are checked on a small synthetic results file, and one curve is solved on the
DISPLIB example; the committed report must be the rendering of the committed results.
"""

from __future__ import annotations

from typing import Any

from raildss_optimiser.cpsat import solve
from raildss_orchestrator import benchmark
from raildss_params import load
from tests.verifier.test_gates import PROBLEM


def cycle(first: float | None, wall: float, *, disruption: bool = False, cpsat: Any = None) -> dict[str, Any]:
    return {
        "now_s": 0.0,
        "triggers": ["disruption"] if disruption else ["new_conflict"],
        "disruption": disruption,
        "candidates": 2,
        "first_plan_s": first,
        "wall_s": wall,
        "planner": "cpsat",
        "cpsat": cpsat,
    }


def doc() -> dict[str, Any]:
    routine = [
        cycle(1.0 + k / 10, 8.0 + k, cpsat={"objective": 90.0, "hint_objective": 100.0}) for k in range(20)
    ]
    routine[0]["cpsat"] = {"objective": 100.0, "hint_objective": 100.0}
    routine[1]["cpsat"] = {"objective": None, "hint_objective": 100.0}
    return {
        "latency": {
            "SCN-02": {"cycles": [*routine[:10], cycle(20.0, 40.0, disruption=True)], "instances": []},
            "SCN-01": {"cycles": routine[10:], "instances": []},
        },
        "curves": {
            "SCN-01-0": {
                "scenario": "SCN-01",
                "now_s": 0.0,
                "disruption": False,
                "trains": 20,
                "operations": 2000,
                "greedy": 100.0,
                "build_s": 4.0,
                "status": "FEASIBLE",
                "points": [[5.0, 100.0], [12.0, 80.0], [40.0, 70.0]],
                "limit_s": 60.0,
            },
            "SCN-02-0": {
                "scenario": "SCN-02",
                "now_s": 0.0,
                "disruption": True,
                "trains": 30,
                "operations": 3000,
                "greedy": 100.0,
                "build_s": 6.0,
                "status": "FEASIBLE",
                "points": [[8.0, 100.0], [20.0, 95.0]],  # nothing better than greedy by 15 s
                "limit_s": 60.0,
            },
        },
        "machine": {"platform": "test", "ortools": "x"},
    }


def test_the_best_objective_at_a_time_and_the_nearest_rank_p95() -> None:
    points = [[5.0, 100.0], [12.0, 80.0], [40.0, 70.0]]
    assert benchmark.best_at(points, 4.9) is None
    assert benchmark.best_at(points, 15.0) == 80.0
    assert benchmark.best_at(points, 60.0) == 70.0
    assert benchmark.p95(list(range(1, 21))) == 19  # nearest rank: ceil(0.95 * 20) = 19th
    assert benchmark.p95([]) is None


def test_instances_are_picked_across_the_run_a_disruption_one_first() -> None:
    items = [{"k": k, "disruption": k == 5} for k in range(10)]
    picked = benchmark.pick(items, 3)
    assert [i["k"] for i in picked] == [5, 0, 4]
    assert benchmark.pick(items, 0) == [] and benchmark.pick([], 2) == []


def test_the_summary_holds_each_tier_to_its_budget_and_dsc07_to_its_shares() -> None:
    s = benchmark.summarise(doc(), load())
    lat = s["latency"]
    assert lat["tier1"]["n"] == 20 and lat["tier1"]["p95"] == 2.8 and lat["tier1"]["met"]  # budget 10 s
    assert lat["tier2"]["p95"] == 26.0 and lat["tier2"]["met"]  # 8 + 18 s, budget 30 s
    assert lat["disruption"] == {
        "n": 1,
        "p50": 20.0,
        "p95": 20.0,
        "max": 20.0,
        "budget_s": 60.0,
        "met": True,
    }
    assert s["fallback"] == []
    d7 = s["dsc07"]
    assert (d7["instances"], d7["no_worse"], d7["better"]) == (2, 2, 1)
    assert not d7["met"]  # better on 1 of 2 < 80 %
    assert s["in_loop"] == {"solves": 20, "with_plan": 19, "no_worse": 19, "better": 18}


def test_a_missed_budget_is_the_rec02_fallback_condition_in_the_report() -> None:
    d = doc()
    d["latency"]["SCN-02"]["cycles"][-1]["first_plan_s"] = 75.0  # the disruption first plan past 60 s
    s = benchmark.summarise(d, load())
    assert s["fallback"] == ["disruption"]
    text = benchmark.render(d, load())
    assert "**Missed: disruption. The REC-02 fallback condition is recorded.**" in text
    assert "| SCN-02-0 (disruption) | 30 | 3000 | 100 | 100 | 95 |" in text


def test_a_curve_is_the_solve_trajectory_from_the_call_against_the_greedy_objective() -> None:
    hint = solve(PROBLEM, time_limit_s=10, workers=2).solution
    assert hint is not None
    item = {"scenario": "X", "now_s": 0.0, "disruption": False, "doc": PROBLEM, "hint": hint}
    c = benchmark.curve(item, limit_s=5.0, workers=2)
    assert c["greedy"] == hint["objective_value"] == 10
    assert c["points"] and all(t >= c["build_s"] for t, _ in c["points"])
    assert benchmark.best_at(c["points"], 5.0 + c["build_s"]) == 10  # the optimum, no worse than the hint


def test_the_committed_report_is_rendered_from_the_committed_results() -> None:
    doc = benchmark.load_data()
    assert doc["latency"] and doc["curves"], (
        "run `python -m raildss_orchestrator benchmark latency` and `curves`"
    )
    assert benchmark.REPORT_MD.read_text(encoding="utf-8") == benchmark.render(doc, load())
