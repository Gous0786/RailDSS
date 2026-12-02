"""The decision loop with the twin forked (issue #213): on a sample of cycles, every forked run of the
planner (greedy plans, baseline, G3 replays, the warm start) is checked against its run from midnight.
POSIX only (os.fork); CI runs it."""

from __future__ import annotations

import os

import pytest

from raildss_orchestrator.scenarios import TICK_S, loop_for
from raildss_twin import run, scenario

pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is POSIX only (CI runs it)")
SPAN_S = 4 * 60.0  # three cycles


def test_every_forked_run_of_a_loop_equals_its_run_from_midnight() -> None:
    world = run.load_world()
    sc = next(s for s in scenario.load_library_v1() if s.id == "SCN-02")
    loop, from_s, _, known = loop_for(world, sc, "DSS", SPAN_S)
    runs = known["planner"].runs
    runs.check = True  # a forked run that differs from its run from midnight raises
    summary = loop.run(from_s, from_s + SPAN_S, TICK_S)
    assert summary.cycles and all(c.candidates for c in summary.cycles)
    # the greedy plan, the baseline and its G3 are forked in the planner each cycle (CP-SAT, with its own warm
    # start, baseline and G3, forks in a process of its own, checked there too)
    assert runs.stats["forked"] >= 3 * len(summary.cycles)
    assert all(c.first_plan_s is not None for c in summary.cycles)
