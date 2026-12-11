"""What the loop plans with and verifies with (issue #84)."""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from raildss_hitl.executor import SECONDS_PER_DAY, SECONDS_PER_HOUR, SECONDS_PER_MIN, PlanAction
from raildss_optimiser.greedy import Decision, Hold
from raildss_params import Register
from raildss_twin.sandbox import A5_SETTLED, G3Result, Settle
from raildss_twin.sim import Closure
from raildss_verifier.gates import GateResult, StateSnapshot
from raildss_verifier.model import Report, Status

MAX_OPTIONS = 3  # FR-OPT-07: at most three verified options per decision, plus the baseline
# options are ranked by the priority-weighted delay of the window (A5's weights), the measure DSC-01 judges;
# the passenger delay stays in the KPI deltas as an explanation (issue #216)
KPI_RANK = "weighted_delay_min"
# issue #223: the window is not what A5 judges, an order's effect outlasts it; options are judged by the
# window's trains' A5 once they have left the section (opt.judge_horizon; the window's is the fallback)
RANK_KPIS = (KPI_RANK, A5_SETTLED)


def judge_horizon(register: Register) -> tuple[str, Settle | None]:
    """``opt.judge_horizon``: the KPI options are ranked and guarded by, and how far G3 runs on past the
    window to measure the settle horizon (None: not at all, the M2 behaviour)."""
    cfg = register.value("opt.judge_horizon")
    kpi = str(cfg["kpi"])
    if kpi not in RANK_KPIS:
        raise ValueError(f"opt.judge_horizon.kpi must be one of {RANK_KPIS}, not {kpi!r}")
    max_s = float(cfg["max_min"]) * SECONDS_PER_MIN
    if max_s <= 0:
        return KPI_RANK, None
    return kpi, Settle(step_s=float(cfg["step_min"]) * SECONDS_PER_MIN, max_s=max_s)


def rank_delta(delta: Mapping[str, float], kpi: str) -> float | None:
    """An option's change in ``kpi`` (negative: better); the window's when it was judged without that KPI."""
    return delta.get(kpi, delta.get(KPI_RANK))


FROZEN_RULE = "VER-FRZ-01"  # frozen decisions are unchanged
MC_HARD, MC_DEADLOCK = "G3MC:P_HARD", "G3MC:P_DEADLOCK"  # Monte Carlo G3's gate (issue #233)


class ConflictLike(Protocol):
    type: int
    trains: tuple[str, ...]
    resource: str
    time: dt.datetime
    priority: str
    near: bool

    @property
    def key(self) -> tuple[Any, ...]: ...


@dataclass
class Observed:
    """A train's call at a station as the feed reported it (seconds of the day; issue #161)."""

    arr_s: float | None = None
    dep_s: float | None = None
    line: str | None = None  # the line it was received on


@dataclass
class DssView:
    """What the DSS chain knows at one tick: ``S_t`` (as G0 sees it) and the conflicts it predicts."""

    now_s: float
    version: int  # estimator version: bumps whenever a train changes resource (a new S_t)
    snapshot: StateSnapshot
    known_trains: frozenset[str]
    conflicts: list[ConflictLike]
    state_hash: str = ""  # hash of the estimated state S_t (FR-PRED-02)
    alerts: list[dict[str, Any]] = field(default_factory=list)  # data-quality alerts new at this tick
    # trains whose position S_t no longer knows (issue #161: a material change the plans did not foresee)
    stale: frozenset[str] = frozenset()
    # the station calls reported so far, (run token, station) -> call: what the orders in force are checked
    # against (issue #161, FR-HITL-08)
    observed: Mapping[tuple[str, str], Observed] = field(default_factory=dict)


@dataclass
class PlanContext:
    now_s: float
    plan_id: str
    triggers: list[str]
    frozen: list[Decision]
    committed: list[Decision]  # accepted orders beyond the commit window
    impose: bool  # impose the frozen decisions as directives (always in a cycle, issue #228); else only check
    history: list[Decision]  # decisions that have started: fixed, as they happened
    closures: list[Closure]
    exit_windows: Mapping[str, list[tuple[float, float]]]
    commit_holds: Mapping[tuple[str, str], float]  # accepted hold orders in force
    commit_lines: Mapping[tuple[str, str], int]  # accepted line orders in force
    policy_from_s: float
    verify: bool  # build and verify the options (False: only the greedy plan that carries the rolling state)
    time_limit_s: float
    previous: list[Decision] = field(default_factory=list)  # the last plan: kept by the stability term
    incidents: list[Any] = field(default_factory=list)  # announced incidents the plan models (issue #155)
    entry_delays: dict[str, float] = field(default_factory=dict)  # known late entries: run id -> s late
    # accepted short-terminations and cancellations in force: run id -> station (issue #156)
    commit_terminations: dict[str, str] = field(default_factory=dict)
    # the decisions to contrast (issue #154): (trains, resource) of the most urgent conflicts released
    decisions: list[tuple[tuple[str, ...], str]] = field(default_factory=list)


