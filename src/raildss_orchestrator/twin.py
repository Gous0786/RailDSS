"""The loop on a twin day: observation feed, DSS chain and planner (issue #84).

* :class:`TwinFeed` plays the ``obs.*`` records of a twin day by delivery time, as a live feed would. When
  an accepted order changes the world, the day is re-simulated under the new directives and the records
  not yet delivered are replaced (what was delivered is unchanged: the twin is deterministic).
* :class:`TwinDss` is the DSS chain of #70-#73 run incrementally: ingestion, state, ETAs, conflicts.
* :class:`TwinPlanner` builds the options on the twin's fork at ``t``: the greedy dispatcher (#75), the
  CP-SAT model (#76) warm-started with it, G1 on the solver's answer (#77), G2 (#78) and the G3 sandbox
  replay (#79), which also gives each option's KPI delta against the baseline BL-0 (#81).

Planning forks the twin (the greedy dispatcher's own state): on a day nobody has acted on it equals the
DSS estimate ``S_t``; injecting a diverging estimate is future work, as for G3 (#79). The CP-SAT instance
models closures and line blocks as unavailable resources, single-line working as the other line worked both
ways, and the direction of traffic on reversible lines (issue #153).

Disruption options (issue #156, FR-OPT-11): while an incident or closure is in force in the horizon, the
planner adds a **re-order / re-cross** option (the train the plan holds longest is served first, so the
crossing or overtaking happens at another station) and, policy-gated, a **short-termination or cancellation**
of the passenger train held longest (ranked with a penalty). When an incident is announced with an uncertain
restoration time (ETR), it builds **contingent plans** for ETR + each ``contingent_etr_min`` (the cycle's
plan is the one for the ETR), each verified in its own scenario, the switch rule naming the decision time.
"""

from __future__ import annotations

import datetime as dt
import heapq
import itertools
import logging
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from raildss_common.envelope import EventEnvelope, EventType
from raildss_dss.conflicts import Detector, occupations, p_conflict
from raildss_dss.ingest import Ingestor
from raildss_dss.predict import P10, P90, DegradedPredictor, Predictor, ProcessTimes, Spread
from raildss_dss.state import PlanDirectory, StateEstimator
from raildss_optimiser import cpsat
from raildss_optimiser.greedy import Decision, GreedyDispatcher, GreedyPlan, Hold
from raildss_params import Register
from raildss_params.policy import weight_of
from raildss_twin import displib, run, sandbox
from raildss_twin.displib_check import schedule_from_trace
from raildss_twin.fork import Future, Runs, divergence, stop_grid
from raildss_twin.kpi_eval import run_arm
from raildss_twin.observe import Observer
from raildss_twin.perturb import Perturbations
from raildss_twin.plans import day_start
from raildss_twin.sim import Closure, Directives, RunReport, Sim, token
from raildss_verifier import gates
from raildss_verifier.model import FrozenCall, MaintenanceBlock

from .model import (
    Candidate,
    Contingent,
    Contrast,
    DssView,
    Observed,
    PlanContext,
    PlanSet,
    PlanWindow,
    actions_for,
    judge_horizon,
    order_of,
    plan_window_actions,
    rank_delta,
)

SECONDS_PER_MIN = 60
SECONDS_PER_HOUR = 60 * SECONDS_PER_MIN
GONE = ("done", "stuck")  # a train that has left the section, or never will
LOG = logging.getLogger(__name__)
HINT_END_S = 36 * 3600  # the hint run goes to the end of the day: DISPLIB paths run to the exit
MIN_HOLD_S = 1.0  # a CP-SAT departure later than booked by more than this is a hold


McOutcome = tuple[bool, bool, bool, bool, float, tuple[str, ...]]


def mc_summary(outcomes: Sequence[McOutcome]) -> dict[str, float]:
    """Monte Carlo G3's figures (issue #233): the share of replays with a hard violation, with a deadlock or
    stuck train and with a planned step the twin refused, and the weighted delay's mean, P10 and P90
    (robustness: how often the plan cannot be followed as it is, and how wide the outcome spreads). Each
    rule broken in a replay's executed trace has its share too (``rule:<id>``, the noise rules' included):
    what the replays fail on."""
    n = len(outcomes)
    delays = sorted(d for _, _, _, _, d, _ in outcomes)
    rules = sorted({r for *_, broken in outcomes for r in broken})

    def share(flags: Iterable[bool]) -> float:
        return sum(flags) / n if n else 0.0

    def q(p: float) -> float:
        return float(delays[min(n - 1, int(p * n))]) if n else 0.0

    return {
        "n": float(n),
        "p_hard": share(hard for hard, *_ in outcomes),
        "p_deadlock": share(dead for _, dead, *_ in outcomes),
        "p_refused": share(refused for _, _, refused, *_ in outcomes),
        "p_noise": share(noisy for _, _, _, noisy, *_ in outcomes),  # a noise-only rule broken (not gated)
        "weighted_mean": round(sum(delays) / n, 1) if n else 0.0,
        "weighted_p10": round(q(P10), 1),
        "weighted_p90": round(q(P90), 1),
    } | {f"rule:{r}": share(r in broken for *_, broken in outcomes) for r in rules}


class _Settled(Future[sandbox.G3Result]):
    """A G3 whose settle horizon's KPIs come from the run of what the loop issues of its plan (issue #223)."""

    def __init__(self, g3: Future[sandbox.G3Result], settled: Future[dict[str, float]]) -> None:
        super().__init__()
        self._g3, self._settled = g3, settled

    @property
    def pending(self) -> bool:
        return self._g3.pending or self._settled.pending

    def result(self) -> sandbox.G3Result:
        return sandbox.with_settled(self._g3.result(), self._settled.result())


# --------------------------------------------------------------------------- the world
def standing_directives(
    world: run.World,
    day: dt.date,
    *,
    closures: Sequence[Closure],
    exit_windows: Mapping[str, list[tuple[float, float]]],
    holds: Mapping[tuple[str, str], float],
    lines: Mapping[tuple[str, str], int],
    incidents: Sequence[Any] = (),
    entry_delays: Mapping[str, float] | None = None,
    terminations: Mapping[str, str] | None = None,
) -> Directives:
    """What holds in the world: closures, closed exits, incidents, late entries and the accepted orders,
    short-terminations and cancellations included (BL-0 does the rest)."""
    plans, _, _ = run.plans_for(world, day)
    rid = {token(p.run_id): p.run_id for p in plans}
    return Directives(
        holds={(rid.get(r, r), s): t for (r, s), t in holds.items()},
        lines={(rid.get(r, r), s): n for (r, s), n in lines.items()},
        from_s=0.0,
        closures=list(closures),
        exit_windows=dict(exit_windows),
        entry_delays=dict(entry_delays or {}),
        incidents=list(incidents),
        terminations={rid.get(r, r): s for r, s in (terminations or {}).items()},
    )


class TwinFeed:
    """The ``obs.*`` feed of one twin day under a degradation profile, released by delivery time.

    The world runs on as the clock goes (issue #213): accepted orders change its directives in place when that
    gives exactly the day simulated from midnight under them (``fork.divergence``); otherwise the day is
    simulated again from midnight and what was delivered already is not delivered again."""

    def __init__(
        self, world: run.World, day: dt.date, profile: str, until_s: float, *, keep_events: bool = False
    ) -> None:
        """``keep_events`` keeps the ground-truth events of the world (the live demo draws them, #300)."""
        self.world, self.day, self.profile, self.until_s = world, day, profile, until_s
        self.keep_events = keep_events
        self.origin = day_start(day)
        self.delivered: dt.datetime | None = None
        self.simulations = 0
        self.sim: Sim | None = None
        self.obs: Observer | None = None
        self._queue: list[tuple[dt.datetime, int, str, bytes]] = []  # records not delivered yet
        self._seen = 0  # observer events already queued
        self._order = 0
        self._closed = False

    def load(self, directives: Directives | None) -> None:
        """The world under ``directives`` from now on: in place when exact, else simulated again."""
        wanted = directives or Directives()
        if self.sim is not None and divergence(self.sim, self.sim.directives, wanted) is None:
            self.sim.directives = wanted
            return
        obs = Observer(self.world.register, self.profile, keep=True)
        self.sim, _ = run.build_sim(
            self.world,
            self.day,
            until_s=self.until_s,
            observers=[obs],
            directives=directives,
            keep_events=self.keep_events,
        )
        self.obs, self._queue, self._seen, self._closed = obs, [], 0, False
        self.simulations += 1
        if self.delivered is not None:
            self._collect(self.delivered)
            self._queue = [r for r in self._queue if r[0] > self.delivered]
            heapq.heapify(self._queue)

    def _collect(self, upto: dt.datetime) -> None:
        """Run the world to ``upto`` (its events at ``upto`` included) and queue what the observers made."""
        assert self.sim is not None and self.obs is not None
        to_s = (upto - self.origin).total_seconds()
        if not self._closed:
            if to_s >= self.sim.until_s:
                self.sim.finish()
                self.obs.close()
                self._closed = True
            else:
                self.sim.advance(math.nextafter(to_s, math.inf))
                self.obs.flush(to_s)
        for topic, e in self.obs.events[self._seen :]:
            self._order += 1
            heapq.heappush(self._queue, (e.ingest_time or e.event_time, self._order, topic, e.to_json()))
        self._seen = len(self.obs.events)

    def pump(self, ingestor: Ingestor, now: dt.datetime) -> int:
        self._collect(now)
        n = 0
        while self._queue and self._queue[0][0] <= now:
            when, _, topic, raw = heapq.heappop(self._queue)
            ingestor.ingest(topic, raw)
            self.delivered = when
            n += 1
        ingestor.tick(now)
        ingestor.flush()  # the DSS acts on everything delivered by now, not on the reorder buffer's lag
        self.delivered = now
        return n


