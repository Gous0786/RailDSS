"""Follow-up of the orders and the per-train bound (issue #161; FR-HITL-08, FV-04, FV-05).

A recommendation in execution completes when the feed reports every order executed as issued, and
diverges when one was not; a new estimated state alone (a train moving on as planned) no longer diverges
the plans in force. Options that make a train of the decision much later than BL-0 rank after those that
do not, and one offered anyway carries its reason.
"""

from __future__ import annotations

from typing import Any

import pytest

from raildss_dss.kpi import KpiReport, TrainKpi, delta
from raildss_hitl.lifecycle import Status
from raildss_orchestrator.loop import EXECUTED, Disruption, Orchestrator
from raildss_orchestrator.model import Observed
from raildss_orchestrator.twin import later_than
from raildss_twin.sandbox import Departure
from raildss_twin.sim import Closure
from tests.orchestrator.test_loop import MIN, NOW0, FakeConflict, FakeDss, candidate, make

HOLD = NOW0 + 600  # the order: hold A at S1 until then, on line 2 (tests.orchestrator.test_loop.candidate)


def executing(resource: str = "S1~S2", **kw: Any) -> tuple[Orchestrator, FakeDss, str]:
    """A recommendation accepted (headless) and acknowledged: in execution. A block conflict gives the hold
    order, a station conflict (``S1``) the line order too."""
    orch, dss, _ = make([candidate("greedy", -5.0, hold_until=HOLD)], **kw)
    dss.script = {NOW0: [FakeConflict(2, ("A", "B"), resource)]}
    orch.tick(NOW0)
    orch.tick(NOW0 + 2 * MIN)  # the station master acknowledges
    rec_id = next(r for r, x in orch.lc.recs.items() if x.decided)
    assert orch.lc.recs[rec_id].status is Status.EXECUTING
    return orch, dss, rec_id


def test_a_new_estimated_state_alone_does_not_diverge_the_plan_in_force() -> None:
    orch, dss, rec_id = executing()
    for k in range(3, 8):  # trains move on: DS-3's version changes every minute
        dss.version += 1
        orch.tick(NOW0 + k * MIN)
    assert orch.lc.recs[rec_id].status is Status.EXECUTING
    assert orch.summary(NOW0, NOW0 + 7 * MIN).material_changes == 0


def test_an_order_executed_as_issued_completes_its_recommendation() -> None:
    orch, dss, rec_id = executing()
    orch.tick(NOW0 + 3 * MIN)
    assert orch.lc.recs[rec_id].status is Status.EXECUTING  # not seen yet: still in execution
    dss.observed[("A", "S1")] = Observed(arr_s=NOW0 + 300, dep_s=HOLD + 30, line="2")
    orch.tick(NOW0 + 11 * MIN)
    assert orch.lc.recs[rec_id].status is Status.COMPLETED
    summary = orch.summary(NOW0, NOW0 + 11 * MIN)
    assert summary.follow_up == {rec_id: EXECUTED}


@pytest.mark.parametrize(
    ("resource", "call", "why"),
    [
        ("S1~S2", Observed(arr_s=NOW0 + 300, dep_s=NOW0 + 400, line="2"), "min before its hold"),
        ("S1", Observed(arr_s=NOW0 + 300, dep_s=HOLD, line="3"), "on line 3, not 2"),
        ("S1~S2", Observed(arr_s=NOW0 + 300, dep_s=HOLD + 20 * MIN, line="2"), "+20 min from the plan"),
    ],
)
def test_an_order_not_executed_as_issued_diverges_its_recommendation(
    resource: str, call: Observed, why: str
) -> None:
    orch, dss, rec_id = executing(resource)
    dss.observed[("A", "S1")] = call
    orch.tick(NOW0 + 31 * MIN)
    assert orch.lc.recs[rec_id].status is Status.DIVERGED
    assert why in orch.follow_up[rec_id]


@pytest.mark.parametrize(("shift_s", "revised"), [(20 * MIN, True), (MIN, False)])
def test_a_later_plan_revising_an_order_in_execution_diverges_it_one_within_tolerance_is_that_order(
    shift_s: float, revised: bool
) -> None:
    orch, dss, planner = make([candidate("greedy", -5.0, hold_until=HOLD)])
    dss.script = {NOW0: [FakeConflict(2, ("A", "B"), "S1~S2")]}
    orch.tick(NOW0)
    orch.tick(NOW0 + 2 * MIN)
    first = next(r for r, x in orch.lc.recs.items() if x.decided)
    assert orch.lc.recs[first].status is Status.EXECUTING
    # another decision re-decides A at S1: hold it 20 min longer, or 1 min (within the follow-up's
    # hitl.divergence_eta_tolerance_min)
    planner.cands = [candidate("greedy", -6.0, hold_until=HOLD + shift_s)]
    dss.script[NOW0 + 3 * MIN] = [FakeConflict(2, ("A", "C"), "S1~S2")]
    cycle = orch.tick(NOW0 + 3 * MIN)
    assert cycle is not None
    if revised:
        assert orch.lc.recs[first].status is Status.DIVERGED
        new = cycle.released[0].rec_id
        assert orch.follow_up[first] == f"revised by {new}"
        assert orch.commitments()[0][("A", "S1")] == HOLD + shift_s  # the revised hold is the one in force
    else:
        assert cycle.released == []  # the same order: nothing new to recommend
        assert orch.lc.recs[first].status is Status.EXECUTING


