"""Sandbox replay and gate G3 (spec FR-VER-05, FR-TWIN-16, §9.3; issue #79).

``replay`` forks the twin at ``start_s`` of a day, applies a candidate plan from there, replays the
horizon deterministically (P50 durations: the twin has no perturbations here) and judges the result:

* **Fork.** The twin is re-simulated under BL-0 from the start of the day to ``start_s``, which gives
  its exact state at the fork; nothing before the fork is changed. When a DSS snapshot is given (the
  occupancy view of ``S_t``, :class:`raildss_twin.displib.Snapshot`), it is compared with that state
  and the trains that differ are reported in ``snapshot_mismatch``. Injecting an estimated state that
  diverges from the twin's own is the next step once ``S_t`` is published (#71).
* **Plan.** A :class:`SandboxPlan` holds trains at stations and chooses station lines (the twin
  applies them as :class:`~raildss_twin.sim.Directives` from the fork on) and carries the context the
  rules judge against: actions, maintenance blocks and frozen decisions.
* **Verdict.** The offline rule auditor (#78) runs over the replayed ground truth with that context.
  FAIL-level violations inside the window, planned steps the twin refused (with the rule), deadlocks
  and stuck trains fail G3; WARN-level ones give PASS_WITH_WARN.
* **KPIs.** The same window replayed without the plan (do nothing, BL-0) is the baseline; the result
  carries both and their difference.
* **Settle horizon** (issue #223). The day's A5 is not a window measure: an order's effect outlasts the
  window. With a :class:`Settle`, once the verdict is taken at the window's end, the replay (and the baseline)
  run on until the window's trains have left the section, at most ``max_s`` longer, and their A5 and freight
  detention are measured then (:func:`settle`). The verdict and the window KPIs are those at the window's end.

The same plan, day, fork time and register give a byte-identical result (``trace_hash`` included).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from raildss_common.envelope import EventType
from raildss_params import Register
from raildss_params.policy import weight_of
from raildss_twin import displib, run
from raildss_twin.plans import Plan, day_start
from raildss_twin.sim import Deadlock, Directives, RunReport, Sim, Train, token
from raildss_verifier import network
from raildss_verifier.auditor import TrainMeta, audit, plan_from_trace
from raildss_verifier.model import (
    Action,
    CandidatePlan,
    ExitClosure,
    FrozenCall,
    MaintenanceBlock,
    SingleLineWorking,
    SpeedRestriction,
    Status,
)

SECONDS_PER_MIN = 60
SECONDS_PER_HOUR = 60 * SECONDS_PER_MIN
WEIGHTED = "weighted_delay_min"  # the window KPI options are ranked by (issue #216)
A5_SETTLED = "a5_settled_min"  # the window's trains' A5 once they have left the section (issue #223)
C2_SETTLED = "c2_settled_h"  # the window's freight trains' standing time until then (C2's measure, h)
STANDING = ("waiting", "dwelling")  # as the KPI engine counts C2 (raildss_dss.kpi)


@dataclass(frozen=True)
class Settle:
    """How far past the window a G3 replay runs on (issue #223): in steps of ``step_s`` until the window's
    trains have left the section, at most ``max_s`` past the window's end."""

    step_s: float
    max_s: float


class Hold(BaseModel):
    run_id: str
    station: str
    until_s: float


class LineChoice(BaseModel):
    run_id: str
    station: str
    line_no: int


class SandboxPlan(BaseModel):
    plan_id: str
    holds: list[Hold] = Field(default_factory=list)
    lines: list[LineChoice] = Field(default_factory=list)
    actions: list[Action] = Field(default_factory=list)
    maintenance: list[MaintenanceBlock] = Field(default_factory=list)
    frozen: list[FrozenCall] = Field(default_factory=list)
    terminations: dict[str, str] = Field(default_factory=dict)  # run id -> station it ends at (#156)


class G3Violation(BaseModel):
    rule_id: str
    trains: list[str]
    time_s: float
    detail: str
    source: Literal["replay", "plan_step", "deadlock", "stuck"]


class Departure(BaseModel):
    """A departure of the replayed plan: what executing it makes happen (the exit is not one)."""

    run_id: str
    station: str
    line_no: int
    dep_s: float


class G3Result(BaseModel):
    plan_id: str
    day: dt.date
    start_s: float
    end_s: float
    status: Literal["PASS", "PASS_WITH_WARN", "FAIL"]
    violations: list[G3Violation]
    warnings: int
    kpis: dict[str, dict[str, float]]  # baseline / plan / delta
    trace_hash: str
    baseline_trace_hash: str
    snapshot_mismatch: list[str] = Field(default_factory=list)
    departures: list[Departure] = Field(default_factory=list)  # in the window, as replayed


def train_meta(sim: Sim) -> dict[str, TrainMeta]:
    """What the auditor needs about each train that the trace does not carry."""
    return {
        token(t.plan.run_id): TrainMeta(
            kind=t.plan.kind,
            length_m=t.plan.template.length_m,
            electric=t.plan.template.loco.traction == "electric",
            booked_dep={n.op: n.dep for n in t.plan.nodes if n.stop} if t.plan.timetabled else {},
        )
        for t in sim.trains
    }


def references(sim: Sim, plan: Plan) -> list[tuple[str, float]]:
    """A train's block stations with the time it is due there: the booked arrival of a timetabled train;
    a freight train's entry plus its unimpeded legs (as A5's free run, ``kpi_eval.free_run_s``)."""
    key = id(plan)
    hit = _REFS.get(key)
    if hit is not None and hit[0] is plan:
        return hit[1]
    nodes = [n for n in plan.nodes if not sim.layout.ops[n.op].is_halt]
    if plan.timetabled:
        out = [(n.op, n.arr) for n in nodes]
    else:
        t, out, last = plan.entry_s, [], len(nodes) - 2
        for k, n in enumerate(nodes):
            out.append((n.op, t))
            if k <= last:
                t += sim.timing.leg(plan, n.op, nodes[k + 1].op, k == 0, k == last)
    _REFS[key] = (plan, out)
    return out


_REFS: dict[int, tuple[Plan, list[tuple[str, float]]]] = {}


def weighted_delay_min(sim: Sim, start_s: float, end_s: float) -> float:
    """The priority-weighted lateness of the trains in the section at the end of the window (min): each
    train's class weight (``policy.weights``, as A5) times how late it is against its reference
    (:func:`references`) at the last block station it reached, or, when it is already overdue at the next
    one, how overdue. The difference between two runs of the same window is the A5 change the window makes
    so far (issue #216: the measure the loop ranks options by)."""
    total = 0.0
    for t in sim.trains:
        refs = references(sim, t.plan)
        reached = [sim.reached.get((t.plan.run_id, op)) for op, _ in refs]
        k = max((i for i, r in enumerate(reached) if r is not None and r <= end_s), default=-1)
        if k == len(refs) - 1 and (reached[k] or 0.0) < start_s:
            continue  # it left before the window: the same in every run of it
        late = (reached[k] or 0.0) - refs[k][1] if k >= 0 else 0.0
        if k + 1 < len(refs) and refs[k + 1][1] < end_s:
            late = max(late, end_s - refs[k + 1][1])  # not there yet, and due already
        elif k < 0:
            continue  # not due in the section yet
        total += weight_of(t.plan.category, sim.register) * max(0.0, late)
    return round(total / SECONDS_PER_MIN, 1)


def window_trains(sim: Sim, end_s: float) -> list[Train]:
    """The trains a window judges: those due in the section by its end (the CP-SAT warm start's, #213)."""
    return [t for t in sim.trains if t.plan.entry_s <= end_s]


def settled_delay_min(sim: Sim, trains: Sequence[Train], start_s: float, at_s: float) -> float:
    """The A5 of ``trains`` at ``at_s`` (min): each train's class weight times the delay it gained in the
    section, its lateness at the last block station it reached (or how overdue it is at the next) less its
    lateness at entry, as A5 charges it (``exit delay - entry delay``, :mod:`raildss_dss.kpi`). A train not
    in the section yet counts nothing (A5 does not charge a late entry); one that left before ``start_s`` is
    left out (the same in every run)."""
    total = 0.0
    for t in trains:
        refs = references(sim, t.plan)
        reached = [sim.reached.get((t.plan.run_id, op)) for op, _ in refs]
        k = max((i for i, r in enumerate(reached) if r is not None and r <= at_s), default=-1)
        if k < 0 or (k == len(refs) - 1 and (reached[k] or 0.0) < start_s):
            continue
        late = (reached[k] or 0.0) - refs[k][1]
        if not _left_by(sim, t, at_s) and k + 1 < len(refs) and refs[k + 1][1] < at_s:
            late = max(late, at_s - refs[k + 1][1])  # not there yet, and due already
        entry = (reached[0] or 0.0) - refs[0][1]
        total += weight_of(t.plan.category, sim.register) * max(0.0, late - entry)
    return round(total / SECONDS_PER_MIN, 1)


def standing_h(sim: Sim, trains: Sequence[Train], start_s: float, at_s: float, day: dt.date) -> float:
    """How long the freight trains of ``trains`` stood (waiting or dwelling) from ``start_s`` to ``at_s``
    (h), from the twin's state events as the KPI engine counts C2."""
    ids = {token(t.plan.run_id) for t in trains if t.plan.kind == "freight"}
    origin = day_start(day)
    last: dict[str, tuple[float, str]] = {}
    total = 0.0
    for ev in sim.events:
        if ev.event_type is not EventType.TRAIN_STATE or ev.train_run_id not in ids:
            continue
        t = (ev.event_time - origin).total_seconds()
        if t >= at_s:  # as a run advanced to at_s has it: the events at at_s come later
            continue
        prev = last.get(ev.train_run_id)
        if prev is not None and prev[1] in STANDING and t > start_s:
            total += t - max(prev[0], start_s)
        last[ev.train_run_id] = (t, str(ev.payload.get("status", "")))
    return round(total / SECONDS_PER_HOUR, 2)


def _left_by(sim: Sim, t: Train, at_s: float) -> bool:
    """The train had left the section (or ended its run) by ``at_s``: read from when it did, so a run that has
    gone on past ``at_s`` gives the same answer."""
    if t.status != "done":
        return False
    if t.exit_s is not None:
        return t.exit_s <= at_s
    ended = [r for (rid, _), r in sim.reached.items() if rid == t.plan.run_id]
    return bool(ended) and max(ended) <= at_s


def settle(sim: Sim, day: dt.date, start_s: float, end_s: float, how: Settle) -> dict[str, float]:
    """Run ``sim`` on from the window's end (``end_s``) until its trains have left the section, in steps of
    ``how.step_s``, at most ``how.max_s`` longer, and measure their A5 and freight standing then (issue
    #223). A stuck or deadlocked train has not left: it is charged as overdue until the limit."""
    trains = window_trains(sim, end_s)
    at, limit = end_s, end_s + how.max_s
    while at < limit and not all(_left_by(sim, t, at) for t in trains):
        at = min(at + how.step_s, limit)
        sim.advance(at)  # nothing to do when the run is past it already (a baseline judged twice)
    return {
        A5_SETTLED: settled_delay_min(sim, trains, start_s, at),
        C2_SETTLED: standing_h(sim, trains, start_s, at, day),
    }


def kpis(sim: Sim, day: dt.date, start_s: float, end_s: float) -> dict[str, float]:
    """Window KPIs: passenger arrival delay (total and worst, min), trains that left the section, and the
    priority-weighted delay (:func:`weighted_delay_min`) the loop ranks options by."""
    origin = day_start(day)
    delays = [
        max(0.0, float(ev.payload["delay_s"]))
        for ev in sim.events
        if ev.event_type is EventType.DELAY_RECORD
        and ev.payload.get("kind") == "arrival"
        and start_s <= (ev.event_time - origin).total_seconds() <= end_s
    ]
    exited = sum(1 for t in sim.trains if t.exit_s is not None and start_s <= t.exit_s <= end_s)
    return {
        "passenger_arrival_delay_min": round(sum(delays) / SECONDS_PER_MIN, 1),
        "max_arrival_delay_min": round(max(delays, default=0.0) / SECONDS_PER_MIN, 1),
        "trains_exited": float(exited),
        WEIGHTED: weighted_delay_min(sim, start_s, end_s),
    }


def incident_context(sim: Sim, net: network.Network) -> dict[str, Any]:
    """The incidents a run worked under, as verifier plan context (issue #151): its speed restrictions,
    single-line working windows and closed exits."""
    by_segment: dict[str, str] = {}
    for bid, b in net.blocks.items():
        by_segment.setdefault("~".join(sorted((b.from_op, b.to_op))), bid)
    end = sim.env.now
    restrictions = [
        SpeedRestriction(
            block_id=by_segment[r.segment],
            line_id=r.line_id,
            start_s=r.start_s,
            end_s=r.end_s,
            speed_kmh=r.kmh,
            extra_s=r.extra_s,
        )
        for r in sim.restrictions
        if r.segment in by_segment and r.kmh > 0
    ]
    single_line = [
        SingleLineWorking(block_id=bid, blocked_line_id=lid, start_s=a, end_s=min(z, end))
        for bid, lid, a, z in sim.slw_windows
        if bid in net.blocks
    ]
    exits = [
        ExitClosure(op=op, start_s=a, end_s=z)
        for op, windows in sim.directives.exit_windows.items()
        for a, z in windows
    ]
    return {"restrictions": restrictions, "single_line": single_line, "closed_exits": exits}


def executed_safety(
    sim: Sim, day: dt.date, from_s: float, *, register: Register, net: network.Network
) -> dict[str, int]:
    """Executed safety of a run from ``from_s`` (issue #153): head-on movements on a single line
    (VER-BLK-04, audited against the network as worked) and deadlocked or stuck trains."""
    worked = network.as_worked(net, sim.slw_log)
    context = CandidatePlan(
        plan_id="ground-truth", network_version=net.version, trains=[], **incident_context(sim, net)
    )
    report = audit(
        sim.events, train_meta(sim), worked, day_start(day), register=register, context=context
    ).report
    head_on = sum(
        1 for r in report.results if r.rule_id == "VER-BLK-04" for v in r.violations if v.time_s >= from_s
    )
    deadlocks = sum(1 for d in sim.deadlocks if isinstance(d, Deadlock) and d.time_s >= from_s)
    closed_exit = sum(  # a train that reached a closed exit (VER-EXT-01, issue #157)
        1 for r in report.results if r.rule_id == "VER-EXT-01" for v in r.violations if v.time_s >= from_s
    )
    return {
        "closed_exit": closed_exit,
        "head_on": head_on,
        "deadlocks": deadlocks,
        "stuck": sum(1 for t in sim.trains if t.status == "stuck"),
    }


def _mismatch(snapshot: displib.Snapshot, sim: Sim) -> list[str]:
    forked = displib.snapshot_from_occupancy(sim.occupancy_log, snapshot.time_s, snapshot.network_version)
    mine = {t.run_id: [o.resource for o in t.occupations] for t in forked.trains}
    theirs = {t.run_id: [o.resource for o in t.occupations] for t in snapshot.trains}
    return sorted(rid for rid in mine.keys() | theirs.keys() if mine.get(rid) != theirs.get(rid))


def _deadlock_violations(report: RunReport, start_s: float) -> list[G3Violation]:
    out = []
    for d in report.deadlocks:
        if isinstance(d, Deadlock) and d.time_s >= start_s:
            out.append(
                G3Violation(
                    rule_id="VER-DLK-01",
                    trains=sorted(t.run_id for t in d.trains),
                    time_s=d.time_s,
                    detail="deadlock: " + "; ".join(f"{t.run_id} at {t.location}" for t in d.trains),
                    source="deadlock",
                )
            )
    return out


@dataclass
class BaselineDigest:
    """What a G3 judgement needs of the baseline run (issue #213): a forked baseline comes back as this, not
    as its whole simulation. ``kpis`` are the window KPIs (:func:`kpis`) over ``start_s``-``end_s``."""

    report: RunReport
    start_s: float
    end_s: float
    kpis: dict[str, float]


def digest(
    report: RunReport, sim: Sim, day: dt.date, start_s: float, end_s: float, how: Settle | None = None
) -> BaselineDigest:
    """The baseline's digest; with ``how``, ``sim`` runs on to measure the settle horizon (issue #223)."""
    k = kpis(sim, day, start_s, end_s)
    if how is not None:
        k |= settle(sim, day, start_s, end_s, how)
    return BaselineDigest(report, start_s, end_s, k)


def replay_directives(
    plans: list[Plan], start_s: float, plan: SandboxPlan, standing: Directives | None
) -> Directives:
    """The directives a plan is replayed under: what already holds in the world (``standing``) and the
    plan's holds, lines and short-terminations."""
    # plans name trains as the trace does (no spaces); the twin keys them by run id
    rid = {token(p.run_id): p.run_id for p in plans} | {p.run_id: p.run_id for p in plans}
    held = standing or Directives()
    return Directives(
        holds=held.holds | {(rid.get(h.run_id, h.run_id), h.station): h.until_s for h in plan.holds},
        lines=held.lines | {(rid.get(c.run_id, c.run_id), c.station): c.line_no for c in plan.lines},
        from_s=min(start_s, held.from_s) if standing else start_s,
        priority=held.priority,
        closures=list(held.closures),
        exit_windows=dict(held.exit_windows),
        # the incidents and late entries the world knows of apply under the plan as in the baseline (#155)
        entry_delays=dict(held.entry_delays),
        incidents=list(held.incidents),
        terminations=held.terminations
        | {rid.get(r, r): s for r, s in plan.terminations.items()},  # issue #156
    )


def replay(
    world: run.World,
    day: dt.date,
    start_s: float,
    plan: SandboxPlan,
    *,
    horizon_s: float | None = None,
    snapshot: displib.Snapshot | None = None,
    net: network.Network | None = None,
    register: Register | None = None,
    standing: Directives | None = None,
    baseline: tuple[RunReport, Sim] | BaselineDigest | None = None,
    settle_how: Settle | None = None,
) -> G3Result:
    """Fork at ``start_s``, replay ``plan`` over the horizon, and judge it (G3, deterministic).

    ``standing`` is what already holds in the world (closures, closed exits, accepted holds and lines,
    issue #84): it applies to the baseline and under the plan. ``baseline`` is that baseline run, so a
    cycle that judges several options runs it once. ``settle_how``: measure the settle horizon too (#223)."""
    reg = register or world.register
    horizon = horizon_s if horizon_s is not None else float(reg.value("cd.horizon_min")) * SECONDS_PER_MIN
    end_s = start_s + horizon
    net = net or network.load(world.layout.network_version)
    plans, _, inst = run.plans_for(world, day)
    if baseline is None:
        baseline = run.run_day(
            world,
            day,
            plans=plans,
            until_s=end_s,
            keep_events=True,
            directives=standing,
            scenario_id=f"{inst}-g3-baseline",
        )
    directives = replay_directives(plans, start_s, plan, standing)
    report, sim = run.run_day(
        world,
        day,
        plans=plans,
        until_s=end_s,
        keep_events=True,
        directives=directives,
        scenario_id=f"{inst}-g3-{plan.plan_id}",
    )
    return judge(
        day,
        start_s,
        end_s,
        plan,
        report,
        sim,
        baseline,
        snapshot=snapshot,
        net=net,
        register=reg,
        settle_how=settle_how,
    )


def judge(
    day: dt.date,
    start_s: float,
    end_s: float,
    plan: SandboxPlan,
    report: RunReport,
    sim: Sim,
    baseline: tuple[RunReport, Sim] | BaselineDigest | None,
    *,
    snapshot: displib.Snapshot | None,
    net: network.Network,
    register: Register,
    settle_how: Settle | None = None,
    g4: bool = True,
) -> G3Result:
    """G3 of a plan replayed in ``sim`` (``report``) against the baseline: the rule catalogue on the
    executed trace in the window, the deadlocks and stuck trains, the window KPIs and the departures. With
    ``settle_how``, ``sim`` then runs on to measure the settle horizon (:func:`settle`, issue #223); a
    baseline given as a run is measured the same way."""
    reg = register
    base: Sim | None
    if baseline is None:  # judged against the baseline later (:func:`with_baseline`, issue #213)
        base_report, base, base_k = None, None, None
    elif isinstance(baseline, BaselineDigest):
        base_report, base, base_k = baseline.report, None, baseline.kpis
        if (baseline.start_s, baseline.end_s) != (start_s, end_s):
            raise ValueError("the baseline digest is for another window")
    else:
        base_report, base = baseline
        base_k = kpis(base, day, start_s, end_s)
    context = CandidatePlan(
        plan_id=plan.plan_id,
        network_version=net.version,
        trains=[],
        actions=plan.actions,
        maintenance=plan.maintenance,
        frozen=plan.frozen,
        **incident_context(sim, net),  # issue #151: TSR, single-line working, closed exits in force
    )
    worked = network.as_worked(net, sim.slw_log)  # single-line working under an incident (issue #156)
    result = audit(
        sim.events,
        train_meta(sim),
        worked,
        day_start(day),
        register=reg,
        plan_id=plan.plan_id,
        context=context,
        g4=g4,  # G4 after G2 on the candidate's replay (issue #235; ver.g4.enabled); off for Monte Carlo
    )
    violations: list[G3Violation] = []
    warnings = 0
    for r in result.report.results:
        inside = [v for v in r.violations if start_s <= v.time_s <= end_s]
        if r.status in (Status.FAIL, Status.ERROR):
            if r.status is Status.ERROR:
                violations.append(
                    G3Violation(
                        rule_id=r.rule_id,
                        trains=[],
                        time_s=start_s,
                        detail=f"rule error: {r.error}",
                        source="replay",
                    )
                )
            violations += [
                G3Violation(
                    rule_id=r.rule_id, trains=v.trains, time_s=v.time_s, detail=v.detail, source="replay"
                )
                for v in inside
            ]
        elif r.status is Status.WARN:
            warnings += len(inside)
    violations += [
        G3Violation(
            rule_id=x.rule, trains=[token(x.run_id)], time_s=x.time_s, detail=x.reason, source="plan_step"
        )
        for x in sim.directive_refusals
    ]
    violations += _deadlock_violations(report, start_s)
    violations += [
        G3Violation(
            rule_id="VER-DLK-01", trains=[s.run_id], time_s=end_s, detail=f"stuck: {s.reason}", source="stuck"
        )
        for s in report.stuck
    ]
    violations.sort(key=lambda v: (v.time_s, v.rule_id, v.trains))
    plan_k = kpis(sim, day, start_s, end_s)
    status: Literal["PASS", "PASS_WITH_WARN", "FAIL"] = (
        "FAIL" if violations else "PASS_WITH_WARN" if warnings else "PASS"
    )
    realised = plan_from_trace(
        sim.events,
        train_meta(sim),
        worked,
        day_start(day),
        register=reg,
        plan_id=plan.plan_id,
        context=context,
    )
    snapshot_mismatch = _mismatch(snapshot, base) if snapshot is not None and base is not None else []
    if settle_how is not None:  # after the verdict, the departures and the snapshot check (the window's)
        plan_k |= settle(sim, day, start_s, end_s, settle_how)
        if base is not None and base_k is not None:
            base_k = base_k | settle(base, day, start_s, end_s, settle_how)
    return G3Result(
        plan_id=plan.plan_id,
        day=day,
        start_s=start_s,
        end_s=end_s,
        status=status,
        violations=violations,
        warnings=warnings,
        kpis={"baseline": base_k or {}, "plan": plan_k, "delta": _delta(plan_k, base_k) if base_k else {}},
        trace_hash=report.trace_hash,
        baseline_trace_hash=base_report.trace_hash if base_report is not None else "",
        snapshot_mismatch=snapshot_mismatch,
        departures=[
            Departure(run_id=t.run_id, station=c.op, line_no=c.line_no, dep_s=c.dep_s)
            for t in realised.trains
            for c in t.calls[:-1]
            if start_s <= c.dep_s < end_s
        ],
    )


def departures(
    sim: Sim, day: dt.date, net: network.Network, register: Register
) -> dict[tuple[str, str], float]:
    """(train, station) -> the time it left the station in a run, read from the trace as G3 reads a replayed
    plan's departures (issue #161: the BL-0 reference of the per-train bound)."""
    realised = plan_from_trace(
        sim.events, train_meta(sim), network.as_worked(net, sim.slw_log), day_start(day), register=register
    )
    return {(token(t.run_id), c.op): c.dep_s for t in realised.trains for c in t.calls[:-1]}


def with_baseline(g3: G3Result, baseline: BaselineDigest) -> G3Result:
    """A G3 judged without its baseline (:func:`judge`), with the baseline's KPIs and hash: the same result as
    judged with it."""
    plan_k = g3.kpis["plan"]
    return g3.model_copy(
        update={
            "kpis": {"baseline": baseline.kpis, "plan": plan_k, "delta": _delta(plan_k, baseline.kpis)},
            "baseline_trace_hash": baseline.report.trace_hash,
        }
    )


def with_settled(g3: G3Result, settled: Mapping[str, float]) -> G3Result:
    """A G3 with the settle horizon's KPIs measured on another run (issue #223: what the loop issues of the
    plan, not the whole plan), its deltas against the baseline's again."""
    plan_k = g3.kpis["plan"] | dict(settled)
    base_k = g3.kpis["baseline"]
    delta = _delta(plan_k, base_k) if base_k else {}
    return g3.model_copy(update={"kpis": {"baseline": base_k, "plan": plan_k, "delta": delta}})


def _delta(a: Mapping[str, float], b: Mapping[str, float]) -> dict[str, Any]:
    return {k: round(a[k] - b[k], 1) for k in sorted(a) if k in b}
