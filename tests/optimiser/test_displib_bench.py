"""The DISPLIB benchmark (BM-1, issue #238): the committed instances load, G1 accepts every published best
known solution, and RailDSS's CP-SAT model solves the DISPLIB test instances as published."""

from __future__ import annotations

import json

import pytest

from raildss_optimiser import cpsat
from raildss_orchestrator import displibbench as bench
from raildss_verifier.gates import g1

KNOWN = bench.instances()
TESTS = sorted(n for n in KNOWN if n.startswith("displib_testinstances_"))
PROBLEMS = sorted(n for n in KNOWN if not n.startswith("displib_testinstances_"))


def test_the_committed_subset_loads_and_every_problem_has_a_best_known_solution() -> None:
    assert len(TESTS) == len(("headway1", "infeasible1", "infeasible2", "swapping1", "swapping2"))
    assert len(PROBLEMS) == len(json.loads((bench.DATA / "best_known.json").read_text(encoding="utf-8")))
    for name, path in KNOWN.items():
        doc = bench.load_problem(path)
        assert doc["trains"] and all("start_lb" in op for ops in doc["trains"] for op in ops), name
    assert all(bench.best_known(n)[0] is not None for n in PROBLEMS)


@pytest.mark.parametrize("name", PROBLEMS)
def test_g1_accepts_the_published_best_known_solution(name: str) -> None:
    _, path = bench.best_known(name)
    assert path is not None
    result = g1(bench.load_problem(KNOWN[name]), json.loads(path.read_text(encoding="utf-8")))
    assert result.passed, [f.detail for f in result.findings]


@pytest.mark.parametrize("name", TESTS)
def test_cp_sat_solves_the_displib_test_instances_as_published(name: str) -> None:
    doc = bench.load_problem(KNOWN[name])
    r = cpsat.solve(doc, time_limit_s=10, workers=1, strict_order=True)
    if "infeasible" in name:
        assert r.status == "INFEASIBLE"
        return
    assert r.status == "OPTIMAL" and r.solution is not None and g1(doc, r.solution).passed
    best, _ = bench.best_known(name)
    if best is not None:
        assert r.objective == best


def test_the_validator_rejects_what_is_not_a_displib_problem() -> None:
    assert bench.validate({"trains": []}) == ["no trains"]
    bad = {
        "trains": [[{"min_duration": -1, "successors": [5], "colour": "red"}]],
        "objective": [{"type": "x"}],
    }
    problems = " ".join(bench.validate(bad))
    assert "unknown fields" in problems and "min_duration" in problems and "successor 5" in problems
    assert "not op_delay" in problems and "no operation" in problems


def test_the_report_counts_matches_and_g1_results() -> None:
    row = {
        "name": "x",
        "trains": 2,
        "operations": 8,
        "limit_s": 15.0,
        "workers": 8,
        "status": "OPTIMAL",
        "objective": 30.0,
        "bound": 30.0,
        "wall_s": 0.1,
        "g1": True,
        "g1_findings": [],
        "best_known": 30.0,
        "best_known_g1": True,
        "best_known_findings": [],
    }
    text = bench.render({"x": row})
    assert "1 of 1 match it" in text and "every one passes" in text and "| x | 2 | 8 | OPTIMAL |" in text


def test_without_the_event_order_the_model_lets_two_trains_swap_and_g1_rejects_it() -> None:
    """The finding of issue #238: a simultaneous swap is a plan of the plain model that DISPLIB forbids."""
    doc = bench.load_problem(KNOWN["displib_testinstances_swapping1"])
    plain = cpsat.solve(doc, time_limit_s=10, workers=1)
    assert plain.solution is not None and not g1(doc, plain.solution).passed


def test_a_start_lower_bound_past_every_duration_is_inside_the_horizon() -> None:
    """Issue #238: a DISPLIB operation may have only a lower bound, later than the sum of all durations."""
    doc = {
        "trains": [[{"start_lb": 5000, "min_duration": 10, "resources": [], "successors": [1]},
                    {"start_lb": 0, "min_duration": 0, "resources": [], "successors": []}]],
        "objective": [],
    }  # fmt: skip
    r = cpsat.solve(doc, time_limit_s=10, workers=1)
    assert r.solution is not None and g1(doc, r.solution).passed


def test_a_resource_listed_twice_or_held_across_operations_is_one_continuous_use() -> None:
    """Issue #238: DISPLIB lets an operation list a resource twice, and a train keep a resource through
    consecutive operations (its release time counts only when it leaves)."""
    use = [{"resource": "r", "release_time": 5}, {"resource": "r", "release_time": 0}]
    doc = {
        "trains": [[
            {"start_lb": 0, "start_ub": 0, "min_duration": 10, "resources": use, "successors": [1]},
            {"start_lb": 0, "min_duration": 10, "resources": [{"resource": "r", "release_time": 5}],
             "successors": [2]},
            {"start_lb": 0, "min_duration": 0, "resources": [], "successors": []},
        ]],
        "objective": [{"type": "op_delay", "train": 0, "operation": 2, "threshold": 0, "coeff": 1}],
    }  # fmt: skip
    r = cpsat.solve(doc, time_limit_s=10, workers=1)
    assert r.status == "OPTIMAL" and r.objective == 20 and g1(doc, r.solution or {}).passed


@pytest.mark.parametrize("name", ["smi_close_4", "smi_headway_4"])  # proved optimal in under a second
def test_small_published_problems_reach_their_best_known_objective(name: str) -> None:
    doc = bench.load_problem(KNOWN[name])
    r = cpsat.solve(doc, time_limit_s=30, workers=2, strict_order=True)
    best, _ = bench.best_known(name)
    assert r.solution is not None and g1(doc, r.solution).passed and r.objective == best


def test_a_trains_zero_duration_operations_keep_their_path_order_in_the_events() -> None:
    """Issue #238: events at one instant follow each train's path, not its operation numbers."""
    problem = {
        "trains": [[
            {"start_lb": 0, "min_duration": 5, "resources": [], "successors": [2]},
            {"start_lb": 0, "min_duration": 5, "resources": [], "successors": [3]},
            {"start_lb": 0, "min_duration": 0, "resources": [], "successors": [1]},
            {"start_lb": 0, "min_duration": 0, "resources": [], "successors": []},
        ]],
        "objective": [],
    }  # fmt: skip
    events = cpsat.order_events(problem, {0: [(0, 0), (2, 5), (1, 5), (3, 10)]})
    assert [e["operation"] for e in events] == [0, 2, 1, 3]
    assert g1(problem, {"objective_value": 0, "events": events}).passed