def test_a_disruption_announced_or_a_train_of_an_order_lost_is_a_material_change() -> None:
    closure = Closure("S1~S2", "UP", NOW0 + 40 * MIN, NOW0 + 60 * MIN)
    orch, _, rec_id = executing(disruptions=(Disruption(closure, NOW0 + 3 * MIN),))
    orch.tick(NOW0 + 3 * MIN)
    assert orch.lc.recs[rec_id].status is Status.DIVERGED
    assert orch.material_changes == 1

    orch, dss, rec_id = executing()
    dss.stale = frozenset({"B"})  # a train no order of the plan in force names: not material
    orch.tick(NOW0 + 3 * MIN)
    assert orch.lc.recs[rec_id].status is Status.EXECUTING
    dss.stale = frozenset({"A"})
    orch.tick(NOW0 + 4 * MIN)
    assert orch.lc.recs[rec_id].status is Status.DIVERGED


def test_options_past_the_per_train_bound_rank_after_those_within_it() -> None:
    late = candidate("greedy", -9.0, hold_until=HOLD)  # the better KPI, but A 45 min later than BL-0
    late.later_min = {"A": 45.0}
    ok = candidate("cpsat", -5.0, hold_until=HOLD + 60)
    ok.later_min = {"A": 10.0}
    orch, dss, _ = make([late, ok], auto_accept=False)
    assert orch.cap_min == 30.0  # opt.per_train_later_cap_min
    dss.script = {NOW0: [FakeConflict(2, ("A", "B"), "S1~S2")]}
    cycle = orch.tick(NOW0)
    assert cycle is not None
    assert [r.candidate for r in cycle.released] == ["cpsat", "greedy"]
    assert cycle.released[0].reason is None
    second = cycle.released[1]
    assert second.later_min == {"A": 45.0} and second.reason is not None
    assert "a verified option within the bound exists" in second.reason


def test_an_option_past_the_bound_is_accepted_only_with_its_reason_recorded() -> None:
    late = candidate("greedy", -9.0, hold_until=HOLD)
    late.later_min = {"A": 45.0, "Z": 90.0}  # Z is no train of the decision: not its options' business
    orch, dss, _ = make([late])
    dss.script = {NOW0: [FakeConflict(2, ("A", "B"), "S1~S2")]}
    cycle = orch.tick(NOW0)
    assert cycle is not None and cycle.released[0].status == Status.ORDER_ISSUED
    summary = orch.summary(NOW0, NOW0)
    assert set(summary.later_reasons) == {"A"}
    assert "A +45 min later than BL-0 (bound 30 min)" in summary.later_reasons["A"]
    assert "no verified option for this decision keeps it within the bound" in summary.later_reasons["A"]


def test_later_than_is_the_worst_departure_per_train_against_bl0() -> None:
    reference = {("A", "S1"): 100.0, ("A", "S2"): 1000.0, ("B", "S1"): 500.0}
    deps = [
        Departure(run_id="A", station="S1", line_no=1, dep_s=100.0 + 5 * MIN),
        Departure(run_id="A", station="S2", line_no=1, dep_s=1000.0 + 40 * MIN),
        Departure(run_id="B", station="S1", line_no=1, dep_s=400.0),  # earlier: not later
        Departure(run_id="C", station="S1", line_no=1, dep_s=9999.0),  # not in BL-0's window
    ]
    assert later_than(deps, reference) == {"A": 40.0}


def test_the_kpi_delta_lists_every_train_made_later() -> None:
    def report(arm: str, delays: dict[str, float]) -> KpiReport:
        return KpiReport(
            scope="s",
            arm=arm,
            policy_version="p",
            network_version="n",
            kpis={"x": 0.0},
            trains=[TrainKpi.model_construct(run_id=r, exit_delay_min=d) for r, d in delays.items()],
        )

    d = delta(
        report("DSS", {"A": 50.0, "B": 5.0, "C": 1.0, "D": 9.0}), report("BL-0", dict.fromkeys("ABCD", 4.0))
    )
    assert d["later"] == [
        {"run_id": "A", "delta_exit_delay_min": 46.0},
        {"run_id": "D", "delta_exit_delay_min": 5.0},
        {"run_id": "B", "delta_exit_delay_min": 1.0},
    ]


def test_a_train_past_the_bound_after_the_window_is_attributed_one_inside_without_a_reason_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from raildss_orchestrator import twin
    from raildss_params import load

    end = 10 * 3600.0
    bl0 = {("A", "S1"): end - 600, ("A", "S2"): end + 3600, ("B", "S1"): end - 3600, ("C", "S1"): end - 3600}
    dss = {
        ("A", "S1"): end - 600,  # on BL-0's time when the window ends
        ("A", "S2"): end + 3600 + 50 * MIN,  # 50 min behind afterwards
        ("B", "S1"): end - 3600 + 40 * MIN,  # 40 min behind inside the window, no reason
        ("C", "S1"): end - 3600 + 35 * MIN,  # inside too, but its option's reason was recorded
    }
    monkeypatch.setattr(twin.sandbox, "departures", lambda sim, *a: sim)
    later = [{"run_id": r, "delta_exit_delay_min": v} for r, v in (("A", 50.0), ("B", 40.0), ("C", 35.0))]
    out = twin.later_attribution(
        later,
        {"DSS": dss, "BL-0": bl0},
        twin.dt.date(2025, 8, 20),
        load(),
        cap_min=30.0,
        window_end_s=end,
        reasons={"C": "REC-0007: C +35 min later than BL-0 (bound 30 min): no verified option ..."},
    )
    assert set(out) == {"A", "C"}
    assert out["A"].startswith(
        "after the loop window: +0 min against BL-0 when it ended, past the bound at S2 11:50"
    )
    assert out["C"].startswith("REC-0007")