_SPREAD: dict[str, Spread] = {}


def monte_carlo_spread(directory: PlanDirectory, register: Register) -> Spread:
    """The Monte Carlo spread (issue #232): the real freight log's tables of the training days
    (``pred.train_days``) and the committed passenger model (#231); built once per process."""
    hit = _SPREAD.get(directory.network_version)
    if hit is None:
        from raildss_dss.passenger_model import read_model
        from raildss_dss.predict import log_traces, split_days
        from raildss_etl.load import run_stage1

        traces = log_traces(run_stage1(write=False)[0], directory)
        train_days, _ = split_days(traces, int(register.value("pred.train_days")))
        days = set(train_days)
        freight = ProcessTimes.from_log([t for t in traces if t.day in days], directory, register)
        hit = _SPREAD[directory.network_version] = Spread(freight=freight, passenger=read_model())
    return hit


class TwinDss:
    """DS-1, DS-3, DS-4 and DS-5 run incrementally on the feed."""

    def __init__(
        self,
        world: run.World,
        day: dt.date,
        *,
        profile: str = "D0",
        until_s: float,
        closures: Sequence[Closure] = (),
        exit_windows: Mapping[str, list[tuple[float, float]]] | None = None,
        degraded_predictor: bool = False,
        eta_bias_min: float | None = None,
        noise_seed: int = 0,
        incidents: Sequence[Any] = (),
        entry_delays: Mapping[str, float] | None = None,
        keep_events: bool = False,
    ) -> None:
        """``degraded_predictor`` is the BL-3 arm: the same chain with noisy ETAs (``pred.degraded``).
        ``eta_bias_min`` is SCN-18's deliberately wrong DSS: every ETA shifted by this constant, no noise.
        ``incidents`` and ``entry_delays`` are the world's disruptions (ground truth, issue #155).
        ``keep_events``: the feed keeps the world's ground-truth events (the live demo, issue #300)."""
        reg = world.register
        self.world, self.day = world, day
        self.closures, self.exit_windows = list(closures), dict(exit_windows or {})
        self.incidents, self.entry_delays = list(incidents), dict(entry_delays or {})
        self.origin = day_start(day)
        self.directory = PlanDirectory.from_published(register=reg)
        self.estimator = StateEstimator(self.directory, reg)
        self.ingestor = Ingestor(reg, on_event=self._on_event)
        self.observed: dict[tuple[str, str], Observed] = {}  # station calls reported (issue #161)
        process = ProcessTimes.from_log([], self.directory, reg)
        self.predictor: Predictor = (
            DegradedPredictor(process, reg, noise_seed, fixed_bias_min=eta_bias_min)
            if degraded_predictor or eta_bias_min is not None
            else Predictor(process, reg)
        )
        self.detector = Detector.build(self.directory, reg)
        mc = reg.value("cd.monte_carlo")
        self.mc_samples, self.mc_seed = int(mc["samples"]), int(mc["seed"])
        if self.mc_samples > 0:  # the spread the trajectories take around DS-4's fixed times (issue #232)
            self.predictor.spread = monte_carlo_spread(self.directory, reg)
        self.feed = TwinFeed(world, day, profile, until_s, keep_events=keep_events)
        self.feed.load(self._directives({}, {}))
        self._alerts_seen = 0
        # issue #239: unplanned special trains of the world, each announced to the DSS (its path and class)
        # dss.special_train_notice_min before it enters
        notice_s = float(reg.value("dss.special_train_notice_min")) * SECONDS_PER_MIN
        self.specials = [
            (p, p.entry_s - notice_s) for p in world.extra_plans if p.run_id.endswith(f"@{day.isoformat()}")
        ]
        self.announced: set[str] = set()

    def _on_event(self, event: EventEnvelope) -> None:
        """DS-3 takes the event; a station call is also kept, late or not, to check the orders by."""
        self.estimator.apply(event)
        if event.event_type != EventType.STATION_EVENT or event.train_run_id is None:
            return
        key = (token(event.train_run_id), str(event.payload["station"]))
        call = self.observed.setdefault(key, Observed())
        at = (event.event_time - self.origin).total_seconds()
        if event.payload["kind"] == "ARR":
            call.arr_s, call.line = at, str(event.payload.get("line_used"))
        else:
            call.dep_s = at

    def _directives(
        self,
        holds: Mapping[tuple[str, str], float],
        lines: Mapping[tuple[str, str], int],
        terminations: Mapping[str, str] | None = None,
    ) -> Directives:
        return standing_directives(
            self.world,
            self.day,
            closures=self.closures,
            exit_windows=self.exit_windows,
            holds=holds,
            lines=lines,
            incidents=self.incidents,
            entry_delays=self.entry_delays,
            terminations=terminations,
        )

    def commit(
        self,
        holds: Mapping[tuple[str, str], float],
        lines: Mapping[tuple[str, str], int],
        terminations: Mapping[str, str] | None = None,
    ) -> None:
        self.feed.load(self._directives(holds, lines, terminations))

    def _announce(self, now_s: float) -> None:
        """Tell the DSS of every special train announced by ``now_s`` (issue #239)."""
        for plan, at_s in self.specials:
            run_id = token(plan.run_id)
            if at_s <= now_s and run_id not in self.announced:
                self.directory.add_path(run_id, [n.op for n in plan.nodes], plan.category)
                self.announced.add(run_id)

    def advance(self, now_s: float) -> DssView:
        now = self.origin + dt.timedelta(seconds=now_s)
        self._announce(now_s)
        self.feed.pump(self.ingestor, now)
        snap = self.estimator.snapshot(now)
        preds = self.predictor.predict(self.estimator, now)
        occs = occupations(preds, snap, self.estimator, self.directory, self.predictor.horizon)
        conflicts = self.detector.detect(occs, now)
        if self.mc_samples > 0 and conflicts:  # issue #232: Monte Carlo P(conflict) (cd.monte_carlo)
            samples = self.predictor.sample(self.estimator, now, self.mc_samples, self.mc_seed + round(now_s))
            p = p_conflict(
                self.detector, samples, snap, self.estimator, self.directory, self.predictor.horizon, now
            )
            for c in conflicts:
                c.p_conflict = p.get(c.key, 0.0)
        fixes = {t.run_id: now_s - t.last_fix_age_s for t in snap.trains if t.last_fix_age_s is not None}
        new = self.ingestor.alerts[self._alerts_seen :]
        self._alerts_seen = len(self.ingestor.alerts)
        return DssView(
            now_s=now_s,
            version=snap.version,
            state_hash=snap.hash,
            alerts=[
                {"kind": a.kind, "priority": a.priority, "source": a.source, "detail": a.detail} for a in new
            ],
            snapshot=gates.StateSnapshot(
                snapshot_hash=f"v{snap.version}",
                network_version=snap.network_version,
                taken_at_s=now_s,
                train_last_fix_s=fixes,
            ),
            known_trains=frozenset(fixes),
            conflicts=list(conflicts),
            stale=frozenset(t.run_id for t in snap.trains if t.stale),
            observed=self.observed,
        )


# --------------------------------------------------------------------------- per-train bound (#161)
def later_attribution(
    later: Sequence[Mapping[str, Any]],
    sims: Mapping[str, Any],
    day: dt.date,
    register: Register,
    *,
    cap_min: float,
    window_end_s: float,
    reasons: Mapping[str, str],
) -> dict[str, str]:
    """FV-05 (issue #161): why each train the day's DSS arm makes more than ``cap_min`` later than BL-0 is
    so. The reason recorded when its orders were accepted, if any; else, when it first fell more than the
    bound behind BL-0 after the loop's window (``window_end_s``), that it did so under BL-0 dispatching after
    the window (with the orders accepted in it), and how late it was when the window ended. A train with no
    reason is left out: it went past the bound inside the window without one."""
    from raildss_verifier import network

    net = network.load(register.value("network.version"))
    dss = sandbox.departures(sims["DSS"], day, net, register)
    bl0 = sandbox.departures(sims["BL-0"], day, net, register)
    out: dict[str, str] = {}
    for m in later:
        rid = token(str(m["run_id"]))
        if m["delta_exit_delay_min"] <= cap_min:
            continue
        if rid in reasons:
            out[rid] = reasons[rid]
            continue
        rows = sorted((t, s, t - bl0[(r, s)]) for (r, s), t in dss.items() if r == rid and (r, s) in bl0)
        past = next(((t, s) for t, s, d in rows if d > cap_min * SECONDS_PER_MIN), None)
        if past is None or past[0] < window_end_s:
            continue
        before = max((d for t, _, d in rows if t < window_end_s), default=0.0)
        hhmm = (
            f"{int(past[0]) // SECONDS_PER_HOUR:02d}:{int(past[0]) % SECONDS_PER_HOUR // SECONDS_PER_MIN:02d}"
        )
        out[rid] = (
            f"after the loop window: {before / SECONDS_PER_MIN:+.0f} min against BL-0 when it ended, "
            f"past the bound at {past[1]} {hhmm} under BL-0 dispatching after the window"
        )
    return out


