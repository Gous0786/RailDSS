"""M3-01 (issue #222): the accepted plan's decisions in the freeze window reach the ground truth as orders,
not only those of the trains of each conflict."""

from __future__ import annotations

import dataclasses

from raildss_hitl.lifecycle import Status
from raildss_optimiser.greedy import Decision, Hold
from raildss_orchestrator.model import Candidate, PlanWindow, plan_window_actions, window_actions
from raildss_params import load

from .test_loop import MIN, NOW0, FakeConflict, g3, make


def _plan(name: str = "greedy", delta: float = -9.0) -> Candidate:
    """A plan that holds A (the conflict's train) and also sequences C and D, which no conflict names: C is
    held at S3 and received on line 2 there inside the freeze window, D leaves S4 after it."""
    return Candidate(
        name=name,
        plan_id="plan",
        decisions=[
            Decision("A", "S1", 2, NOW0 + 3 * MIN),
            Decision("C", "S3", 2, NOW0 + 4 * MIN),
            Decision("D", "S4", 1, NOW0 + 40 * MIN),
        ],
        holds=[Hold("A", "S1", NOW0 + 3 * MIN, 120.0), Hold("C", "S3", NOW0 + 4 * MIN, 60.0)],
        g1=None,
        g2=None,
        g3=g3(delta),
    )


def test_the_plans_other_decisions_in_the_freeze_window_become_orders() -> None:
    orch, dss, _ = make([_plan()])
    dss.script = {NOW0: [FakeConflict(2, ("A", "B"), "S1~S2")]}
    cycle = orch.tick(NOW0)
    assert cycle is not None
    window = [o for o in cycle.released if o.context.startswith("('plan_window'")]
    assert len(window) == 1 and window[0].status == str(Status.ORDER_ISSUED)
    holds, lines = orch.commitments()
    assert holds[("C", "S3")] == NOW0 + 4 * MIN and lines[("C", "S3")] == 2  # C, which no conflict names
    assert ("D", "S4") not in lines  # outside the freeze window
    assert not any(a.startswith("A ") or " A " in a for a in window[0].actions)  # A's are the conflict's


def test_no_window_orders_with_the_cap_at_zero() -> None:
    reg = load()
    params = dict(reg.parameters)
    params["opt.plan_orders"] = params["opt.plan_orders"].model_copy(
        update={"value": {"max_orders": 0, "decided_lookahead_min": 0}}
    )
    orch, dss, _ = make([_plan()])
    orch.register = reg.model_copy(update={"parameters": params})
    orch.plan_orders_max = 0
    dss.script = {NOW0: [FakeConflict(2, ("A", "B"), "S1~S2")]}
    cycle = orch.tick(NOW0)
    assert cycle is not None and not any(o.context.startswith("('plan_window'") for o in cycle.released)
    assert ("C", "S3") not in orch.commitments()[0]  # the M2 behaviour


def test_window_actions_are_the_plans_holds_and_lines_in_the_window_in_time_order() -> None:
    plan = _plan()
    got = window_actions(plan.decisions, plan.holds, (), NOW0, NOW0 + 10 * MIN, [("A", "S1")])
    assert [(a.kind, a.run_id, a.station) for a in got] == [
        ("hold_until", "C", "S3"),
        ("receive_on_line", "C", "S3"),
    ]
    assert window_actions(plan.decisions, plan.holds, ["C"], NOW0, NOW0 + 10 * MIN, [("A", "S1")]) == []
    later = dataclasses.replace(plan.decisions[-1], dep_s=NOW0 + 5 * MIN)
    with_d = window_actions([*plan.decisions[:-1], later], plan.holds, (), NOW0, NOW0 + 10 * MIN)
    assert [a.run_id for a in with_d][-1] == "D"  # ordered by time


def test_the_decided_trains_decisions_go_on_past_the_freeze_window() -> None:
    """Issue #225: the trains of a decision ordered meet again further along the line; their plan decisions
    go on to opt.plan_orders.decided_lookahead_min, the other trains' stop at the freeze window."""
    plan = _plan()
    later = [
        *plan.decisions,
        Decision("A", "S5", 1, NOW0 + 20 * MIN),  # the decided train, 20 min on
        Decision("C", "S6", 1, NOW0 + 20 * MIN),  # another train, 20 min on: not carried
    ]
    window = PlanWindow((), NOW0, NOW0 + 10 * MIN, (("A", "S1"),), ("A",), NOW0 + 30 * MIN)
    got = plan_window_actions(later, plan.holds, (), window)
    assert [(a.run_id, a.station) for a in got] == [("C", "S3"), ("C", "S3"), ("A", "S5")]
    assert PlanWindow.of_record(window.record()) == window
    assert "decided" not in PlanWindow((), NOW0, NOW0 + 10 * MIN).record()  # #222's record is unchanged


def test_the_loop_orders_the_decided_trains_further_decisions() -> None:
    plan = _plan()
    plan.decisions.append(Decision("A", "S5", 1, NOW0 + 20 * MIN))
    orch, dss, _ = make([plan])
    dss.script = {NOW0: [FakeConflict(2, ("A", "B"), "S1~S2")]}
    cycle = orch.tick(NOW0)
    assert cycle is not None
    lines = orch.commitments()[1]
    assert lines[("A", "S5")] == 1  # A's decision 20 min on: within the 30 min lookahead
    assert ("D", "S4") not in lines  # D is no decision's train, and 40 min on