@dataclass
class Candidate:
    """One whole-plan option, with the verdict of every gate."""

    name: str  # greedy | cpsat | cpsat-alt1 ...
    plan_id: str
    decisions: list[Decision]
    holds: list[Hold]
    g1: GateResult | None
    g2: Report | None  # the rule catalogue on the plan's own trace (greedy); CP-SAT: inside G3
    g3: G3Result
    solver: dict[str, Any] = field(default_factory=dict)
    # disruption options (issue #156): trains it short-terminates (or cancels at their first station),
    # run id -> station, each ranked with ``penalty_min`` weighted delay-minutes (opt.disruption, times the
    # train's class weight as A5 charges it)
    terminations: dict[str, str] = field(default_factory=dict)
    cancelled: frozenset[str] = frozenset()
    penalty_min: float = 0.0
    # issue #161 (FV-05): run id -> how much later than BL-0 (the day with no orders) the plan makes the train
    # leave a station in the window, worst case, min; trains no later are left out
    later_min: dict[str, float] = field(default_factory=dict)
    # issue #233: Monte Carlo G3's figures (mc_summary: p_hard, p_deadlock, the weighted delay's spread) and
    # the limits the release gate holds them to (None: not replayed)
    mc: dict[str, float] | None = None
    mc_limits: tuple[float, float] = (0.0, 1.0)  # (max P(hard violation), max P(deadlock), exclusive)

    def over_cap(self, trains: Sequence[str], cap_min: float) -> dict[str, float]:
        """The trains of ``trains`` the plan makes more than ``cap_min`` later than BL-0, and by how much."""
        return {t: v for t, v in self.later_min.items() if t in trains and v > cap_min}

    @property
    def fail_rules(self) -> list[str]:
        out = [f"G1:{f.check}" for f in self.g1.findings] if self.g1 else []
        if self.g2 is not None:
            out += [r.rule_id for r in self.g2.results if r.status in (Status.FAIL, Status.ERROR)]
        out += [v.rule_id for v in self.g3.violations]
        if self.mc is not None:  # issue #233: release only if P(hard) <= max and P(deadlock) < max
            if self.mc["p_hard"] > self.mc_limits[0]:
                out.append(MC_HARD)
            if self.mc["p_deadlock"] >= self.mc_limits[1]:
                out.append(MC_DEADLOCK)
        return sorted(set(out))

    @property
    def warn_rules(self) -> list[str]:
        out = [r.rule_id for r in self.g2.results if r.status is Status.WARN] if self.g2 else []
        if self.g3.status == "PASS_WITH_WARN":
            out.append("G3:WARN")
        return sorted(set(out))

    @property
    def verified(self) -> bool:
        return not self.fail_rules

    def frozen_violations(self) -> set[tuple[str, int]]:
        """The frozen decisions this plan changes (VER-FRZ-01, from G2 and G3): (train, its frozen departure
        rounded to the second), as the rule reports them (the violation's time is the frozen departure)."""
        out = {
            (v.trains[0], round(v.time_s))
            for r in (self.g2.results if self.g2 else [])
            if r.rule_id == FROZEN_RULE
            for v in r.violations
            if v.trains
        }
        out |= {
            (v.trains[0], round(v.time_s))
            for v in self.g3.violations
            if v.rule_id == FROZEN_RULE and v.trains
        }
        return out

    @property
    def delta(self) -> dict[str, float]:
        out = {k: float(v) for k, v in self.g3.kpis["delta"].items()}
        if self.terminations:  # a short-termination or cancellation costs its penalty (FR-OPT-11)
            for kpi in RANK_KPIS:  # whichever the options are ranked by (issue #223)
                if kpi in out or kpi == KPI_RANK:
                    out[kpi] = out.get(kpi, 0.0) + self.penalty_min * len(self.terminations)
        return out

    def actions_for(self, trains: Sequence[str], resource: str) -> list[PlanAction]:
        """The orders this plan gives for one conflict: holds of its trains at the resource's stations,
        and for a station conflict the line each train is received on; a short-termination or cancellation of
        one of its trains comes first."""
        ends = [
            PlanAction(kind="cancel" if r in self.cancelled else "short_terminate", run_id=r, station=s)
            for r, s in sorted(self.terminations.items())
            if r in trains
        ]
        return ends + [
            a
            for a in actions_for(self.decisions, self.holds, trains, resource)
            if a.run_id not in self.terminations
        ]