def later_than(departures: Sequence[Any], reference: Mapping[tuple[str, str], float]) -> dict[str, float]:
    """Per train, the most minutes it leaves a station later than in ``reference`` (only trains later)."""
    out: dict[str, float] = {}
    for d in departures:
        base = reference.get((token(d.run_id), d.station))
        if base is None:
            continue
        late = round((d.dep_s - base) / SECONDS_PER_MIN, 1)
        if late > out.get(d.run_id, 0.0):
            out[d.run_id] = late
    return out


# --------------------------------------------------------------------------- the planner
def schedule_hint(instance: displib.Instance, doc: dict[str, Any], occupancy: Any) -> dict[str, Any]:
    """A twin schedule as a DISPLIB solution (times floored as in the IR): the CP-SAT warm start."""
    schedule = schedule_from_trace(instance, occupancy)
    paths: dict[int, list[tuple[int, int]]] = {}
    for ti, train in enumerate(instance.trains):
        preds = {e.operation for o in train.operations for e in o.successors}
        shift = int(len([o for o in train.operations if o.id not in preds]) > 1)
        ops = {o.id: o for o in train.operations}
        path = [(oid, math.floor(t + 1e-6)) for oid, t in schedule[ti]]
        p = [(0, path[0][1])] if shift else []
        p += [(shift + oid, t) for oid, t in path]
        last_oid, last_t = path[-1]
        p.append((shift + len(train.operations), last_t + ops[last_oid].min_duration))
        paths[ti] = p
    return {"objective_value": cpsat.objective_of(doc, paths), "events": cpsat.order_events(doc, paths)}


def decisions_of(
    instance: displib.Instance,
    solution: Mapping[str, Any],
    booked: Mapping[tuple[str, str], float | None],
    start_s: float,
    end_s: float,
) -> tuple[list[Decision], list[Hold]]:
    """The CP-SAT solution as departure decisions (station, line, time) and the holds beyond booked."""
    paths: dict[int, list[tuple[int, int]]] = {}
    for e in solution["events"]:
        paths.setdefault(int(e["train"]), []).append((int(e["operation"]), int(e["time"])))
    decisions: list[Decision] = []
    holds: list[Hold] = []
    for ti, path in paths.items():
        train = instance.trains[ti]
        preds = {e.operation for o in train.operations for e in o.successors}
        shift = int(len([o for o in train.operations if o.id not in preds]) > 1)
        run_id = token(train.id)
        for n, (idx, t) in enumerate(path[:-2]):  # the last station op is the exit, not a departure
            oid = idx - shift
            if not 0 <= oid < len(train.operations):
                continue
            op = train.operations[oid]
            nxt = path[n + 1][1]  # the IR floors its times; an order is never earlier than the plan: round up
            if op.kind != "station" or not start_s <= nxt < end_s:
                continue
            line_no = int(op.resources[0].resource.rpartition("/")[2])
            decisions.append(Decision(run_id, op.node, line_no, float(nxt)))
            base = booked.get((run_id, op.node))
            if op.min_duration > 0 and nxt - (base if base is not None else t) > MIN_HOLD_S:
                holds.append(
                    Hold(run_id, op.node, float(nxt), float(nxt) - (base if base is not None else t))
                )
    return decisions, holds


def decision_ops(instance: displib.Instance) -> dict[tuple[str, str, int], tuple[int, int]]:
    """``(run id, station, line) -> (train, operation)`` in the DISPLIB document: the inverse of
    :func:`decisions_of` (a decision is the end of its station operation)."""
    out: dict[tuple[str, str, int], tuple[int, int]] = {}
    for ti, train in enumerate(instance.trains):
        preds = {e.operation for o in train.operations for e in o.successors}
        shift = int(len([o for o in train.operations if o.id not in preds]) > 1)
        run_id = token(train.id)
        for oid, op in enumerate(train.operations):
            if op.kind != "station" or not op.resources:
                continue
            line_no = int(op.resources[0].resource.rpartition("/")[2])
            out.setdefault((run_id, op.node, line_no), (ti, oid + shift))
    return out


def _keeps(solution: Mapping[str, Any], fixed: Sequence[cpsat.Fixed]) -> bool:
    """Whether a DISPLIB solution uses every fixed operation and ends it within its bounds."""
    paths = cpsat.paths_from_solution({}, solution)
    ends = {(ti, a): t for ti, p in paths.items() for (a, _), (_, t) in itertools.pairwise(p)}
    return all((e := ends.get((ti, oi))) is not None and lo <= e <= hi for ti, oi, lo, hi in fixed)


def churn(previous: Sequence[Decision], current: Sequence[Decision], tolerance_s: float) -> int:
    """Decisions of the previous plan that the current one changes: another line, or a departure moved
    by more than ``tolerance_s`` (decisions only one of the plans covers are not counted)."""
    now = {(d.run_id, d.station): d for d in current}
    changed = 0
    for d in previous:
        c = now.get((d.run_id, d.station))
        if c is not None and (c.line_no != d.line_no or abs(c.dep_s - d.dep_s) > tolerance_s):
            changed += 1
    return changed


