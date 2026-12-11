"""Monte Carlo G3 (issue #233, FR-VER-05, DSC-19): the options about to be released are replayed N times with
the twin's noise from the fork on; an option with a hard violation in any replay, or too many deadlocks, is
not released."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from raildss_orchestrator.model import MC_DEADLOCK, MC_HARD, Candidate, PlanContext
from raildss_orchestrator.twin import mc_summary
from raildss_twin import run
from raildss_twin.perturb import Perturbations

from .test_loop import NOW0, FakeConflict, candidate, make


def test_the_summary_is_the_share_of_replays_and_the_delays_spread() -> None:
    outcomes = [(False, False, True, False, float(d), ()) for d in range(10, 20)]
    outcomes[3] = (True, False, False, False, 15.0, ("VER-X",))
    outcomes[7] = (False, True, False, True, 30.0, ())
    s = mc_summary(outcomes)
    assert s["n"] == 10 and s["p_hard"] == 0.1 and s["p_deadlock"] == 0.1
    assert s["p_refused"] == 0.8 and s["p_noise"] == 0.1
    assert s["weighted_p10"] <= s["weighted_mean"] <= s["weighted_p90"]
    assert s["rule:VER-X"] == 0.1 and mc_summary([])["p_hard"] == 0.0


def test_an_option_with_a_hard_violation_in_a_replay_or_too_many_deadlocks_is_not_verified() -> None:
    cand = candidate("greedy", -5.0, hold_until=NOW0 + 600)
    assert cand.verified
    cand.mc_limits = (0.0, 0.01)
    cand.mc = mc_summary([(False, False, False, False, 1.0, ())] * 50)
    assert cand.verified
    cand.mc = mc_summary(
        [(False, False, False, False, 1.0, ())] * 49 + [(True, False, False, False, 1.0, ("VER-X",))]
    )
    assert MC_HARD in cand.fail_rules and not cand.verified
    cand.mc = mc_summary(
        [(False, False, False, False, 1.0, ())] * 99 + [(False, True, False, False, 1.0, ())]
    )
    assert MC_DEADLOCK in cand.fail_rules  # 0.01 is not under 0.01


class McPlanner:
    """Marks every candidate it replays with the given outcome."""

    def __init__(self, hard: bool) -> None:
        self.hard, self.calls = hard, 0

    def monte_carlo(self, ctx: PlanContext, candidates: list[Candidate]) -> None:
        self.calls += 1
        for c in candidates:
            c.mc = mc_summary([(self.hard, False, False, False, 1.0, ("VER-X",) if self.hard else ())] * 4)


@pytest.mark.parametrize(("hard", "released"), [(False, True), (True, False)])
def test_the_loop_replays_in_a_disruption_cycle_and_releases_only_what_passes(
    hard: bool, released: bool
) -> None:
    orch, dss, planner = make([candidate("greedy", -5.0, hold_until=NOW0 + 600)])
    mc = McPlanner(hard)
    planner.monte_carlo = mc.monte_carlo  # type: ignore[attr-defined]
    dss.script = {NOW0: [FakeConflict(2, ("A", "B"), "S1~S2")]}
    assert orch.mc_tier == "disruption"
    cycle = orch.tick(NOW0)  # a new conflict, no disruption: not replayed
    assert cycle is not None and mc.calls == 0 and cycle.released and cycle.mc_s is None
    orch2, dss2, planner2 = make([candidate("greedy", -5.0, hold_until=NOW0 + 600)])
    planner2.monte_carlo = mc.monte_carlo  # type: ignore[attr-defined]
    orch2.mc_tier = "all"
    dss2.script = {NOW0: [FakeConflict(2, ("A", "B"), "S1~S2")]}
    cycle2 = orch2.tick(NOW0)
    assert cycle2 is not None and mc.calls == 1
    assert bool(cycle2.released) is released
    assert cycle2.candidates[0].mc is not None and cycle2.mc_s is not None
    # the first option released waits for its replays (DSC-19)
    if cycle2.first_plan_s is not None:
        assert cycle2.first_released_s == round(cycle2.first_plan_s + cycle2.mc_s, 2)


@pytest.fixture(scope="module")
def world() -> run.World:
    return run.load_world()


def test_the_twins_noise_starts_at_the_fork_time_and_leaves_the_past_as_it_was(world: run.World) -> None:
    """A run perturbed from ``pert_from_s`` is the unperturbed run up to it (issue #233)."""
    day, fork_s, end_s = dt.date(2025, 8, 20), 9 * 3600.0, 10 * 3600.0

    def perturbed(sim: Any) -> None:
        sim.pert = Perturbations(world.register, 3)
        sim.pert_from_s = fork_s

    _, plain = run.run_day(world, day, until_s=end_s)
    _, noisy = run.run_day(world, day, until_s=end_s, setup=perturbed)
    before = {k: v for k, v in plain.reached.items() if v < fork_s}
    assert before and all(noisy.reached.get(k) == v for k, v in before.items())
    after = [k for k, v in plain.reached.items() if v >= fork_s + 600 and k in noisy.reached]
    assert any(noisy.reached[k] != plain.reached[k] for k in after)  # the noise acts after the fork
