"""The MILP formulation of the DISPLIB model, the cross-check of CP-SAT (issue #237)."""

from __future__ import annotations

from typing import Any

from raildss_optimiser import cpsat, milp
from raildss_orchestrator import milpcheck
from raildss_params import load
from raildss_verifier.gates import g1
from tests.verifier.test_gates import PROBLEM


def test_the_milp_proves_the_same_optimum_as_cp_sat_on_the_displib_example() -> None:
    m = milp.solve(PROBLEM, time_limit_s=10)
    c = cpsat.solve(PROBLEM, time_limit_s=10, workers=1)
    assert m.status == c.status == "OPTIMAL"
    assert m.objective == c.objective == 10 and m.bound is not None and abs(m.bound - 10) < 1e-6
    assert m.solution is not None and m.size["constraints"] > 0


def test_a_plan_warm_started_from_a_valid_schedule_passes_g1() -> None:
    hint = cpsat.solve(PROBLEM, time_limit_s=10, workers=1).solution
    assert hint is not None and g1(PROBLEM, hint).passed
    m = milp.solve(PROBLEM, time_limit_s=10, hint=hint)
    assert m.objective == hint["objective_value"]
    assert m.solution is not None and g1(PROBLEM, m.solution).passed


def test_the_budgets_and_cp_sats_objective_at_a_time() -> None:
    reg = load()
    assert milpcheck.limits(reg) == [
        float(reg.value("opt.time_limit_s")["routine"]),
        float(reg.value("opt.time_to_quality")["curve_s"]),
    ]
    curve = {"points": [[1.0, 300.0], [10.0, 250.0], [40.0, 200.0]]}
    assert milpcheck.cpsat_at(curve, 15) == 250.0 and milpcheck.cpsat_at(curve, 0.5) is None


def test_the_report_sets_the_milp_beside_cp_sat() -> None:
    reg = load()
    lo, hi = (f"{b:g}" for b in milpcheck.limits(reg))
    one: dict[str, Any] = {"status": "FEASIBLE", "objective": 260.0, "bound": 0.0, "wall_s": 1.0, "g1": True}
    results = {"SCN-01-0": {"name": "SCN-01-0", "hint": 300.0, lo: one, hi: one | {"wall_s": 2.0}}}
    text = milpcheck.render(results, reg)
    assert "| SCN-01-0 |" in text and "## Findings" in text and "every MILP plan passes" in text