class TwinPlanner:
    """Builds and verifies the options of one cycle (greedy + warm-started CP-SAT).

    ``planner="cpsat"`` (issue #152) makes CP-SAT the primary planner: its verified plan carries the
    rolling state, with the frozen decisions and accepted orders as constraints, the previous plan kept
    by a stability term and the delay objective capped by the greedy hint's. Greedy is the fallback when
    CP-SAT has no verified plan in time."""

    def __init__(
        self,
        world: run.World,
        day: dt.date,
        *,
        cpsat_enabled: bool = True,
        planner: str = "greedy",
        alternatives: int = 1,
        workers: int | None = None,
        time_limit_s: float | None = None,
        register: Register | None = None,
        options: bool = True,
        fork: bool | None = None,
        deterministic: bool = False,
    ) -> None:
        """``options=False`` leaves out the disruption options and contingent plans (issue #156). ``fork``
        overrides ``opt.parallel.fork`` (issue #213: the twin forked at the cycle's state, in parallel).
        ``deterministic`` (issue #220, evaluation): CP-SAT stops after a deterministic time of
        ``eval.cpsat.deterministic_time_per_s`` per second of the cycle's budget, so the run reproduces on any
        machine; the latency path keeps the wall-clock budget."""
        self.world, self.day = world, day
        self.reg = register or world.register
        self.dispatcher = GreedyDispatcher(world, self.reg)
        self.planner = planner
        self.cpsat_enabled, self.alternatives = cpsat_enabled or planner == "cpsat", alternatives
        stab = self.reg.value("opt.stability")
        self.stability = (int(stab["per_s"]), int(stab["drop"]))
        self.churn_s = float(stab["churn_s"])
        self.freeze_tol = int(stab["freeze_tolerance_s"])
        self.time_limit_s = time_limit_s  # None: opt.time_limit_s of the cycle (routine or disruption)
        self.workers = workers if workers is not None else int(self.reg.value("opt.workers"))
        self.deterministic = deterministic
        det = self.reg.value("eval.cpsat")
        self.det_per_s, self.wall_cap = float(det["deterministic_time_per_s"]), float(det["wall_cap_factor"])
        self.det_workers = int(det["workers"])
        opts = self.reg.value("opt.disruption")  # disruption options (issue #156)
        self.options = options
        self.contingent_s = [float(m) * SECONDS_PER_MIN for m in opts["contingent_etr_min"]]
        self.short_terminate = bool(opts["short_terminate"])
        self.terminate_hold_s = float(opts["terminate_min_hold_min"]) * SECONDS_PER_MIN
        self.terminate_penalty = float(opts["terminate_penalty_min"])
        self.recross_tries = int(opts["recross_tries"])
        self.plans = {token(p.run_id): p for p in run.plans_for(world, day)[0]}
        contrast = self.reg.value("opt.contrast")  # issues #154, #196
        self.contrasts = int(contrast["per_cycle"])
        self.contrast_margin_s = float(contrast["margin_s"])
        self._references: dict[str, dict[tuple[str, str], float]] = {}  # BL-0 departures (issue #161)
        # the CP-SAT instances solved (seed 0), with greedy's hint and the solve's outcome, when a benchmark
        # asks for them (issue #158: time-to-quality curves); None keeps nothing
        self.captured: list[dict[str, Any]] | None = None
        # the twin runs of a cycle (issue #213): forked from templates at the cycle's state where exact, in
        # parallel (opt.parallel); from the start of the day otherwise, and on a platform without fork
        par = self.reg.value("opt.parallel")
        self.runs = Runs(
            world,
            day,
            workers=int(par["workers"]),
            fork=bool(par["fork"]) if fork is None else fork,
            grid=stop_grid([HINT_END_S]),
        )
        self.horizon_s = float(self.reg.value("cd.horizon_min")) * SECONDS_PER_MIN  # G3's (sandbox.replay)
        # issue #223: what options are ranked by, and how far G3 and its baseline run on past the window
        self.rank_kpi, self.settle = judge_horizon(self.reg)
        mc = self.reg.value("ver.mc_g3")  # issue #233: Monte Carlo G3
        self.mc_samples, self.mc_seed = int(mc["samples"]), int(mc["seed"])
        self.mc_noise_rules = frozenset(str(r) for r in mc["noise_rules"])
        self._mc_standing: tuple[float, Directives] | None = None  # the cycle's world, for its replays
        self._warm = False  # the running-time caches warmed for the forked replays
        self.freeze_s = float(self.reg.value("opt.freeze_window_min")) * SECONDS_PER_MIN
        plan_orders = self.reg.value("opt.plan_orders")
        self.plan_orders_max = int(plan_orders["max_orders"])
        self.decided_lookahead_s = float(plan_orders["decided_lookahead_min"]) * SECONDS_PER_MIN
        self._settle_now: float | None = None
        self._settled: dict[tuple[Any, ...], Future[dict[str, float]]] = {}  # this cycle's settle runs
        self.inst = self.runs.inst

    def solver_info(self) -> dict[str, Any]:
        return {
            "planner": self.planner,
            "cpsat": self.cpsat_enabled,
            "alternatives": self.alternatives,
            "workers": self.workers,
            "time_limit_s": self.time_limit_s,
            "deterministic": self.deterministic,
        }

    def rejudge(
        self,
        ctx: PlanContext,
        plan_id: str,
        decisions: list[Decision],
        holds: list[Hold],
        terminations: Mapping[str, str] | None = None,
    ) -> sandbox.G3Result:
        """G3 of a recorded plan: a solver option is replayed by checking its plan, not by solving again."""
        standing, baseline = self._world(ctx)
        return self._judge(ctx, plan_id, decisions, holds, standing, baseline, terminations)

    def _world(self, ctx: PlanContext) -> tuple[Directives, sandbox.BaselineDigest]:
        """What holds in the world the plan is judged in, and the BL-0 run in it (the baseline)."""
        standing, baseline = self._world_f(ctx)
        return standing, baseline.result()

    def _standing(self, ctx: PlanContext) -> Directives:
        return standing_directives(
            self.world,
            self.day,
            closures=ctx.closures,
            exit_windows=ctx.exit_windows,
            holds=ctx.commit_holds,
            lines=ctx.commit_lines,
            incidents=ctx.incidents,
            entry_delays=ctx.entry_delays,
            terminations=ctx.commit_terminations,
        )

    def _world_f(self, ctx: PlanContext) -> tuple[Directives, Future[sandbox.BaselineDigest]]:
        standing = self._standing(ctx)
        start, end = ctx.now_s, ctx.now_s + self.horizon_s

        def digest(report: RunReport, sim: Sim) -> sandbox.BaselineDigest:
            return sandbox.digest(report, sim, self.day, start, end, self.settle)

        return standing, self.runs.submit("world", standing, end, f"{self.inst}-loop-baseline", digest)

    def _g3_base(self, ctx: PlanContext, standing: Directives) -> Directives:
        """What every candidate of the cycle is replayed under: the world and the frozen decisions."""
        empty = self._sandbox(ctx, "base", [], [])
        return sandbox.replay_directives(self.runs.plans, ctx.now_s, empty, standing)

    def _prepare(self, ctx: PlanContext, imposed: Sequence[Decision]) -> None:
        """The templates of the cycle's runs at its time (issue #213): run on from the last cycle, or built
        again when the past would differ (a new incident, an order on a train already gone by)."""
        standing = self._standing(ctx)
        self.runs.prepare("world", standing, ctx.now_s)
        self.runs.prepare("g3", self._g3_base(ctx, standing), ctx.now_s)
        self.runs.prepare("greedy", self._greedy_directives(ctx, imposed)[0], ctx.now_s)

    def warm(self, ctx: PlanContext) -> None:
        """Build the templates before the first cycle (a planner that runs all day has them); with Monte Carlo
        G3, warm the running-time caches its forked replays inherit (issue #233)."""
        imposed, _ = self._frozen_of(ctx, impose=self.planner == "cpsat")
        self._prepare(ctx, imposed)
        if self.mc_samples > 0:
            self._warm_caches()

    def _replan(
        self,
        ctx: PlanContext,
        imposed: Sequence[Decision],
        checked: Sequence[Decision],
        suffix: str = "",
        *,
        horizon_s: float | None = None,
        terminations: Mapping[str, str] | None = None,
        promote: Sequence[str] = (),
        holds: Mapping[tuple[str, str], float] | None = None,
    ) -> GreedyPlan:
        """The greedy plan of the cycle; an option adds its short-terminations or promoted trains."""
        return self._replan_f(
            ctx,
            imposed,
            checked,
            suffix,
            horizon_s=horizon_s,
            terminations=terminations,
            promote=promote,
            holds=holds,
        ).result()

    def _greedy_directives(
        self,
        ctx: PlanContext,
        imposed: Sequence[Decision],
        *,
        horizon_s: float | None = None,
        terminations: Mapping[str, str] | None = None,
        promote: Sequence[str] = (),
        holds: Mapping[tuple[str, str], float] | None = None,
    ) -> tuple[Directives, float]:
        return self.dispatcher.plan_directives(
            self.day,
            ctx.now_s,
            horizon_s=horizon_s,
            closures=ctx.closures,
            exit_windows=ctx.exit_windows,
            frozen=imposed,
            policy_from_s=ctx.policy_from_s,
            incidents=ctx.incidents,
            entry_delays=ctx.entry_delays,
            terminations={**ctx.commit_terminations, **(terminations or {})},
            promote=promote,
            extra_holds=holds,
        )

    def _replan_f(
        self,
        ctx: PlanContext,
        imposed: Sequence[Decision],
        checked: Sequence[Decision],
        suffix: str = "",
        *,
        horizon_s: float | None = None,
        terminations: Mapping[str, str] | None = None,
        promote: Sequence[str] = (),
        holds: Mapping[tuple[str, str], float] | None = None,
        until_gone: bool = False,
    ) -> Future[GreedyPlan]:
        """``until_gone``: the run may end once every train of the cycle's window has left (the CP-SAT warm
        start reads only theirs, issue #213), on the hour, and at the latest at the end of ``horizon_s``."""
        ends = {**ctx.commit_terminations, **(terminations or {})}
        directives, end_s = self._greedy_directives(
            ctx, imposed, horizon_s=horizon_s, terminations=terminations, promote=promote, holds=holds
        )
        plan_id, start = ctx.plan_id + suffix, ctx.now_s
        started = time.perf_counter()

        def digest(report: RunReport, sim: Sim) -> GreedyPlan:
            return self.dispatcher.plan_result(
                self.day,
                start,
                end_s,
                report,
                sim,
                closures=ctx.closures,
                frozen=imposed,
                committed=checked,
                plan_id=plan_id,
                terminations=ends,
                started=started,
            )

        stop = None
        if until_gone:
            window_end = ctx.now_s + self.horizon_s

            def gone(sim: Sim) -> bool:
                return all(t.status in GONE for t in sim.trains if t.plan.entry_s <= window_end)

            stop = (gone, float(SECONDS_PER_HOUR), ctx.now_s)
        return self.runs.submit("greedy", directives, end_s, f"{self.inst}-greedy-{plan_id}", digest, stop)

    def plan(self, ctx: PlanContext) -> PlanSet:
        """The options of a cycle. The twin runs that do not wait for one another start together, forked
        from the cycle's templates (issue #213); the candidates are added in the same order as one by one."""
        t0 = time.perf_counter()
        imposed, checked = self._frozen_of(ctx, impose=self.planner == "cpsat")
        self._prepare(ctx, imposed)
        # CP-SAT is the cycle's longest chain (its warm start, the instance, the solve, its G3): with forks it
        # starts first, in a process of its own that makes its own warm start and baseline from its copies of
        # the templates; run in process, it comes after the contrasts, as before
        early = ctx.verify and self.cpsat_enabled and self.runs.enabled
        solved = self.runs.call(lambda: self._cpsat_all(ctx, imposed, checked)) if early else None
        gp_f = self._replan_f(ctx, imposed, checked)
        if not ctx.verify:
            out = PlanSet(decisions=gp_f.result().decisions)
            out.runtime_s = round(time.perf_counter() - t0, 2)
            return out
        end_s = ctx.now_s + self.dispatcher.horizon_s
        standing, baseline_f = self._world_f(ctx)
        self._mc_standing = (ctx.now_s, standing)  # Monte Carlo G3 replays the cycle's options in it (#233)
        reference_f = self._reference_f(ctx)
        gp = gp_f.result()
        baseline = baseline_f.result()
        out = PlanSet(decisions=gp.decisions)
        out.baseline = dict(baseline.kpis)
        g3_f = self._judge_f(ctx, f"{ctx.plan_id}-greedy", gp.decisions, gp.holds, standing, baseline, {})
        # contrasting options (issue #154): their re-solves start now, from the greedy plan's decisions
        fixed, committed = self._frozen_of(ctx, impose=True)
        jobs = [
            (trains, first, resource, self._replan_f(ctx, fixed, committed, "-contrast", holds=holds))
            for trains, first, resource, holds in self._contrast_jobs(ctx, self._greedy_shape(gp))
        ]
        seen: set[tuple[Any, ...]] = set()

        def add(cand: Candidate, force: bool = False) -> None:
            sig = self._signature(cand)
            if sig in seen and not force:
                return
            seen.add(sig)
            out.candidates.append(cand)
            if cand.verified and out.first_plan_s is None:  # DSC-06: the first verified option
                out.first_plan_s = round(time.perf_counter() - t0, 2)

        add(self._greedy_candidate(ctx, gp, g3_f.result(), "greedy", {}))
        if self.options and self._disrupted(ctx, end_s):
            for option in self._options(ctx, gp, standing, baseline, imposed, checked):
                add(option)
        base = out.candidates[0]
        judged = [
            (
                trains,
                first,
                resource,
                alt,
                self._judge_f(
                    ctx, f"{ctx.plan_id}-contrast:{first}", alt.decisions, alt.holds, standing, baseline
                ),
            )
            for trains, first, resource, alt in ((t, f, r, a.result()) for t, f, r, a in jobs)
        ]
        for trains, first, resource, alt, g3 in judged:
            cand = self._greedy_candidate(ctx, alt, g3.result(), f"contrast:{first}", {})
            c = self._finish_contrast(base, cand, trains, first, resource)
            out.contrasts.append(c)
            if c.reversed and c.verified:  # a failed re-solve is the 'why not' answer, not an option
                add(c.candidate)
        if "disruption" in ctx.triggers and self.options and self._disrupted(ctx, end_s):
            out.contingent = self._contingent(ctx, imposed, checked)
        if solved is None and self.cpsat_enabled:
            solved = self.runs.call(lambda: self._cpsat_all(ctx, imposed, checked, standing, baseline))
        if solved is not None:
            results, captured = solved.result()
            if self.captured is not None:
                self.captured.extend(captured)
            for k, solution in results:
                if solution is None:
                    out.notes.append(f"cpsat seed {k}: no solution")
                    continue
                if not solution.g3.baseline_trace_hash:  # judged in its own process: the baseline is ours
                    solution.g3 = sandbox.with_baseline(solution.g3, baseline)
                # the primary plan is kept even when it equals greedy's
                add(solution, force=k == 0 and self.planner == "cpsat")
        if self.planner == "cpsat":
            primary = next((c for c in out.candidates if c.name == "cpsat" and c.verified), None)
            if primary is not None:
                out.decisions = [
                    Decision(d.run_id, d.station, d.line_no, d.dep_s) for d in primary.g3.departures
                ]
                out.planner = "cpsat"
            else:
                out.notes.append("planner: no verified CP-SAT plan, greedy fallback")
        reference = self._references.setdefault(self._reference_key(ctx), reference_f.result())
        for cand in out.candidates:
            cand.later_min = later_than(cand.g3.departures, reference)
        out.churn = churn(ctx.previous, out.decisions, self.churn_s) if ctx.previous else None
        out.runtime_s = round(time.perf_counter() - t0, 2)
        return out

    def reference(self, ctx: PlanContext) -> dict[tuple[str, str], float]:
        """BL-0 as the plans know it: the day with the disruptions announced and no order at all. Its
        departures, (train, station) -> s, are what the per-train bound measures a plan by (issue #161)."""
        key = self._reference_key(ctx)
        hit = self._references.get(key)
        if hit is None:
            hit = self._references[key] = self._reference_f(ctx).result()
        return hit

    @staticmethod
    def _reference_key(ctx: PlanContext) -> str:
        return repr(
            (ctx.closures, sorted(ctx.exit_windows.items()), ctx.incidents, sorted(ctx.entry_delays.items()))
        )

    def _reference_f(self, ctx: PlanContext) -> Future[dict[tuple[str, str], float]]:
        """The reference run, started (once per disruption set; no template: it is a day of its own)."""
        known = self._references.get(self._reference_key(ctx))
        if known is not None:
            return Future(known)
        directives = standing_directives(
            self.world,
            self.day,
            closures=ctx.closures,
            exit_windows=ctx.exit_windows,
            holds={},
            lines={},
            incidents=ctx.incidents,
            entry_delays=ctx.entry_delays,
        )

        def digest(_report: RunReport, sim: Sim) -> dict[tuple[str, str], float]:
            return sandbox.departures(sim, self.day, self.dispatcher.net, self.reg)

        return self.runs.submit("reference", directives, None, f"{self.inst}-loop-bl0", digest)

    # ------------------------------------------------------------------ candidates
    @staticmethod
    def _frozen_of(ctx: PlanContext, impose: bool = False) -> tuple[list[Decision], list[Decision]]:
        """What the greedy plan must keep: (imposed as directives, only checked by G2).

        The loop imposes them in every cycle (issue #228, ``ctx.impose``): the greedy plan reproduces its
        own earlier decisions only in an unchanged world, and a hold no longer sends a queued train to the
        back of its queue (#127, #137). With CP-SAT as the primary planner (issue #152) greedy (the fallback
        and the hint) imposes them in any case. They are checked always (VER-FRZ-01). The commit window's
        decisions are only checked: imposed as holds as well, they collide in a world that has moved on (an
        SCN-07 greedy plan then left a train 14 min after its frozen time; issue #228)."""
        fixed = ctx.frozen + ctx.history
        return (fixed, ctx.committed) if ctx.impose or impose else ([], fixed + ctx.committed)

    @staticmethod
    def _signature(c: Candidate) -> tuple[Any, ...]:
        return (
            tuple(sorted((h.run_id, h.station, round(h.until_s)) for h in c.holds)),
            tuple(sorted((d.run_id, d.station, d.line_no) for d in c.decisions)),
            tuple(sorted(c.terminations.items())),
        )

    def _sandbox(
        self,
        ctx: PlanContext,
        plan_id: str,
        decisions: list[Decision],
        holds: list[Hold],
        terminations: Mapping[str, str] | None = None,
    ) -> sandbox.SandboxPlan:
        frozen = ctx.frozen + ctx.history
        keys = {(f.run_id, f.station) for f in frozen}
        return sandbox.SandboxPlan(
            plan_id=plan_id,
            holds=[
                sandbox.Hold(run_id=h.run_id, station=h.station, until_s=h.until_s)
                for h in holds
                if (h.run_id, h.station) not in keys
            ]
            + [sandbox.Hold(run_id=f.run_id, station=f.station, until_s=f.dep_s) for f in frozen],
            lines=[
                sandbox.LineChoice(run_id=d.run_id, station=d.station, line_no=d.line_no)
                for d in decisions
                if (d.run_id, d.station) not in keys
            ]
            + [sandbox.LineChoice(run_id=f.run_id, station=f.station, line_no=f.line_no) for f in frozen],
            maintenance=[
                MaintenanceBlock(
                    block_id=self.dispatcher.block_of[c.segment],
                    line_id=c.line_id,
                    start_s=c.start_s,
                    end_s=c.end_s,
                )
                for c in ctx.closures
            ],
            frozen=[
                FrozenCall(run_id=f.run_id, op=f.station, line_no=f.line_no, dep_s=f.dep_s) for f in frozen
            ],
            terminations=dict(terminations or {}),
        )

    def _judge(
        self,
        ctx: PlanContext,
        plan_id: str,
        decisions: list[Decision],
        holds: list[Hold],
        standing: Directives,
        baseline: Any,
        terminations: Mapping[str, str] | None = None,
    ) -> sandbox.G3Result:
        return self._judge_f(ctx, plan_id, decisions, holds, standing, baseline, terminations).result()

    def _judge_f(
        self,
        ctx: PlanContext,
        plan_id: str,
        decisions: list[Decision],
        holds: list[Hold],
        standing: Directives,
        baseline: Any,
        terminations: Mapping[str, str] | None = None,
    ) -> Future[sandbox.G3Result]:
        """G3 of a plan (as ``sandbox.replay``), run forked from the cycle's G3 template where exact. With the
        settle horizon (issue #223), its A5 and C2 are those of what the loop issues of the plan
        (``_issued``), measured on a run of their own."""
        plan = self._sandbox(ctx, plan_id, decisions, holds, terminations)
        directives = sandbox.replay_directives(self.runs.plans, ctx.now_s, plan, standing)
        start, end = ctx.now_s, ctx.now_s + self.horizon_s

        def digest(report: RunReport, sim: Sim) -> sandbox.G3Result:
            return sandbox.judge(
                self.day,
                start,
                end,
                plan,
                report,
                sim,
                baseline,
                snapshot=None,
                net=self.dispatcher.net,
                register=self.reg,
            )

        g3_f = self.runs.submit("g3", directives, end, f"{self.inst}-g3-{plan.plan_id}", digest)
        if self.settle is None:
            return g3_f
        return _Settled(g3_f, self._settle_f(ctx, plan_id, decisions, holds, standing, terminations))

    # ------------------------------------------------------------------ Monte Carlo G3 (issue #233)
    def monte_carlo(self, ctx: PlanContext, candidates: Sequence[Candidate]) -> None:
        """Monte Carlo G3 (FR-VER-05, DSC-19): each candidate's plan replayed ``ver.mc_g3.samples`` times from
        the cycle's state with the twin's run-time and dwell noise (FR-TWIN-11) from the fork on, each replay
        seeded; ``cand.mc`` gets P(hard violation), P(deadlock) and the weighted delay's distribution. The
        replays of every candidate start together (forked, in parallel); a candidate judged before is not
        replayed again."""
        if self.mc_samples <= 0 or self._mc_standing is None or self._mc_standing[0] != ctx.now_s:
            return
        standing = self._mc_standing[1]
        self._warm_caches()
        todo = [c for c in candidates if c.mc is None]
        jobs = [(c, [self._mc_f(ctx, c, standing, k) for k in range(self.mc_samples)]) for c in todo]
        for cand, futures in jobs:
            cand.mc = mc_summary([f.result() for f in futures])

    def _warm_caches(self) -> None:
        """Once: the day under BL-0 in this process, and every plan's reference times, so the running-time and
        reference caches the forked replays inherit are warm (a cold cache cost a replay about 4 s, #233)."""
        if self._warm:
            return
        _, sim = run.run_day(self.world, self.day, plans=self.runs.plans)
        for p in self.runs.plans:
            sandbox.references(sim, p)
        self._warm = True

    def _mc_f(self, ctx: PlanContext, cand: Candidate, standing: Directives, k: int) -> Future[McOutcome]:
        """One stochastic replay of a candidate: (hard violation, deadlock or stuck train, refused step,
        noise-only rule broken, weighted delay, every rule broken on the executed trace)."""
        plan = self._sandbox(
            ctx, f"{ctx.plan_id}-{cand.name}-mc{k}", cand.decisions, cand.holds, cand.terminations
        )
        directives = sandbox.replay_directives(self.runs.plans, ctx.now_s, plan, standing)
        start, end, seed, reg = ctx.now_s, ctx.now_s + self.horizon_s, self.mc_seed + k, self.reg
        noise = self.mc_noise_rules

        def prepare(sim: Sim) -> None:
            sim.pert = Perturbations(reg, seed)
            sim.pert_from_s = start

        def digest(report: RunReport, sim: Sim) -> McOutcome:
            g3 = sandbox.judge(
                self.day,
                start,
                end,
                plan,
                report,
                sim,
                None,
                snapshot=None,
                net=self.dispatcher.net,
                register=reg,
                g4=False,
            )
            # a hard violation is a FAIL-level rule broken on the executed trace; a planned step the twin
            # refused (another train where the plan put this one) did not happen: robustness, not safety. A
            # rule the twin's noise alone breaks (ver.mc_g3.noise_rules: a leg run faster than the line speed
            # under a factor below 1) is not the plan's
            executed = [v for v in g3.violations if v.source == "replay"]
            broken = tuple(sorted({v.rule_id for v in executed}))
            hard = any(r not in noise for r in broken)
            noisy = any(v.rule_id in noise for v in executed)
            dead = any(v.source in ("deadlock", "stuck") for v in g3.violations)
            refused = any(v.source == "plan_step" for v in g3.violations)
            return hard, dead, refused, noisy, float(g3.kpis["plan"][sandbox.WEIGHTED]), broken

        return self.runs.submit(
            "g3", directives, end, f"{self.inst}-g3mc-{plan.plan_id}", digest, prepare=prepare, exact=False
        )

    def _issued(
        self,
        ctx: PlanContext,
        plan_id: str,
        decisions: Sequence[Decision],
        holds: Sequence[Hold],
        terminations: Mapping[str, str] | None,
    ) -> sandbox.SandboxPlan:
        """What the loop issues of a plan if it is accepted (issue #223): the orders of the cycle's decisions
        (``actions_for``), its decisions in the freeze window (#222, at most ``opt.plan_orders.max_orders``;
        the decisions' trains' on to ``decided_lookahead_min``, #225) and the short-terminations of the
        decisions' trains. The rest of the plan is planned again by the next
        cycles; the day's A5 is made by what is issued (#221)."""
        ends = dict(terminations or {})
        targeted = {t for trains, _ in ctx.decisions for t in trains}
        acts = [
            a
            for trains, resource in ctx.decisions
            for a in actions_for(decisions, holds, trains, resource)
            if a.run_id not in ends
        ]
        taken = {(a.run_id, a.station) for a in acts}
        lookahead = self.decided_lookahead_s > 0  # issue #225: the decisions' trains, on to the lookahead
        window = PlanWindow(
            (),
            ctx.now_s,
            ctx.now_s + self.freeze_s,
            tuple(sorted(taken)),
            tuple(sorted({a.run_id for a in acts})) if lookahead else (),
            ctx.now_s + self.decided_lookahead_s if lookahead else None,
        )
        acts += plan_window_actions(decisions, holds, ends, window)[: self.plan_orders_max]
        return sandbox.SandboxPlan(
            plan_id=f"{plan_id}-issued",
            holds=[
                sandbox.Hold(run_id=a.run_id, station=a.station, until_s=a.until_s)
                for a in acts
                if a.kind == "hold_until" and a.until_s is not None
            ],
            lines=[
                sandbox.LineChoice(run_id=a.run_id, station=a.station, line_no=a.line_no)
                for a in acts
                if a.kind == "receive_on_line" and a.line_no is not None
            ],
            terminations={r: st for r, st in ends.items() if r in targeted},
        )

    def _settle_f(
        self,
        ctx: PlanContext,
        plan_id: str,
        decisions: Sequence[Decision],
        holds: Sequence[Hold],
        standing: Directives,
        terminations: Mapping[str, str] | None,
    ) -> Future[dict[str, float]]:
        """The settle horizon's KPIs of what the loop issues of a plan, against the world under the orders in
        force (the G3 baseline): no frozen decision is imposed, as in the day the orders make (#221). Plans
        that issue the same orders share the run."""
        issued = self._issued(ctx, plan_id, decisions, holds, terminations)
        directives = sandbox.replay_directives(self.runs.plans, ctx.now_s, issued, standing)
        key = (
            ctx.now_s,
            tuple(sorted(directives.holds.items())),
            tuple(sorted(directives.lines.items())),
            tuple(sorted(directives.terminations.items())),
        )
        if self._settle_now != ctx.now_s:
            self._settle_now, self._settled = ctx.now_s, {}
        hit = self._settled.get(key)
        if hit is not None:
            return hit
        start, end, how = ctx.now_s, ctx.now_s + self.horizon_s, self.settle
        assert how is not None

        def digest(_report: RunReport, sim: Sim) -> dict[str, float]:
            return sandbox.settle(sim, self.day, start, end, how)

        out = self._settled[key] = self.runs.submit(
            "world", directives, end, f"{self.inst}-g3s-{issued.plan_id}", digest
        )
        return out

    def _greedy(
        self,
        ctx: PlanContext,
        gp: GreedyPlan,
        standing: Directives,
        baseline: Any,
        name: str = "greedy",
        terminations: Mapping[str, str] | None = None,
    ) -> Candidate:
        ends = dict(terminations or {})
        g3 = self._judge(ctx, f"{ctx.plan_id}-{name}", gp.decisions, gp.holds, standing, baseline, ends)
        return self._greedy_candidate(ctx, gp, g3, name, ends)

    @staticmethod
    def _greedy_candidate(
        ctx: PlanContext, gp: GreedyPlan, g3: sandbox.G3Result, name: str, ends: Mapping[str, str]
    ) -> Candidate:
        return Candidate(
            name=name,
            plan_id=ctx.plan_id,
            decisions=[d for d in gp.decisions if d.run_id not in ends],
            holds=[h for h in gp.holds if h.run_id not in ends],
            g1=None,
            g2=gp.g2,
            g3=g3,
            solver={"g2": gp.g2.overall.value, "stuck": len(gp.stuck)},
            terminations=dict(ends),
        )

    # ------------------------------------------------------------------ contrasting options (issue #154)
    def _contrast(
        self,
        ctx: PlanContext,
        trains: Sequence[str],
        first: str,
        resource: str,
        base: Candidate,
        standing: Directives,
        baseline: Any,
        imposed: Sequence[Decision],
        checked: Sequence[Decision],
    ) -> Contrast:
        """The plan with ``first`` served before the others, verified, and its cost against ``base``.

        The precedence is imposed (issue #196): the trains ``base`` serves before ``first`` at the resource
        are held at their station there until ``first`` has departed plus ``opt.contrast.margin_s``.
        Promoting ``first`` instead left the timetable order wherever nothing contended, and gave a plan
        the next greedy plans could not reproduce once accepted."""
        holds = self._contrast_holds(base, trains, first, resource)
        # the other trains keep their frozen decisions: imposed, as the re-ordered queues would move them
        fixed, committed = self._frozen_of(ctx, impose=True)
        # holds only, no priority change: the contrast is the greedy plan with these holds, so later plans
        # that impose its decisions reproduce it once it is accepted
        alt = self._replan(ctx, fixed, committed, "-contrast", holds=holds)
        cand = self._greedy(ctx, alt, standing, baseline, name=f"contrast:{first}")
        return self._finish_contrast(base, cand, trains, first, resource)

    def _contrast_jobs(
        self, ctx: PlanContext, base: Candidate
    ) -> list[tuple[tuple[str, ...], str, str, dict[tuple[str, str], float]]]:
        """The contrasts of a cycle (issue #154): for its most urgent decisions, the other precedence -
        (trains, first, resource, the holds that impose it), at most ``opt.contrast.per_cycle``."""
        out: list[tuple[tuple[str, ...], str, str, dict[tuple[str, str], float]]] = []
        fixed = {(d.run_id, d.station) for d in [*ctx.frozen, *ctx.committed, *ctx.history]}
        for trains, resource in ctx.decisions:
            if len(out) >= self.contrasts:  # opt.contrast.per_cycle re-solves a cycle
                break
            order = order_of(base.decisions, trains, resource)
            stations = set(resource.split("~"))
            served = {d.run_id for d in base.decisions if d.station in stations}
            if len(order) < 2 or not set(order) <= served:  # no precedence of the plan to reverse here
                continue
            holds = self._contrast_holds(base, trains, order[-1], resource)
            if set(holds) & fixed:
                continue  # the precedence is already decided (frozen, ordered or under way)
            out.append((tuple(trains), order[-1], resource, holds))
        return out

    def _finish_contrast(
        self, base: Candidate, cand: Candidate, trains: Sequence[str], first: str, resource: str
    ) -> Contrast:
        before = order_of(base.decisions, trains, resource)
        after = order_of(cand.decisions, trains, resource)
        reversed_ = before[0] != first and after[0] == first
        cand.solver |= {"contrast": {"first": first, "resource": resource, "reversed": reversed_}}
        cost = (
            (rank_delta(cand.delta, self.rank_kpi) or 0.0) - (rank_delta(base.delta, self.rank_kpi) or 0.0)
            if cand.verified and base.verified
            else None
        )
        return Contrast(
            first=first,
            resource=resource,
            candidate=cand,
            reversed=reversed_,
            cost_min=cost,
            trains=tuple(trains),
        )

    def _contrast_holds(
        self, base: Candidate, trains: Sequence[str], first: str, resource: str
    ) -> dict[tuple[str, str], float]:
        """The holds that impose ``first`` first at ``resource`` (issue #196): each train ``base`` serves
        before it is held at its station there until ``first`` has departed plus the margin."""
        before = order_of(base.decisions, trains, resource)
        stations = set(resource.split("~"))
        deps = [d for d in base.decisions if d.station in stations]
        own = min((d.dep_s for d in deps if d.run_id == first), default=None)
        ahead = before[: before.index(first)] if first in before else []
        if own is None:
            return {}
        return {(d.run_id, d.station): own + self.contrast_margin_s for d in deps if d.run_id in ahead}

    def why_not(self, ctx: PlanContext, trains: Sequence[str], first: str, resource: str) -> Contrast:
        """FR-OPT-06: 'why not ``first`` first at ``resource``?': the re-solve with that precedence imposed,
        verified, with its cost difference against the best verified plan, or the rules that forbid it."""
        imposed, checked = self._frozen_of(ctx, impose=self.planner == "cpsat")
        standing, baseline = self._world(ctx)
        base = self._greedy(ctx, self._replan(ctx, imposed, checked), standing, baseline)
        return self._contrast(ctx, trains, first, resource, base, standing, baseline, imposed, checked)

    # ------------------------------------------------------------------ disruption options (issue #156)
    @staticmethod
    def _disrupted(ctx: PlanContext, end_s: float) -> bool:
        """An incident or a closure is in force in the plan's horizon."""
        return any(c.start_s < end_s and c.end_s > ctx.now_s for c in ctx.closures) or any(
            d.start_s < end_s and d.end_s > ctx.now_s for d in ctx.incidents
        )

    def _options(
        self,
        ctx: PlanContext,
        gp: GreedyPlan,
        standing: Directives,
        baseline: Any,
        imposed: Sequence[Decision],
        checked: Sequence[Decision],
    ) -> list[Candidate]:
        """FR-OPT-11: re-order / re-cross, and (policy-gated) short-terminate or cancel."""
        out: list[Candidate] = []
        held = sorted(gp.holds, key=lambda h: (-h.held_s, h.run_id, h.station))
        # re-order / re-cross: a train the plan holds goes first, the others wait for it and cross it
        # elsewhere; a train held by the incident itself changes nothing, so the next one is tried
        greedy_sig = self._signature(self._greedy_shape(gp))
        tried: list[str] = []
        frozen = self._frozen_ahead(ctx)  # promoting one of them would move a frozen departure (#228)
        for h in held:
            if h.run_id in tried or h.run_id in frozen or len(tried) >= self.recross_tries:
                continue
            tried.append(h.run_id)
            alt = self._replan(ctx, imposed, checked, "-recross", promote=[h.run_id])
            if self._signature(self._greedy_shape(alt)) == greedy_sig:
                continue
            cand = self._greedy(ctx, alt, standing, baseline, name="recross")
            cand.solver |= {"promoted": h.run_id, "held_min": round(h.held_s / SECONDS_PER_MIN, 1)}
            out.append(cand)
            break
        pick = self._terminable(ctx, held) if self.short_terminate else None
        if pick is not None:
            rid, station, cancel = pick
            alt = self._replan(ctx, imposed, checked, "-term", terminations={rid: station})
            name = "cancel" if cancel else "short-term"
            cand = self._greedy(ctx, alt, standing, baseline, name=name, terminations={rid: station})
            cand.cancelled = frozenset({rid}) if cancel else frozenset()
            # what A5 charges the termination: the penalty weighted by the train's class (issue #216)
            plan = self.plans.get(token(rid)) or self.plans.get(rid)
            weight = weight_of(plan.category, self.reg) if plan is not None else 1.0
            cand.penalty_min = self.terminate_penalty * weight
            out.append(cand)
        return out

    @staticmethod
    def _greedy_shape(gp: GreedyPlan) -> Candidate:
        """A greedy plan as an unjudged candidate, for its signature only."""
        return Candidate("", "", gp.decisions, gp.holds, None, None, None)  # type: ignore[arg-type]

    @staticmethod
    def _frozen_ahead(ctx: PlanContext) -> set[str]:
        """Trains with a frozen departure ahead: frozen, ordered or in the commit window (issue #228)."""
        return {f.run_id for f in ctx.frozen + ctx.history + ctx.committed if f.dep_s >= ctx.now_s}

    def _terminable(self, ctx: PlanContext, held: Sequence[Hold]) -> tuple[str, str, bool] | None:
        """The passenger train held longest (at least ``terminate_min_hold_min``) at a station it stops at:
        (run id, station, cancelled); a cancellation when that is its first station and it has not entered.
        A train with a frozen departure ahead (the commit window's too, issue #228) is not offered: ending it
        would change a frozen decision (VER-FRZ-01; issue #216)."""
        frozen = self._frozen_ahead(ctx)
        for h in held:
            p = self.plans.get(h.run_id)
            if h.held_s < self.terminate_hold_s or p is None or p.kind != "passenger" or not p.timetabled:
                continue
            if h.run_id in ctx.commit_terminations or h.run_id in frozen:
                continue
            if p.nodes[0].op == h.station:
                if p.entry_s >= ctx.now_s:
                    return h.run_id, h.station, True
            elif any(n.op == h.station and n.stop for n in p.nodes[1:-1]):
                return h.run_id, h.station, False
        return None

    def _contingent(
        self, ctx: PlanContext, imposed: Sequence[Decision], checked: Sequence[Decision]
    ) -> list[Contingent]:
        """Plans for the incidents' ETR + each ``contingent_etr_min``, each verified in its own scenario (the
        incidents last that much longer); the cycle's own plan is the one for the announced ETR."""
        uncertain = {d.incident_id for d in ctx.incidents if d.etr_s is not None and d.etr_s > ctx.now_s}
        if not uncertain:
            return []
        etr = max(d.etr_s for d in ctx.incidents if d.incident_id in uncertain)
        started = []  # their runs start together (issue #213): each is a day of its own, run from midnight
        for extra in self.contingent_s:
            longer = [
                d.model_copy(update={"duration_s": d.duration_s + extra, "etr_s": d.etr_s + extra})
                if d.incident_id in uncertain
                else d
                for d in ctx.incidents
            ]
            name = f"contingent-etr+{round(extra / SECONDS_PER_MIN)}"
            sub = replace(ctx, incidents=longer, plan_id=f"{ctx.plan_id}-{name}")
            standing, baseline_f = self._world_f(sub)
            started.append((extra, name, sub, standing, baseline_f, self._replan_f(sub, imposed, checked)))
        judged = []
        for extra, name, sub, standing, baseline_f, gp_f in started:
            gp = gp_f.result()
            g3 = self._judge_f(
                sub, f"{sub.plan_id}-{name}", gp.decisions, gp.holds, standing, baseline_f.result()
            )
            judged.append((extra, name, sub, gp, g3))
        out: list[Contingent] = []
        switch = etr
        for extra, name, sub, gp, g3 in judged:
            cand = self._greedy_candidate(sub, gp, g3.result(), name, {})
            out.append(Contingent(etr_s=etr + extra, switch_at_s=switch, candidate=cand))
            switch = etr + extra
        return out

    def _cpsat_all(
        self,
        ctx: PlanContext,
        imposed: Sequence[Decision],
        checked: Sequence[Decision],
        standing: Directives | None = None,
        baseline: Any = None,
    ) -> tuple[list[tuple[int, Candidate | None]], list[dict[str, Any]]]:
        """Every CP-SAT seed of the cycle, and the instances captured (run in a process of its own, #213).
        The warm start is the greedy plan to the end of the day (until the window's trains have left). Without
        ``baseline`` the G3 is judged against none: the planner adds its own (``sandbox.with_baseline``)."""
        hint = HINT_END_S - ctx.now_s
        full = self._replan_f(ctx, imposed, checked, "-hint", horizon_s=hint, until_gone=True).result()
        if standing is None:
            standing = self._standing(ctx)
        mine = self.captured
        self.captured = [] if mine is not None else None
        try:
            results = [
                (k, self._cpsat(ctx, full, standing, baseline, seed=k)) for k in range(self.alternatives + 1)
            ]
            return results, list(self.captured or [])
        finally:
            self.captured = mine

    def _cpsat(
        self,
        ctx: PlanContext,
        full: GreedyPlan,
        standing: Directives,
        baseline: Any,
        *,
        seed: int,
    ) -> Candidate | None:
        end_s = ctx.now_s + self.dispatcher.horizon_s
        snap = displib.snapshot_from_occupancy(full.occupancy, ctx.now_s, self.world.layout.network_version)
        try:
            instance, _ = displib.build_instance(
                self.world,
                self.day,
                ctx.now_s,
                end_s,
                snapshot=snap,
                incidents=ctx.incidents,
                entry_delays=ctx.entry_delays,
                closures=ctx.closures,  # line blocks and single-line working are in the IR (issue #153)
                exit_windows=ctx.exit_windows,  # boundary acceptance windows (issue #157)
            )
        except ValueError as e:  # the state cannot be cast into the IR: no CP-SAT plan this cycle (#170)
            LOG.warning("cpsat seed %d at %.0f s: no instance: %s", seed, ctx.now_s, e)
            return None
        doc = instance.to_displib()
        hint: dict[str, Any] | None = None
        try:
            hint = schedule_hint(instance, doc, full.occupancy)
            if not gates.g1(doc, hint, register=self.reg).passed:
                hint = None
        except Exception:  # a hint that cannot be built is no reason to skip the solve
            hint = None
        fixed, preferred, missing = self._rolling(ctx, instance, end_s)
        rolling = self.planner == "cpsat"  # every CP-SAT option keeps the frozen decisions
        primary = rolling and seed == 0  # the primary plan also keeps the previous one (stability)
        if not rolling:
            fixed, missing = [], 0
        # the hint bounds the delay objective only when it is a schedule of the constrained model
        capped = primary and hint is not None and _keeps(hint, fixed)
        budget = self.time_limit_s or ctx.time_limit_s
        result = cpsat.solve(
            doc,
            time_limit_s=budget * self.wall_cap if self.deterministic else budget,
            deterministic_time=budget * self.det_per_s if self.deterministic else None,
            workers=self.det_workers if self.deterministic else self.workers,
            hint=hint,
            seed=seed,
            fixed=fixed,
            preferred=preferred if primary else (),
            stability=self.stability if primary else (0, 0),
            delay_cap=hint["objective_value"] if capped and hint else None,
        )
        if self.captured is not None and seed == 0:
            self.captured.append(
                {
                    "plan_id": ctx.plan_id,
                    "now_s": ctx.now_s,
                    "disruption": "disruption" in ctx.triggers,
                    "doc": doc,
                    "hint": hint,
                    "time_limit_s": self.time_limit_s or ctx.time_limit_s,
                    "status": result.status,
                    "objective": result.objective,
                    "build_s": result.build_s,
                    "wall_s": result.wall_s,
                    "deterministic_time": result.deterministic_time,
                    "capped": capped,
                }
            )
        if result.wall_capped:  # the safety cap, not the deterministic limit, ended the search
            LOG.warning("cpsat seed %d at %.0f s: wall-clock cap hit, not reproducible", seed, ctx.now_s)
        if result.solution is None:
            return None
        names = [t.id for t in instance.trains]
        g1 = gates.g1(doc, result.solution, names=names, register=self.reg)
        booked = {
            (t.run_id, c.op): c.booked_dep_s
            for t in full.plan.trains  # the booked times (the warm start covers the window's trains)
            for c in t.calls
            if c.booked_dep_s is not None
        }
        decisions, holds = decisions_of(instance, result.solution, booked, ctx.now_s, end_s)
        name = "cpsat" if seed == 0 else f"cpsat-alt{seed}"
        g3 = self._judge(ctx, f"{ctx.plan_id}-{name}", decisions, holds, standing, baseline)
        return Candidate(
            name=name,
            plan_id=ctx.plan_id,
            decisions=decisions,
            holds=holds,
            g1=g1,
            g2=None,
            g3=g3,
            solver={
                "status": result.status,
                "objective": result.objective,
                "bound": result.bound,
                "wall_s": result.wall_s,
                "deterministic_time": result.deterministic_time,
                "wall_capped": result.wall_capped,
                "warm_started": hint is not None,
                "hint_objective": hint["objective_value"] if hint else None,
                "trains": result.size.get("trains"),
                "primary": primary,
                "capped": capped,
                "fixed": len(fixed),
                "fixed_outside_ir": missing,
                "stability": result.stability,
            },
        )

    def _rolling(
        self, ctx: PlanContext, instance: displib.Instance, end_s: float
    ) -> tuple[list[cpsat.Fixed], list[cpsat.Preferred], int]:
        """The rolling-horizon terms of the primary solve: frozen decisions and accepted orders are fixed
        (their end within ``opt.stability.freeze_tolerance_s`` of the decision), the previous plan's other
        decisions in the window are preferred. Returns how many frozen decisions the IR does not model."""
        ops = decision_ops(instance)
        fixed: list[cpsat.Fixed] = []
        keys: set[tuple[str, str]] = set()
        missing = 0
        for d in [*ctx.frozen, *ctx.committed]:
            if (d.run_id, d.station) in keys or not ctx.now_s <= d.dep_s < end_s:
                continue
            at = ops.get((d.run_id, d.station, d.line_no))
            if at is None:
                missing += 1
                continue
            keys.add((d.run_id, d.station))
            tol = self.freeze_tol
            fixed.append((at[0], at[1], math.floor(d.dep_s) - tol, math.ceil(d.dep_s) + tol))
        preferred: list[cpsat.Preferred] = []
        for d in ctx.previous:
            if (d.run_id, d.station) in keys or not ctx.now_s <= d.dep_s < end_s:
                continue
            at = ops.get((d.run_id, d.station, d.line_no))
            if at is not None:
                preferred.append((at[0], at[1], round(d.dep_s)))
        return fixed, preferred, missing