@dataclass(frozen=True)
class PlanWindow:
    """The decision "adopt the accepted plan's decisions in the freeze window" (issue #222, M3-01): released
    beside the conflicts' decisions, recorded and replayed like one (``type``, ``trains``, ``resource``)."""

    trains: tuple[str, ...]
    from_s: float
    to_s: float
    exclude: tuple[tuple[str, str], ...] = ()  # (train, station) the cycle's other options already command
    # issue #225: the trains of the cycle's decisions ordered, whose plan decisions are carried on to
    # ``decided_to_s``: when they meet again further along the line, they are sequenced already
    decided: tuple[str, ...] = ()
    decided_to_s: float | None = None
    type: str = "plan_window"

    @property
    def resource(self) -> str:
        return f"window {round(self.from_s)}-{round(self.to_s)}"

    def record(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "from_s": self.from_s,
            "to_s": self.to_s,
            "exclude": [list(x) for x in self.exclude],
        }
        if self.decided and self.decided_to_s is not None:
            out |= {"decided": list(self.decided), "decided_to_s": self.decided_to_s}
        return out

    @classmethod
    def of_record(cls, w: Mapping[str, Any]) -> PlanWindow:
        """The window of a recommendation record (its trains are not needed to replay it)."""
        return cls(
            (),
            float(w["from_s"]),
            float(w["to_s"]),
            tuple((str(x[0]), str(x[1])) for x in w["exclude"]),
            tuple(str(t) for t in w.get("decided", ())),
            None if w.get("decided_to_s") is None else float(w["decided_to_s"]),
        )


def plan_window_actions(
    decisions: Sequence[Decision], holds: Sequence[Hold], ended: Iterable[str], window: PlanWindow
) -> list[PlanAction]:
    """The orders of a plan window (issues #222, #225): the plan's decisions in the freeze window for every
    train, then, for the trains of the cycle's decisions, their decisions on to ``decided_to_s``; in time
    order. The loop, the DSC-12 replay and the settle horizon's run (#223) all derive them here."""
    gone = list(ended)
    out = window_actions(decisions, holds, gone, window.from_s, window.to_s, window.exclude)
    if window.decided and window.decided_to_s is not None and window.decided_to_s > window.to_s:
        mine = set(window.decided)
        out += [
            a
            for a in window_actions(decisions, holds, gone, window.to_s, window.decided_to_s, window.exclude)
            if a.run_id in mine
        ]
    return out


def window_actions(
    decisions: Sequence[Decision],
    holds: Sequence[Hold],
    ended: Iterable[str],
    from_s: float,
    to_s: float,
    exclude: Iterable[tuple[str, str]] = (),
) -> list[PlanAction]:
    """The orders that carry a plan's decisions in ``[from_s, to_s)`` (issue #222): its holds there and the
    line each train is received on at each station it leaves there, for every train the plan sequences but
    those it ends and the (train, station) in ``exclude``; in time order (also used to replay the record)."""
    gone, skip = set(ended), set(exclude)
    timed: list[tuple[float, PlanAction]] = [
        (h.until_s, PlanAction(kind="hold_until", run_id=h.run_id, station=h.station, until_s=h.until_s))
        for h in holds
        if from_s <= h.until_s < to_s and h.run_id not in gone and (h.run_id, h.station) not in skip
    ]
    timed += [
        (d.dep_s, PlanAction(kind="receive_on_line", run_id=d.run_id, station=d.station, line_no=d.line_no))
        for d in decisions
        if from_s <= d.dep_s < to_s and d.run_id not in gone and (d.run_id, d.station) not in skip
    ]
    timed.sort(key=lambda x: (x[0], x[1].run_id, x[1].station, x[1].kind))
    return [a for _, a in timed]


