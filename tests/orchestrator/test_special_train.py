"""SCN-11: an unplanned special train is a loop disruption (issue #239, M3-F1).

The special train is in the world from the start (the ground truth, the planners' runs, the KPI arms); the
DSS learns its path and class when it is announced (``dss.special_train_notice_min`` before it enters), so
DS-4 predicts it and DS-5 detects its conflicts; greedy and CP-SAT plan it with its class.
"""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from raildss_dss.state import PlanDirectory
from raildss_optimiser.greedy import GreedyDispatcher
from raildss_orchestrator import scenarios
from raildss_twin import run, scenario

SCN11 = next(s for s in scenario.load_library_v1() if s.id == "SCN-11")
SPECIAL = "SPL-11@2025-08-18"


@pytest.fixture(scope="module")
def world() -> run.World:
    return run.load_world()


def test_a_worlds_extra_plans_join_their_own_day_only(world: run.World) -> None:
    special = scenario.special_plans(world, SCN11)
    assert [p.run_id for p in special] == [SPECIAL]
    with_it = dataclasses.replace(world, extra_plans=tuple(special))
    day = SCN11.wtt_date
    ids = [p.run_id for p in run.plans_for(with_it, day)[0]]
    assert SPECIAL in ids and SPECIAL not in [p.run_id for p in run.plans_for(world, day)[0]]
    other = [p.run_id for p in run.plans_for(with_it, day + dt.timedelta(days=1))[0]]
    assert SPECIAL not in other


def test_an_announced_path_gives_the_dss_the_train_and_its_class() -> None:
    directory = PlanDirectory.from_published()
    assert directory.path(SPECIAL) is None  # no WTT path: unknown until announced
    directory.add_path(SPECIAL, ["KTV", "KPL", "ALM"], "mail_express")
    assert directory.path(SPECIAL) == ["KTV", "KPL", "ALM"]
    assert directory.priority_class(SPECIAL) == "mail_express"


def test_greedy_weights_a_train_with_no_wtt_service_by_its_own_class(world: run.World) -> None:
    (special,) = scenario.special_plans(world, SCN11)
    dispatcher = GreedyDispatcher(world)
    plain = dataclasses.replace(special, category="")
    assert dispatcher.weight(special, {}) == dispatcher.weights["mail_express"]
    assert dispatcher.weight(plain, {}) == dispatcher.weights["passenger"]


def test_the_scn11_loop_knows_the_special_train_in_its_world_planner_and_dss(world: run.World) -> None:
    assert scenarios.loopable(SCN11)
    _, from_s, _, known = scenarios.loop_for(world, SCN11, "BL-1", 10 * 60.0)
    assert SPECIAL in [p.run_id for p in known["world"].extra_plans]
    assert SPECIAL in known["planner"].plans  # greedy and CP-SAT plan it
    dss = known["dss"]
    dss.advance(from_s)  # announced 30 min before its 13:00 entry, the window opens 15 min before it
    assert SPECIAL in dss.announced
    assert dss.directory.path(SPECIAL)[0] == "KTV"
    assert dss.directory.priority_class(SPECIAL) == "mail_express"