# --------------------------------------------------------------------------- the day's KPIs
def day_kpis(
    world: run.World,
    day: dt.date,
    *,
    closures: Sequence[Closure],
    exit_windows: Mapping[str, list[tuple[float, float]]],
    holds: Mapping[tuple[str, str], float],
    lines: Mapping[tuple[str, str], int],
    incidents: Sequence[Any] = (),
    entry_delays: Mapping[str, float] | None = None,
    arm: str = "DSS",
    events_out: list[Any] | None = None,
    terminations: Mapping[str, str] | None = None,
    sims_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """FR-KPI-05: the day under the loop's orders (the ``arm``) against BL-0 with the same disruptions.

    ``events_out`` receives the ground-truth events of that arm (for D2, issue #162); ``sims_out`` the two
    runs by arm name, ``arm`` and ``"BL-0"`` (for the what-if export, issue #172)."""
    from raildss_dss.kpi import compare_runs

    scope = f"day {day.isoformat()}"
    same = {
        "closures": closures,
        "exit_windows": exit_windows,
        "incidents": incidents,
        "entry_delays": entry_delays,
    }
    base = standing_directives(world, day, holds={}, lines={}, **same)  # type: ignore[arg-type]
    dss = standing_directives(
        world,
        day,
        holds=holds,
        lines=lines,
        terminations=terminations,
        **same,  # type: ignore[arg-type]
    )
    ran: dict[str, list[Any]] = {arm: [], "BL-0": []}
    comparison = compare_runs(
        run_arm(world, day, arm, scope, directives=dss, events_out=events_out, sim_out=ran[arm]),
        [run_arm(world, day, "BL-0", scope, directives=base, sim_out=ran["BL-0"])],
    )
    if sims_out is not None:
        sims_out.update({name: runs[0] for name, runs in ran.items()})
    return comparison
