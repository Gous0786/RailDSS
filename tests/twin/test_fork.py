"""The twin forked at the cycle's state (issue #213; DSC-06).

A forked run must be the run from midnight under its directives, event for event: the exactness guard
refuses a fork that would differ, a forked run is checked against the run from midnight, the world feed
that runs on as the clock goes delivers what a feed simulated again would, and a loop that forks every run
it can gives cycles each of whose forked runs equals its run from midnight.
"""

from __future__ import annotations

import datetime as dt
import os
from typing import Any

import pytest

from raildss_dss.ingest import Ingestor
from raildss_orchestrator.twin import TwinFeed, standing_directives
from raildss_twin import fork, run
from raildss_twin.observe import Observer
from raildss_twin.plans import day_start
from raildss_twin.sim import Directives

DAY = dt.date(2025, 8, 20)
T = 9 * 3600.0
HOUR = 3600.0
FORKS = pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is POSIX only (CI runs it)")


@pytest.fixture(scope="module")
def world() -> run.World:
    return run.load_world()


@pytest.fixture(scope="module")
def template(world: run.World) -> fork.Template:
    plans, _, _ = run.plans_for(world, DAY)
    tmpl = fork.Template(world, DAY, plans, Directives(), "tmpl", fork.stop_grid())
    tmpl.sim.advance(T)
    return tmpl


def test_a_hold_or_line_the_template_decided_already_is_refused_one_not_yet_decided_is_taken(
    template: fork.Template,
) -> None:
    sim = template.sim
    (run_id, op), at = next(iter(sim.hold_at.items()))  # a departure decided before the fork
    held = Directives()
    assert fork.divergence(sim, held, Directives(holds={(run_id, op): at + 600})) is not None
    assert fork.divergence(sim, held, Directives(holds={(run_id, op): at - 600})) is None  # no effect
    (lrun, lop), _ = next(iter(sim.line_at.items()))
    assert fork.divergence(sim, held, Directives(lines={(lrun, lop): 9})) is not None
    assert fork.divergence(sim, held, Directives(priority={run_id: -1})) == "priority differ"


def test_a_hold_on_a_departure_after_the_fork_is_taken(world: run.World, template: fork.Template) -> None:
    sim = template.sim
    plans, _, _ = run.plans_for(world, DAY)
    later = next(
        (p.run_id, n.op)
        for p in plans
        for n in p.nodes[1:-1]
        if (p.run_id, n.op) not in sim.hold_at and n.dep > T + HOUR
    )
    assert fork.divergence(sim, Directives(), Directives(holds={later: T + 2 * HOUR})) is None


@FORKS
def test_forked_runs_equal_their_runs_from_midnight(world: run.World) -> None:
    runs = fork.Runs(world, DAY, workers=2, check=True)  # every forked run is checked from midnight
    plans = runs.plans
    standing = Directives()
    runs.prepare("world", standing, T)
    later = [
        (p.run_id, n.op, n.dep)
        for p in plans
        for n in p.nodes[1:-1]
        if (p.run_id, n.op) not in runs.templates["world"].sim.hold_at and n.dep > T + HOUR
    ][:4]
    variants = [standing, Directives(holds={(r, s): d + 900 for r, s, d in later})]
    futures = [
        runs.submit("world", v, T + 2 * HOUR, f"check-{k}", lambda rep, sim: rep.trace_hash)
        for k, v in enumerate(variants)
    ]
    hashes = [f.result() for f in futures]
    assert runs.stats["forked"] == 2 and len(set(hashes)) == 2
    # the same hashes from midnight, in process
    for k, v in enumerate(variants):
        report, _ = run.run_day(
            world,
            DAY,
            plans=plans,
            until_s=T + 2 * HOUR,
            keep_events=True,
            directives=v,
            scenario_id=f"check-{k}",
        )
        assert report.trace_hash == hashes[k]


def _resimulated(world: run.World, directives: Directives, until_s: float) -> list[tuple[Any, str, bytes]]:
    obs = Observer(world.register, "D0", keep=True)
    run.run_day(world, DAY, until_s=until_s, observers=[obs], directives=directives)
    return sorted(
        ((e.ingest_time or e.event_time, t, e.to_json()) for t, e in obs.events), key=lambda r: r[0]
    )


def test_the_feed_that_runs_on_delivers_what_a_feed_simulated_again_delivers(world: run.World) -> None:
    until_s = T + HOUR / 2
    origin = day_start(DAY)
    before = standing_directives(world, DAY, closures=[], exit_windows={}, holds={}, lines={})
    feed = TwinFeed(world, DAY, "D0", until_s)
    feed.load(before)
    got: list[tuple[str, bytes]] = []

    class Sink(Ingestor):
        def ingest(self, topic: str, raw: Any) -> Any:  # type: ignore[override]
            got.append((topic, raw))
            return None

    sink = Sink(world.register)
    plans, _, _ = run.plans_for(world, DAY)
    order_at = T + 10 * 60
    for k in range(0, 31, 2):
        now = T + k * 60
        if now == order_at:  # an order on a train due later: the world takes it in place
            later = next(
                (p.run_id, n.op, n.dep) for p in plans for n in p.nodes[1:-1] if n.dep > now + HOUR / 4
            )
            after = standing_directives(
                world,
                DAY,
                closures=[],
                exit_windows={},
                holds={(later[0], later[1]): later[2] + 600},
                lines={},
            )
            feed.load(after)
        feed.pump(sink, origin + dt.timedelta(seconds=now))
    assert feed.simulations == 1  # the order did not make the world run again from midnight
    # what a feed simulated again from midnight under the orders delivers, in the same order: the order came
    # after the delivery two minutes before it, so the day under it delivers what is due after that
    cut = origin + dt.timedelta(seconds=order_at - 2 * 60)
    first = [r for r in _resimulated(world, before, until_s) if r[0] <= cut]
    rest = [r for r in _resimulated(world, after, until_s) if r[0] > cut]
    expected = [(t, raw) for when, t, raw in first + rest if when <= origin + dt.timedelta(seconds=until_s)]
    assert got == expected


def test_every_hour_the_greedy_hint_run_may_stop_on_is_a_stop_time() -> None:
    """The hint run goes to HINT_END_S and ends on the first hour its window's trains have gone; that hour
    must be on the template grid, on every platform (issue #170: SCN-09's OHE trip ended one at 34 h)."""
    from raildss_orchestrator.twin import HINT_END_S
    from raildss_twin.fork import stop_grid

    grid = set(stop_grid())
    assert all(float(h * 3600) in grid for h in range(int(HINT_END_S // 3600) + 1))