def order_of(decisions: Sequence[Decision], trains: Sequence[str], resource: str) -> list[str]:
    """The trains of a decision in the order a plan serves them at ``resource`` (issue #154): by their
    departure from the resource's stations; a train with none there comes last."""
    stations = set(resource.split("~"))
    dep: dict[str, float] = {}
    for d in decisions:
        if d.run_id in trains and d.station in stations:
            dep[d.run_id] = min(dep.get(d.run_id, math.inf), d.dep_s)
    return sorted(trains, key=lambda t: (dep.get(t, math.inf), t))


def actions_for(
    decisions: Sequence[Decision], holds: Sequence[Hold], trains: Sequence[str], resource: str
) -> list[PlanAction]:
    """The orders a plan gives for one conflict (also used to replay a recommendation from its record)."""
    stations = set(resource.split("~"))
    out = [
        PlanAction(kind="hold_until", run_id=h.run_id, station=h.station, until_s=h.until_s)
        for h in holds
        if h.run_id in trains and h.station in stations
    ]
    if "~" not in resource:
        out += [
            PlanAction(kind="receive_on_line", run_id=d.run_id, station=d.station, line_no=d.line_no)
            for d in decisions
            if d.run_id in trains and d.station == resource
        ]
    return out


@dataclass
class Contrast:
    """'Why not X' (issue #154, FR-OPT-06): the plan with ``first`` served before the other trains of a
    decision at ``resource``, verified, and its cost against the best verified plan of the cycle."""

    first: str
    resource: str
    candidate: Candidate
    reversed: bool  # the precedence at the resource is the other way round from the best plan's
    cost_min: float | None  # its KPI_RANK delta minus the best plan's (positive: it costs more)
    trains: tuple[str, ...] = ()  # the decision's trains (issue #196: two decisions can share a resource)

    @property
    def verified(self) -> bool:
        return self.candidate.verified

    def answer(self) -> str:
        if not self.verified:
            rules = ", ".join(self.candidate.fail_rules)
            return f"{self.first} first at {self.resource}: not possible ({rules})"
        if not self.reversed:
            return f"{self.first} first at {self.resource}: the plan keeps the same order"
        if self.cost_min is None:  # the plan it is set against is not verified: no cost to quote (#170)
            return f"{self.first} first at {self.resource}: verified (the plan it reverses is not)"
        return f"{self.first} first at {self.resource}: verified, {self.cost_min:+.1f} weighted delay-min"


@dataclass
class Contingent:
    """FR-OPT-11: the plan for one ETR scenario of the incidents whose restoration time is uncertain, and
    its switch rule: if they are not restored by ``switch_at_s`` (the decision time), switch to this plan."""

    etr_s: float  # the restoration time this plan assumes
    switch_at_s: float
    candidate: Candidate

    def rule(self) -> str:
        return (
            f"if not restored by {_hhmm(self.switch_at_s)}, switch to the plan for ETR {_hhmm(self.etr_s)}"
            f" ({self.candidate.name}, {'verified' if self.candidate.verified else 'not verified'})"
        )


def _hhmm(s: float) -> str:
    t = int(s) % SECONDS_PER_DAY
    return f"{t // SECONDS_PER_HOUR:02d}:{t % SECONDS_PER_HOUR // SECONDS_PER_MIN:02d}"


@dataclass
class PlanSet:
    decisions: list[Decision]  # the rolling plan (greedy): what the next plan freezes
    candidates: list[Candidate] = field(default_factory=list)
    baseline: dict[str, float] = field(default_factory=dict)  # BL-0 window KPIs: the baseline option
    runtime_s: float = 0.0
    notes: list[str] = field(default_factory=list)
    planner: str = "greedy"  # which plan carries the rolling state: greedy | cpsat (issue #152)
    churn: int | None = None  # decisions of the previous plan changed by this one (opt.stability.churn_s)
    contingent: list[Contingent] = field(default_factory=list)  # ETR scenarios (issue #156)
    contrasts: list[Contrast] = field(default_factory=list)  # the other precedence of decisions (#154)
    first_plan_s: float | None = None  # wall time to the first verified option (DSC-06)


class Dss(Protocol):
    def advance(self, now_s: float) -> DssView: ...

    def commit(
        self,
        holds: Mapping[tuple[str, str], float],
        lines: Mapping[tuple[str, str], int],
        terminations: Mapping[str, str] | None = None,
    ) -> None:
        """Accepted orders change the world the feed observes from now on."""


class Planner(Protocol):
    def plan(self, ctx: PlanContext) -> PlanSet: ...
