"""Run one real day in the twin (issue #20): load the published network, plan, simulate.

``run_day`` is the entry point used by the CLI and the tests. The passenger plan is the WTT for the
date; the freight plan is a ``DayInstance`` (default: the real freight day of the same date).
Observers (issue #52) publish the ``obs.*`` feeds of the run to the same sink as the ground truth.
"""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import simpy

from raildss_common.envelope import EventEnvelope
from raildss_etl import publish
from raildss_params import Register, load
from raildss_schema.base import Stamped
from raildss_twin.clock import Clock
from raildss_twin.layout import Layout, build_layout
from raildss_twin.observe import Observer
from raildss_twin.plans import Plan, Timing, Unsupported, day_start, freight_plans, passenger_plans
from raildss_twin.sim import Directives, RunReport, Sim, Sink, TrainPosition

DAY_INSTANCE_PREFIX = "aug25-day-"


@dataclass
class World:
    """Everything loaded once: published tables, layout and running-time model."""

    tables: Mapping[str, Sequence[Stamped]]
    layout: Layout
    timing: Timing
    register: Register
    # issue #239: unplanned trains a scenario inserts (SCN-11's special train), added to their day's plans
    extra_plans: tuple[Plan, ...] = ()


def load_world(network_version: str | None = None, register: Register | None = None) -> World:
    reg = register or load()
    version = network_version or str(reg.value("network.version"))
    _, tables, _ = publish.read_export(publish.default_dir(version))
    return World(tables, build_layout(tables), Timing(tables, reg), reg)


_PLANS: dict[tuple[int, dt.date, str], tuple[World, list[Plan], list[Unsupported]]] = {}


def plans_for(
    world: World, day: dt.date, day_instance: str | None = None
) -> tuple[list[Plan], list[Unsupported], str]:
    """The day's train plans (passenger WTT and the freight day instance). Built once per world and day: a
    planning cycle asks for them many times (issue #213), and nothing changes a plan."""
    inst = day_instance or f"{DAY_INSTANCE_PREFIX}{day.day:02d}"
    key = (id(world), day, inst)
    hit = _PLANS.get(key)
    if hit is None or hit[0] is not world:
        pax, bad_pax = passenger_plans(world.tables, world.layout, world.timing, day)
        frt, bad_frt, inst_day = freight_plans(world.tables, world.layout, world.timing, inst)
        if inst_day != day:
            raise ValueError(f"day instance {inst} is for {inst_day}, not {day}")
        extra = [p for p in world.extra_plans if p.run_id.endswith(f"@{day.isoformat()}")]
        plans = sorted(pax + frt + extra, key=lambda p: (p.entry_s, p.run_id))
        hit = _PLANS[key] = (world, plans, bad_pax + bad_frt)
    return list(hit[1]), list(hit[2]), inst


def run_day(
    world: World,
    day: dt.date,
    *,
    seed: int | None = None,
    day_instance: str | None = None,
    sink: Sink | None = None,
    clock: Clock | None = None,
    until_s: float | None = None,
    keep_events: bool = False,
    plans: list[Plan] | None = None,
    scenario_id: str | None = None,
    observers: Sequence[Observer] = (),
    setup: Callable[[Sim], object] | None = None,
    directives: Directives | None = None,
    perturb: bool = False,
) -> tuple[RunReport, Sim]:
    sim, unsupported = build_sim(
        world,
        day,
        seed=seed,
        day_instance=day_instance,
        sink=sink,
        clock=clock,
        until_s=until_s,
        keep_events=keep_events,
        plans=plans,
        scenario_id=scenario_id,
        observers=observers,
        setup=setup,
        directives=directives,
        perturb=perturb,
    )
    t0 = time.perf_counter()
    report = sim.run()
    for o in observers:
        o.close()
    report.wall_s = round(time.perf_counter() - t0, 2)
    report.unsupported = [{"run_id": u.run_id, "reason": u.reason} for u in unsupported]
    return report, sim


def build_sim(
    world: World,
    day: dt.date,
    *,
    seed: int | None = None,
    day_instance: str | None = None,
    sink: Sink | None = None,
    clock: Clock | None = None,
    until_s: float | None = None,
    keep_events: bool = False,
    plans: list[Plan] | None = None,
    scenario_id: str | None = None,
    observers: Sequence[Observer] = (),
    setup: Callable[[Sim], object] | None = None,
    directives: Directives | None = None,
    perturb: bool = False,
) -> tuple[Sim, list[Unsupported]]:
    """The run of :func:`run_day`, built and not yet started (a fork template, issue #213, starts it and runs
    it part of the way)."""
    reg = world.register
    seed = int(reg.value("twin.sim")["default_seed"]) if seed is None else seed
    unsupported: list[Unsupported] = []
    inst = day_instance or f"{DAY_INSTANCE_PREFIX}{day.day:02d}"
    if plans is None:
        plans, unsupported, inst = plans_for(world, day, day_instance)
    env: simpy.Environment = clock.environment() if clock else simpy.Environment()
    gt_sink = sink
    if observers:

        def fan_out(topic: str, event: EventEnvelope) -> None:
            if sink is not None:
                sink(topic, event)
            for o in observers:
                o.on_ground_truth(topic, event)

        gt_sink = fan_out
    sim = Sim(
        world.layout,
        world.timing,
        reg,
        plans,
        day,
        origin=day_start(day),
        scenario_id=scenario_id or f"{inst}-bl0",
        seed=seed,
        sink=gt_sink,
        env=env,
        until_s=until_s,
        keep_events=keep_events,
        directives=directives,
        perturb=perturb,
    )
    for o in observers:
        o.attach(sim, sink)
    if setup is not None:  # attach injector / station-master agents (issue #53) before the run
        setup(sim)
    if directives is not None and directives.incidents:  # the incidents a plan knows of (issue #155)
        from raildss_twin.injector import Injector

        Injector(sim, directives.incidents)
    return sim, unsupported


def state_at(
    world: World, day: dt.date, start_s: float, *, seed: int | None = None, plans: list[Plan] | None = None
) -> tuple[list[TrainPosition], RunReport]:
    """Where every running train is at ``start_s`` of ``day`` (BL-0 from the start of the day).

    A window that starts mid-day begins from these positions: each train that has entered and not left is
    placed on the block, or the station, it is on.
    """
    report, sim = run_day(world, day, seed=seed, until_s=start_s, plans=plans)
    return sim.positions(), report


def summary(report: RunReport) -> dict[str, Any]:
    return report.model_dump(mode="json", exclude={"stuck", "deadlocks", "unsupported"})
