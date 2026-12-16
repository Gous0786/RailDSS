"""The rolling decision loop (spec DS-9, FR-OPT-07, FR-VER-07; OD-25; issue #84).

On every tick of a (simulated) clock the loop advances the DSS chain (ingestion, state, prediction,
conflict detection) and looks for trigger events. When a re-plan is due (a trigger, or
``opt.replan_max_interval_min`` since the last plan) it plans, verifies and releases:

1. **Plan.** The planner builds the greedy plan and, when there is something to release, the warm-started
   CP-SAT options. Decisions inside the freeze window and orders already issued are frozen.
2. **Verify.** G0 (state sanity) before planning and again before execution, G1 (solver feasibility), G2
   (rule catalogue) and G3 (sandbox replay). Only an option with no FAIL is released (FR-VER-07).
3. **Release.** For each detected conflict at most :data:`~raildss_orchestrator.model.MAX_OPTIONS`
   verified options, ranked by KPI delta against the baseline (BL-0), enter the HITL lifecycle as PRESENTED
   recommendations; the baseline travels with them as the reference. A newer option for the same decision
   supersedes the open one; one not acted on by ``valid_until`` expires (FR-HITL-07).
4. **Execute.** A controller accepts; in headless evaluation runs the best option is accepted automatically
   (``auto_accept``, evaluation mode only). The executor re-verifies (G0 before execution), issues the control
   orders and the station masters acknowledge or decline them in time (``hitl.sm_ack_latency_s``).
5. **Follow up** (FR-HITL-08, issue #161). Each executing recommendation is checked against the station calls
   the feed reports: COMPLETED once every order was executed as issued (the line ordered, not before the
   hold, within ``hitl.divergence_eta_tolerance_min`` of the plan), DIVERGED as soon as one was not. A
   material change the plans did not foresee (a disruption announced, a train of an order in force lost)
   diverges every plan in force; a train that moves on as planned is not one.

Triggers (``opt.replan_triggers``): ``new_conflict``, ``disruption`` (a closure is announced),
``controller_action`` (an option is accepted or rejected), ``order_decline``.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from pydantic import BaseModel, Field

from raildss_audit.chain import pseudonym
from raildss_dss import d2_causes
from raildss_dss.alert_manager import ManagedAlertLog
from raildss_dss.conflict_kpi import ConflictLog
from raildss_hitl.executor import Executor, Option, PlanAction, ReplanRecord, Verdict
from raildss_hitl.lifecycle import AUTHORITY, COMMITTED, OPEN, Lifecycle, Status
from raildss_optimiser.greedy import Decision
from raildss_params import Register
from raildss_twin.sim import Closure, token
from raildss_verifier import gates

from .auditing import EVALUATION_POLICY, AuditRecorder
from .cadence import Cadence
from .model import (
    MAX_OPTIONS,
    Candidate,
    Contrast,
    Dss,
    DssView,
    PlanContext,
    Planner,
    PlanSet,
    PlanWindow,
    judge_horizon,
    order_of,
    plan_window_actions,
    rank_delta,
)

SECONDS_PER_MIN = 60
OPEN_CONFLICT_PRIORITIES = ("P1", "P2", "P3")  # P4 is informational
END_KINDS = ("short_terminate", "cancel")  # orders that end a train's run (issue #156)
EXECUTED = "executed as issued"  # the follow-up of an order that went as ordered (issue #161)


@dataclass(frozen=True)
class Disruption:
    """A closure the DSS learns about at ``announced_s`` (it starts at ``closure.start_s``)."""

    closure: Closure
    announced_s: float


class OptionRecord(BaseModel):
    rec_id: str
    context: str
    rank: int
    candidate: str
    actions: list[str]
    kpi_delta: dict[str, float]
    status: str
    warn: list[str] = Field(default_factory=list)
    # issue #161 (FV-05): trains of the decision it makes more than opt.per_train_later_cap_min later than
    # BL-0 (min), and why it is still offered
    later_min: dict[str, float] = Field(default_factory=dict)
    reason: str | None = None


class CandidateRecord(BaseModel):
    name: str
    verified: bool
    fail: list[str]
    warn: list[str]
    g3: str
    kpi_delta: dict[str, float]
    solver: dict[str, Any] = Field(default_factory=dict)
    decisions: int = 0  # the plan's decisions (departures and lines of the trains it sequences; issue #221)
    mc: dict[str, float] | None = None  # Monte Carlo G3 (issue #233): p_hard, p_deadlock, the delay's spread


class ContingentRecord(BaseModel):
    """A contingent plan for one ETR scenario and its switch rule (FR-OPT-11, issue #156)."""

    name: str
    etr_s: float
    switch_at_s: float
    verified: bool
    fail: list[str]
    kpi_delta: dict[str, float]
    rule: str


class DecisionRecord(BaseModel):
    """The options released for one decision (issue #154): how many, and how many different trains the
    verified plans that give it orders serve first at its resource (precedences; issue #196: the orders
    already in force count, as they are the standing alternative)."""

    trains: list[str]
    resource: str
    options: int
    precedences: int


class ContrastRecord(BaseModel):
    """'Why not X' for a decision of the cycle (issue #154): the other precedence, re-solved and verified."""

    first: str
    resource: str
    verified: bool
    reversed: bool
    cost_min: float | None
    fail: list[str]
    answer: str
    trains: list[str] = Field(default_factory=list)  # the decision's trains


class CycleRecord(BaseModel):
    cycle: int
    now_s: float
    triggers: list[str]
    plan_id: str
    conflicts: int
    blocked_by_g0: int
    candidates: list[CandidateRecord]
    baseline: dict[str, float]
    released: list[OptionRecord]
    notes: list[str] = Field(default_factory=list)
    expired: list[str] = Field(default_factory=list)
    wall_s: float
    planner: str = "greedy"  # the plan that carried the rolling state (issue #152)
    churn: int | None = None  # decisions of the previous plan this one changed
    first_plan_s: float | None = None  # wall time to the first verified option (DSC-06, issue #156)
    mc_s: float | None = None  # wall time of Monte Carlo G3 on the options to be released (issue #233)
    decisions: list[DecisionRecord] = Field(default_factory=list)  # options per decision (issue #154)
    contrasts: list[ContrastRecord] = Field(default_factory=list)  # the other precedence (issue #154)
    contingent: list[ContingentRecord] = Field(default_factory=list)  # ETR scenarios (issue #156)

    @property
    def first_released_s(self) -> float | None:
        """The wall time to the first option that can be released: the first verified option, plus Monte
        Carlo G3 on the options to be released when it ran (issue #233, DSC-19)."""
        first, mc = self.first_plan_s, self.mc_s
        return round(first + mc, 2) if first is not None and mc is not None else first


class RunSummary(BaseModel):
    from_s: float
    to_s: float
    ticks: int
    cycles: list[CycleRecord]
    replan_starts_s: list[float]
    max_replan_gap_s: float
    released: int
    accepted: int
    expired: int
    superseded: int
    orders: int
    declined: int
    alerts: list[str]
    replans: list[dict[str, Any]]
    statuses: dict[str, int]
    max_options_per_decision: int
    # issue #161: how each executing recommendation ended (executed as issued, or what went otherwise) and the
    # material state changes that diverged every plan in force
    follow_up: dict[str, str] = Field(default_factory=dict)
    material_changes: int = 0
    # FV-05: run id -> why an accepted option made it more than the cap later than BL-0
    later_reasons: dict[str, str] = Field(default_factory=dict)
    later_cap_min: float = 0.0


@dataclass(frozen=True)
class InForce:
    """An order in force (issued or acknowledged, not declined or withdrawn) and what it commits the world
    to: a hold, a line or the end of a train's run (issue #221: which cycle's orders reach the ground
    truth)."""

    order_id: str
    rec_id: str
    issued_s: float
    run_id: str
    station: str
    hold_until_s: float | None = None
    line_no: int | None = None
    ends: bool = False  # short-terminated or cancelled at ``station``


def commitments_of(
    orders: Sequence[InForce],
) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], int], dict[str, str]]:
    """Holds, lines and ends of a set of orders in force, a later order replacing an earlier one at the same
    train and station: what the ground truth runs under."""
    holds: dict[tuple[str, str], float] = {}
    lines: dict[tuple[str, str], int] = {}
    ends: dict[str, str] = {}
    for o in orders:
        if o.ends:
            ends[o.run_id] = o.station
        elif o.hold_until_s is not None:
            holds[(o.run_id, o.station)] = o.hold_until_s
        elif o.line_no is not None:
            lines[(o.run_id, o.station)] = o.line_no
    return holds, lines, ends


@dataclass
class _Entry:
    """What an option was built on, for the pre-execution check and the order bookkeeping."""

    candidate: Candidate
    trains: tuple[str, ...]
    version: int
    closures: list[str]
    network_version: str


@dataclass
class Orchestrator:
    register: Register
    dss: Dss
    planner: Planner
    disruptions: tuple[Disruption, ...] = ()
    exit_windows: Mapping[str, list[tuple[float, float]]] = field(default_factory=dict)
    auto_accept: bool = True  # headless evaluation: the controller accepts the best option
    decline: Callable[[dict[str, Any]], bool] | None = None  # a station master declines this order
    max_conflicts: int = 6  # conflicts released per cycle, most urgent first
    audit: AuditRecorder | None = None  # the tamper-evident trail (FR-AUD-01)
    # incidents the plans model once announced (injector disruptions: TSR, loop out of use, signal failure)
    # and known late entries (run id -> seconds late), issue #155
    incidents: tuple[tuple[Any, float], ...] = ()
    entry_delays: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.cadence = Cadence(self.register)
        self.lc = Lifecycle()
        self.now_s = 0.0
        ack = self.register.value("hitl.sm_ack_latency_s")
        self.ack_latency_s = (float(ack["min"]) + float(ack["max"])) / 2
        self.executor = Executor(
            self.lc,
            self._publish,
            self._verify,
            self._replan,
            lambda: self.now_s,
            validity_s=self.cadence.max_interval_s,
        )
        self.cycles: list[CycleRecord] = []
        origin = getattr(self.dss, "origin", None)  # the DS-5 log needs the scenario clock
        self.conflict_log = ConflictLog(origin) if origin is not None else None
        # D2 (issue #224): where the loop loses the conflicts that occur; rec id -> the conflict it answers
        self.funnel = d2_causes.Funnel(d2_causes.required_lead_s(self.register))
        self._rec_keys: dict[str, tuple[Any, ...]] = {}
        self.alert_log = ManagedAlertLog(
            self.register
        )  # H1, H2 of what the alert manager shows (DSC-09, DS-14)
        self.published: list[tuple[str, dict[str, Any]]] = []
        self._entries: dict[str, _Entry] = {}  # option id -> what it was built on
        self._alternatives: dict[str, list[Option]] = {}  # rec id -> verified options of the same decision
        self._decisions: dict[str, Decision] = {}  # order id -> the decision it fixes
        self._acks: list[tuple[float, str]] = []
        self._events: set[str] = set()
        self._seen: set[tuple[Any, ...]] = set()
        self._announced: set[int] = set()
        self._announced_incidents: set[int] = set()
        self._revised_incidents: set[int] = set()  # cleared or past their announced ETR (issue #156)
        self._reopen = False  # an incident became known or changed: re-open the commit window (#156)
        self._withdrawn: set[str] = set()  # order ids withdrawn by a re-opened commit window
        # (train, station) of frozen decisions the world has overtaken: every plan of the last cycle changed
        # them (VER-FRZ-01), so they are no longer frozen and their orders are withdrawn (issue #216)
        self._overtaken: set[tuple[str, str]] = set()
        self._ends: dict[str, tuple[str, str]] = {}  # order id -> (run id, station): short-term., cancel
        self._last_plan: list[Decision] = []
        self._view: DssView | None = None
        self._version: int | None = None
        # follow-up of the orders (issue #161): rec id -> how it ended (executed as issued, or why not)
        self.follow_up: dict[str, str] = {}
        self.material_changes = 0
        # FV-05 (issue #161): an option making a train of its decision more than this later than BL-0 is
        # ranked after the ones that do not; offered anyway, it carries the reason
        self.cap_min = float(self.register.value("opt.per_train_later_cap_min"))
        plan_orders = self.register.value("opt.plan_orders")
        self.plan_orders_max = int(plan_orders["max_orders"])  # issue #222
        self.decided_lookahead_s = float(plan_orders["decided_lookahead_min"]) * SECONDS_PER_MIN  # #225
        self.min_gain_min = float(self.register.value("opt.release_min_gain_min"))
        mc_cfg = self.register.value("ver.mc_g3")  # issue #233
        self.mc_tier = str(mc_cfg["tier"])
        self.mc_limits = (float(mc_cfg["max_p_hard"]), float(mc_cfg["max_p_deadlock"]))
        self._mc_s: float | None = None  # this cycle's Monte Carlo G3 wall time
        # issue #223: options are ranked by the window's trains' A5 once they have left, or by the window's
        self.rank_kpi, _ = judge_horizon(self.register)
        self.later_reasons: dict[str, str] = {}
        self._known = 0  # disruptions and incidents known so far (a new one is a material change)
        self._tolerance_s = order_tolerance_s(self.register)
        self._resolution_s = float(self.register.value("obs.station_event_resolution_s"))
        self._ids = 0
        self._cycle_expired: list[str] = []
        self.ticks = 0
        self.max_options = 0
        self._run_id = ""
        self._presented_s: dict[str, float] = {}
        self._executor_alerts = 0
        self._rec_trains: dict[str, tuple[str, ...]] = {}
        self._audited: set[tuple[Any, ...]] = set()
        self._last_ctx: PlanContext | None = None
        # until then the plan in force holds orders of an option the planner does not reproduce (a contrasting
        # option, issue #196): its frozen decisions are imposed
        self._foreign_until_s = -math.inf
        self._foreign: set[str] = set()  # order ids of such options
        self._decision_records: list[DecisionRecord] = []
        # a controller's modified options (issue #300): option id -> the departures its holds order
        self._held: dict[str, dict[tuple[str, str], float]] = {}

    # ------------------------------------------------------------------ the loop
    def run(self, from_s: float, to_s: float, tick_s: float = 60.0) -> RunSummary:
        self._warm(from_s)
        t = from_s
        while t <= to_s:
            self.tick(t)
            t += tick_s
        return self.summary(from_s, to_s)

    def tick(self, now_s: float) -> CycleRecord | None:
        self.now_s = now_s
        self.ticks += 1
        self.lc.advance(now_s)
        self._answer_acks()
        view = self.dss.advance(now_s)
        self._view = view
        if self.conflict_log is not None:
            self.conflict_log.record(now_s, view.conflicts)
            for c in view.conflicts:
                self.funnel.seen(c.key, self._lead_s(c))
        self.alert_log.record(now_s, view.conflicts, view.alerts, self._covered_trains())
        self._audit_view(view)
        events = self._detect_triggers(view)
        if self._material(view):
            self.material_changes += 1
            self.executor.state_changed()  # a change the plans in force did not foresee: they diverge
        self._version = view.version
        self._follow_up(view)
        self._cycle_expired += [str(r) for r in self.lc.expire_due()]
        if not self.cadence.due(now_s, events):
            self._audit_sweep()
            return None
        handled = set(events)  # what this cycle answers; events its own actions raise wait for the next one
        record = self._cycle(view, self.cadence.fired(events))
        self._events -= handled
        self._audit_sweep()
        return record

    def _covered_trains(self) -> set[str]:
        """The trains under a released recommendation in force: their conflicts are answered by its card."""
        out: set[str] = set()
        for rec_id, rec in self.lc.recs.items():
            if rec.status in OPEN or rec.status in COMMITTED:
                option = self.executor.options.get(str(rec_id))
                if option is not None:
                    out |= {a.run_id for a in option.actions}
        return out

    def _warm(self, now_s: float) -> None:
        """Let the planner make its twin templates before the first cycle (issue #213), with what is known
        then: a planner that runs all day has them already. Not part of any cycle's latency."""
        warm = getattr(self.planner, "warm", None)
        if warm is None:
            return
        self.now_s = now_s
        warm(
            PlanContext(
                now_s=now_s,
                plan_id="warm",
                triggers=[],
                frozen=[],
                committed=[],
                impose=bool(self._known_closures() or self.exit_windows),
                history=[],
                closures=self._known_closures(),
                exit_windows=self.exit_windows,
                commit_holds={},
                commit_lines={},
                policy_from_s=now_s,
                verify=True,
                time_limit_s=0.0,
                incidents=self._known_incidents(),
                entry_delays=dict(self.entry_delays),
            )
        )

    # ------------------------------------------------------------------ triggers
    def _detect_triggers(self, view: DssView) -> set[str]:
        events = set(self._events)
        for c in view.conflicts:
            if c.priority in OPEN_CONFLICT_PRIORITIES and c.key not in self._seen:
                self._seen.add(c.key)
                events.add("new_conflict")
        for i, d in enumerate(self.disruptions):
            if i not in self._announced and d.announced_s <= self.now_s:
                self._announced.add(i)
                events.add("disruption")
        for i, (d, announced) in enumerate(self.incidents):
            if i not in self._announced_incidents and announced <= self.now_s:
                self._announced_incidents.add(i)
                events.add("disruption")
                self._reopen = True
            if i not in self._revised_incidents and announced <= self.now_s and _revealed(d, self.now_s):
                self._revised_incidents.add(i)
                if d.etr_s is not None:  # what the plans assumed changes: the end is known (issue #156)
                    events.add("disruption")
                    self._reopen = True
        self._events = events
        return events

    # ------------------------------------------------------------------ follow-up of the orders (#161)
    def _material(self, view: DssView) -> bool:
        """A material state change for the plans in force: a disruption or incident becomes known (or its end
        changes), or a train they give orders to is lost (stale). A train moving on as planned is not one: a
        new ``S_t`` is what the plans predicted, and the follow-up checks them against it."""
        known = len(self._announced) + len(self._announced_incidents) + len(self._revised_incidents)
        news, self._known = known > self._known, known
        ordered = {
            token(self.executor.orders[oid].action.run_id)
            for rec_id, oids in self.executor.current.items()
            if rec_id in self.lc.recs and self.lc.recs[rec_id].status in AUTHORITY
            for oid in oids
        }
        return news or bool(ordered & {token(r) for r in view.stale})

    def _follow_up(self, view: DssView) -> None:
        """Complete or diverge each executing recommendation by what the feed reports (FR-HITL-08)."""
        for rec_id, oids in self.executor.current.items():
            rec = self.lc.recs.get(rec_id)
            if rec is None or rec.status is not Status.EXECUTING:
                continue
            outcomes = [self._executed(oid, view) for oid in oids]
            wrong = next((o for o in outcomes if o is not None and o != EXECUTED), None)
            if wrong is not None:
                self.lc.diverged(rec_id)
                self.follow_up[rec_id] = wrong
            elif all(o == EXECUTED for o in outcomes):
                self.lc.completed(rec_id)
                self.follow_up[rec_id] = EXECUTED
                if rec_id in self._rec_keys:
                    self.funnel.executed(self._rec_keys[rec_id], self.now_s)

    def _executed(self, order_id: str, view: DssView) -> str | None:
        """How an order was executed: :data:`EXECUTED`, what went otherwise, or None while not yet seen."""
        a = self.executor.orders[order_id].action
        if order_id in self._withdrawn:
            return "withdrawn (an incident re-opened the commit window)"
        if a.kind == "cancel":  # nothing to observe: the train does not enter
            return EXECUTED
        call = view.observed.get((token(a.run_id), a.station))
        if a.kind == "short_terminate":
            if call is None or call.arr_s is None:
                return None
            if call.dep_s is not None:
                return f"{a.run_id} left {a.station} after its short-termination"
            return EXECUTED
        if call is None or call.dep_s is None:
            return None
        if a.kind == "hold_until" and a.until_s is not None and call.dep_s < a.until_s - self._resolution_s:
            early = (a.until_s - call.dep_s) / SECONDS_PER_MIN
            return f"{a.run_id} left {a.station} {early:.0f} min before its hold"
        if a.kind == "receive_on_line" and call.line is not None and call.line != str(a.line_no):
            return f"{a.run_id} was received at {a.station} on line {call.line}, not {a.line_no}"
        planned = self._decisions.get(order_id)
        if planned is not None and abs(call.dep_s - planned.dep_s) > self._tolerance_s + self._resolution_s:
            off = (call.dep_s - planned.dep_s) / SECONDS_PER_MIN
            return f"{a.run_id} left {a.station} {off:+.0f} min from the plan"
        return EXECUTED

    def _known_closures(self) -> list[Closure]:
        return [d.closure for d in self.disruptions if d.announced_s <= self.now_s]

    def _reopen_window(self) -> int:
        """An incident became known or its end changed (issue #156): the decisions of the last plan and the
        orders not yet executed were made without it (a train due to leave into a dead OHE zone cannot), so
        they are withdrawn and re-planned; the cycle's options give the new orders. Returns how many orders
        were withdrawn."""
        self.cadence.release(self.now_s)
        out = 0
        for oid, d in list(self._decisions.items()):
            if d.dep_s >= self.now_s and self._in_force(oid):
                self._withdrawn.add(oid)
                out += 1
        if out:
            self._commit()
        return out

    def _known_incidents(self) -> list[Any]:
        """The announced incidents as the controller knows them (issue #156): until it clears or its
        announced ETR passes (the injector then announces the real end), an incident is planned to end at
        its ETR, which stays uncertain (the planner's contingent plans); then at its real end."""
        out = []
        for d, announced in self.incidents:
            if announced > self.now_s:
                continue
            if d.etr_s is not None and not _revealed(d, self.now_s):
                d = d.model_copy(update={"duration_s": max(0.0, d.etr_s - d.start_s)})
            out.append(d)
        return out

    # ------------------------------------------------------------------ one cycle
    def _cycle(self, view: DssView, triggers: list[str]) -> CycleRecord:
        t0 = time.perf_counter()
        now = self.now_s
        closures = self._known_closures()
        targets, blocked = self._releasable(view)
        reopen, self._reopen = self._reopen, False
        withdrawn = self._reopen_window() if reopen else 0
        overtaken, self._overtaken = self._overtaken, set()
        released_frozen = self._release_overtaken(overtaken)
        frozen = self.cadence.freeze([] if reopen else self._last_plan, now)
        holds, lines = self.commitments()
        horizon = now + self.cadence.freeze_s
        ahead = [d for oid, d in self._decisions.items() if d.dep_s >= now and self._in_force(oid)]
        # an order of a contrasting option is imposed whenever it is (the planner does not reproduce it)
        foreign = {(d.run_id, d.station) for oid, d in self._decisions.items() if oid in self._foreign}
        frozen += [d for d in ahead if d.dep_s < horizon or (d.run_id, d.station) in foreign]
        # one decision per train and station: an accepted order overrides the last plan's (issue #152; with
        # a planner that does not reproduce its own earlier decisions the two can differ)
        frozen = [
            d
            for d in {(d.run_id, d.station): d for d in frozen}.values()
            if (d.run_id, d.station) not in overtaken
        ]
        committed = [d for d in ahead if d.dep_s >= horizon and (d.run_id, d.station) not in foreign]
        past = {(d.run_id, d.station): d for d in self.cadence.history()}
        past |= {
            (d.run_id, d.station): d
            for oid, d in self._decisions.items()
            if d.dep_s < now and self._in_force(oid)
        }
        past = {k: d for k, d in past.items() if k not in overtaken}
        disruption = "disruption" in triggers or bool(closures)
        limits = self.register.value("opt.time_limit_s")
        ctx = PlanContext(
            now_s=now,
            plan_id=f"plan-{len(self.cycles)}",
            triggers=triggers,
            frozen=frozen,
            committed=committed,
            # the frozen decisions are always imposed (issue #228). The greedy plan does not reproduce them by
            # itself once the world differs from the plan they came from (an incident, a closed exit, an
            # accepted contrasting option #196, a short-termination freeing a line): 59 of 591 candidate plans
            # of a library v1 run failed VER-FRZ-01, a frozen train leaving earlier or on another line. A hold
            # no longer sends a queued train to the back of its queue (#127): it joins the queue
            # ``twin.sim.hold_stand_s`` before the hold (#137)
            impose=True,
            history=list(past.values()),
            closures=closures,
            exit_windows=self.exit_windows,
            commit_holds=holds,
            commit_lines=lines,
            policy_from_s=self.cadence.first_plan_s if self.cadence.first_plan_s is not None else now,
            verify=bool(targets),
            time_limit_s=float(limits["disruption" if disruption else "routine"]),
            previous=list(self._last_plan),
            incidents=self._known_incidents(),
            entry_delays=dict(self.entry_delays),
            commit_terminations=self.terminations(),
            decisions=[(tuple(c.trains), c.resource) for c in targets],
        )
        self._last_ctx = ctx
        planned = self.planner.plan(ctx)
        if withdrawn:
            planned.notes.append(f"incident: commit window re-opened, {withdrawn} orders withdrawn")
        if overtaken:
            planned.notes.append(
                f"frozen: {len(overtaken)} decisions overtaken by the world re-planned, "
                f"{released_frozen} orders withdrawn"
            )
        self._overtaken = self._unkeepable(planned, ctx)
        if self.audit is not None:
            self._run_id = self.audit.plan_run(ctx, view, planned.candidates)
        self.cadence.mark(now)
        self._last_plan = planned.decisions
        self._mc_s = None
        released = self._release(targets, planned, view, closures) if targets else []
        record = CycleRecord(
            cycle=len(self.cycles),
            now_s=now,
            triggers=triggers,
            plan_id=ctx.plan_id,
            conflicts=len(view.conflicts),
            blocked_by_g0=blocked,
            candidates=[
                CandidateRecord(
                    name=c.name,
                    verified=c.verified,
                    fail=c.fail_rules,
                    warn=c.warn_rules,
                    g3=c.g3.status,
                    kpi_delta=c.delta,
                    solver=c.solver,
                    decisions=len(c.decisions),
                    mc=c.mc,
                )
                for c in planned.candidates
            ],
            baseline=planned.baseline,
            released=released,
            notes=planned.notes,
            expired=self._cycle_expired,
            wall_s=round(time.perf_counter() - t0, 2),
            planner=planned.planner,
            churn=planned.churn,
            first_plan_s=planned.first_plan_s,
            mc_s=self._mc_s,
            decisions=self._decision_records,
            contrasts=[
                ContrastRecord(
                    first=c.first,
                    resource=c.resource,
                    verified=c.verified,
                    reversed=c.reversed,
                    cost_min=c.cost_min,
                    fail=c.candidate.fail_rules,
                    answer=c.answer(),
                    trains=list(c.trains),
                )
                for c in planned.contrasts
            ],
            contingent=[
                ContingentRecord(
                    name=c.candidate.name,
                    etr_s=c.etr_s,
                    switch_at_s=c.switch_at_s,
                    verified=c.candidate.verified,
                    fail=c.candidate.fail_rules,
                    kpi_delta=c.candidate.delta,
                    rule=c.rule(),
                )
                for c in planned.contingent
            ],
        )
        self._cycle_expired = []
        self.cycles.append(record)
        return record

    def _releasable(self, view: DssView) -> tuple[list[Any], int]:
        """Conflicts to plan for: not already committed, G0 passing before the solve (FR-VER-01)."""
        out, blocked = [], 0
        ranked = sorted(
            (c for c in view.conflicts if c.priority in OPEN_CONFLICT_PRIORITIES),
            key=lambda c: (c.priority, c.time),
        )
        for c in ranked:
            if self._committed(c):
                continue
            basis = self._basis(
                c, f"pre-{len(self.cycles)}", view.version, [d.closure for d in self._announced_now()]
            )
            g0 = gates.g0(basis, self._current(view), self.now_s, stage="pre_solve", register=self.register)
            if not g0.passed:
                blocked += 1
                continue
            out.append(c)
        return out[: self.max_conflicts], blocked

    def _current(self, view: DssView) -> gates.StateSnapshot:
        """``S_t`` for G0: the state version names the snapshot; closures announced are active."""
        return view.snapshot.model_copy(
            update={
                "snapshot_hash": f"v{view.version}",
                "active_disruptions": [self._closure_name(d.closure) for d in self._announced_now()],
            }
        )

    def _announced_now(self) -> list[Disruption]:
        return [d for d in self.disruptions if d.announced_s <= self.now_s]

    def _basis(self, c: Any, plan_id: str, version: int, closures: list[Closure]) -> gates.PlanBasis:
        known = self._view.known_trains if self._view is not None else frozenset(c.trains)
        return gates.PlanBasis(
            plan_id=plan_id,
            network_version=self._network_version(),
            snapshot_hash=f"v{version}",
            trains=[t for t in c.trains if t in known],
            assumed_disruptions=[self._closure_name(x) for x in closures],
        )

    def _network_version(self) -> str:
        return self._view.snapshot.network_version if self._view is not None else ""

    @staticmethod
    def _closure_name(c: Closure) -> str:
        return f"{c.segment}/{c.line_id or '*'}@{c.start_s:g}-{c.end_s:g}"

    def _unkeepable(self, planned: PlanSet, ctx: PlanContext) -> set[tuple[str, str]]:
        """Frozen decisions no plan of the cycle keeps (issue #216): when every candidate fails VER-FRZ-01 on
        the same frozen decision, the world has overtaken it (the train cannot leave at that time or on that
        line any more; doing nothing new does not keep it either). The rule stays as it is: those decisions
        are re-planned from the next cycle, as a re-opened commit window re-plans an incident's."""
        cands = planned.candidates
        if not cands or any(c.verified for c in cands):
            return set()
        keyed = {(token(d.run_id), round(d.dep_s)): (d.run_id, d.station) for d in ctx.frozen + ctx.history}
        common: set[tuple[str, str]] | None = None
        for c in cands:
            hits = {keyed[(token(r), t)] for r, t in c.frozen_violations() if (token(r), t) in keyed}
            common = hits if common is None else common & hits
        return common or set()

    def _release_overtaken(self, overtaken: set[tuple[str, str]]) -> int:
        """Withdraw the orders of overtaken frozen decisions (the next plan gives new ones)."""
        out = 0
        for oid, d in self._decisions.items():
            if (d.run_id, d.station) in overtaken and self._in_force(oid):
                self._withdrawn.add(oid)
                out += 1
        if out:
            self._commit()
        return out

    def _monte_carlo(self, ranked: list[Candidate]) -> list[Candidate]:
        """Monte Carlo G3 (issue #233, ``ver.mc_g3``) on the options about to be released, in the cycles of
        its tier (a disruption trigger, or every cycle): an option whose replays show a hard violation or
        too many deadlocks is no longer verified and is not released."""
        mc = getattr(self.planner, "monte_carlo", None)
        ctx = self._last_ctx
        if mc is None or ctx is None or not ranked or self.mc_tier == "off":
            return ranked
        if self.mc_tier == "disruption" and "disruption" not in ctx.triggers:
            return ranked
        for c in ranked:
            c.mc_limits = self.mc_limits
        t0 = time.perf_counter()
        mc(ctx, ranked)
        self._mc_s = round(time.perf_counter() - t0, 2)
        return [c for c in ranked if c.verified]

    def _beats_no_change(self, cand: Candidate) -> bool:
        gain = rank_delta(cand.delta, self.rank_kpi)
        return gain is not None and gain < -self.min_gain_min

    def _committed(self, conflict: Any) -> bool:
        prefix = self._context(conflict, "")
        return any(str(r.context).startswith(prefix) and r.status in COMMITTED for r in self.lc.recs.values())

    @staticmethod
    def _context(conflict: Any, suffix: str) -> str:
        return f"type{conflict.type}|{'/'.join(conflict.trains)}|{conflict.resource}|{suffix}"

    # ------------------------------------------------------------------ release
    def _release(
        self, targets: list[Any], planned: PlanSet, view: DssView, closures: list[Closure]
    ) -> list[OptionRecord]:
        # ranked by the priority-weighted delay A5 charges: of the window's trains once they have left the
        # section (issue #223, opt.judge_horizon), or of the window (#216); the no-change guard: an option is
        # released only if it beats doing nothing (the world under the orders in force, the G3 baseline) by
        # at least opt.release_min_gain_min
        ranked = sorted(
            (c for c in planned.candidates if c.verified and self._beats_no_change(c)),
            key=lambda c: (rank_delta(c.delta, self.rank_kpi) or 0.0, c.name),
        )
        ranked = self._monte_carlo(ranked)  # issue #233: Monte Carlo G3 on what would be released
        names = [self._closure_name(c) for c in closures]
        holds, lines = self.commitments()
        out: list[OptionRecord] = []
        self._decision_records = []
        for conflict in targets:
            options: list[tuple[Candidate, list[PlanAction]]] = []
            seen: set[str] = set()
            addressing: list[Candidate] = []  # verified plans with orders for it, released or in force
            for cand in ranked:
                every = cand.actions_for(conflict.trains, conflict.resource)
                if every:
                    addressing.append(cand)
                actions = [x for x in every if not self._in_orders(x, holds, lines, self._tolerance_s)]
                sig = "|".join(sorted(a.model_dump_json() for a in actions))
                if actions and sig not in seen:
                    seen.add(sig)
                    options.append((cand, actions))
            # FV-05: no train of the decision much later than BL-0 without a reason. The options within the
            # bound come first (stable: by KPI delta within), the others by how far they go past it
            options.sort(key=lambda o: _excess(o[0].over_cap(conflict.trains, self.cap_min), self.cap_min))
            options = options[:MAX_OPTIONS]
            # the precedences on offer: the released options and the orders already in force (issue #196)
            firsts = {order_of(c.decisions, conflict.trains, conflict.resource)[0] for c in addressing}
            if options:  # a decision released (one whose orders are all in force has no options)
                self._decision_records.append(
                    DecisionRecord(
                        trains=list(conflict.trains),
                        resource=conflict.resource,
                        options=len(options),
                        precedences=len(firsts),
                    )
                )
            self.max_options = max(self.max_options, len(options))
            self._reached(conflict, planned.candidates, bool(options), bool(addressing))
            built: list[tuple[int, Candidate, Option]] = []
            for rank, (cand, actions) in enumerate(options, start=1):
                option = Option(
                    option_id=f"{cand.plan_id}:{cand.name}:{conflict.trains[0]}",
                    actions=actions,
                    authored_by=_author(cand),
                )
                self._entries[option.option_id] = _Entry(
                    cand, tuple(conflict.trains), view.version, names, self._network_version()
                )
                built.append((rank, cand, option))
            ids: dict[int, str] = {}
            within = any(not c.over_cap(conflict.trains, self.cap_min) for _, c, _ in built)
            for rank, cand, option in built:
                self._ids += 1
                rec_id = f"REC-{self._ids:04d}"
                ids[rank] = rec_id
                self._alternatives[rec_id] = [o for r, _, o in built if r != rank]
                context: Hashable = self._context(conflict, f"opt{rank}")
                # what it commands: each train at each station (two orders conflict only on the same one;
                # a station is not a block, issue #161)
                blocks = {(x.run_id, x.station) for x in option.actions}
                verdict = self.executor.present(rec_id, context, option, blocks)
                rec = self.lc.recs[rec_id]
                over = cand.over_cap(conflict.trains, self.cap_min)
                out.append(
                    OptionRecord(
                        rec_id=rec_id,
                        context=str(context),
                        rank=rank,
                        candidate=cand.name,
                        actions=[a.phrase() for a in option.actions],
                        kpi_delta=cand.delta,
                        status=str(rec.status),
                        warn=verdict.warn,
                        later_min=over,
                        reason=self._later_reason(over, within) if over else None,
                    )
                )
            self._audit_recommendations(conflict, built, ids, out, view)
            if self.auto_accept and 1 in ids and self.lc.recs[ids[1]].status is Status.PRESENTED:
                issued = self._accept(ids[1], out) is Status.ORDER_ISSUED
                if issued:
                    self._rec_keys[ids[1]] = conflict.key
                    self.funnel.reached(conflict.key, d2_causes.S_ORDERED, self._lead_s(conflict))
        self._release_plan(ranked, out, view, names)
        return out

    def _release_plan(
        self, ranked: Sequence[Candidate], out: list[OptionRecord], view: DssView, names: list[str]
    ) -> None:
        """M3-01 (issue #222): carry the accepted plan into the ground truth. The orders of a decision are
        those of its own trains; the plan's other decisions in the freeze window (holds and the lines of every
        train it sequences) are released as one more recommendation, so the twin no longer dispatches them
        first come, first served. Pairs the cycle's options already command and orders in force are left out;
        at most ``opt.plan_orders.max_orders`` orders (0: none, the M2 behaviour)."""
        issued = [o for o in out if o.status == str(Status.ORDER_ISSUED)]
        cand = next((c for c in ranked if issued and c.name == issued[0].candidate), None)
        if cand is None or self.plan_orders_max <= 0:
            return
        taken = {(a.run_id, a.station) for o in out for a in self.executor.options[o.rec_id].actions}
        # issue #225: the trains of the decisions ordered meet again further along the line; their plan
        # decisions go on to opt.plan_orders.decided_lookahead_min, so they are sequenced when they do
        decided = tuple(sorted({a.run_id for o in issued for a in self.executor.options[o.rec_id].actions}))
        window = PlanWindow(
            (),
            self.now_s,
            self.now_s + self.cadence.freeze_s,
            tuple(sorted(taken)),
            decided if self.decided_lookahead_s > 0 else (),
            self.now_s + self.decided_lookahead_s if self.decided_lookahead_s > 0 else None,
        )
        holds, lines = self.commitments()
        actions = [
            a
            for a in plan_window_actions(cand.decisions, cand.holds, cand.terminations, window)
            if not self._in_orders(a, holds, lines, self._tolerance_s)
        ][: self.plan_orders_max]
        if not actions:
            return
        window = replace(window, trains=tuple(sorted({a.run_id for a in actions})))
        option = Option(
            option_id=f"{cand.plan_id}:{cand.name}:window", actions=actions, authored_by=_author(cand)
        )
        self._entries[option.option_id] = _Entry(
            cand, window.trains, view.version, names, self._network_version()
        )
        self._ids += 1
        rec_id = f"REC-{self._ids:04d}"
        self._alternatives[rec_id] = []
        context: Hashable = ("plan_window", cand.plan_id)
        verdict = self.executor.present(rec_id, context, option, {(a.run_id, a.station) for a in actions})
        rec = self.lc.recs[rec_id]
        out.append(
            OptionRecord(
                rec_id=rec_id,
                context=str(context),
                rank=1,
                candidate=cand.name,
                actions=[a.phrase() for a in actions],
                kpi_delta=cand.delta,
                status=str(rec.status),
                warn=verdict.warn,
            )
        )
        self._audit_recommendations(window, [(1, cand, option)], {1: rec_id}, out, view)
        if self.auto_accept and rec.status is Status.PRESENTED:
            self._accept(rec_id, out)

    def _lead_s(self, conflict: Any) -> float:
        """Seconds from now to the conflict's predicted occurrence."""
        if self.conflict_log is None:
            return math.inf
        return float((conflict.time - self.conflict_log.origin).total_seconds() - self.now_s)

    def _reached(
        self, conflict: Any, candidates: Sequence[Candidate], released: bool, in_force: bool
    ) -> None:
        """How far this cycle took a planned-for conflict (D2 funnel, issue #224)."""
        acting = [c for c in candidates if c.actions_for(conflict.trains, conflict.resource)]
        if released:
            stage = d2_causes.S_RELEASED
        elif in_force:
            stage = d2_causes.S_ORDERED  # its orders are already in force
        elif any(c.verified for c in acting):
            stage = d2_causes.S_GUARD
        elif acting:
            stage = d2_causes.S_NO_VERIFIED
        else:
            stage = d2_causes.S_NOT_TARGETED
        self.funnel.reached(conflict.key, stage, self._lead_s(conflict))

    def _later_reason(self, over: Mapping[str, float], within: bool) -> str:
        worst = ", ".join(f"{t} +{v:g} min" for t, v in sorted(over.items()))
        why = (
            "a verified option within the bound exists and is ranked first"
            if within
            else "no verified option for this decision keeps it within the bound"
        )
        return f"{worst} later than BL-0 (bound {self.cap_min:g} min): {why}"

    @staticmethod
    def _in_orders(
        a: PlanAction,
        holds: Mapping[tuple[str, str], float],
        lines: Mapping[tuple[str, str], int],
        tolerance_s: float = 0.0,
    ) -> bool:
        """An order already in force is not recommended again. A hold re-decided within ``tolerance_s``
        (``hitl.divergence_eta_tolerance_min``, what the follow-up accepts) is that order (issue #161)."""
        key = (a.run_id, a.station)
        if a.kind in END_KINDS:
            return False  # a train is short-terminated by one order only: its option is not rebuilt
        if a.kind == "hold_until":
            held = holds.get(key)
            return held is not None and a.until_s is not None and abs(held - a.until_s) <= tolerance_s
        return lines.get(key) == a.line_no

    def _revise(self, rec_id: str) -> None:
        """An accepted plan re-decides a train at a station an executing recommendation gives orders to: that
        plan no longer stands, it diverges (issue #161). One whose orders are not yet acknowledged cannot
        (TLA+ ``Diverge`` is from EXECUTING): the new one is then superseded before execution, as before."""
        keys = {(a.run_id, a.station) for a in self.executor.options[rec_id].actions}
        for other, oids in self.executor.current.items():
            rec = self.lc.recs.get(other)
            if rec is None or rec.status is not Status.EXECUTING:
                continue
            ordered = {
                (self.executor.orders[o].action.run_id, self.executor.orders[o].action.station) for o in oids
            }
            if ordered & keys:
                self.lc.diverged(other)
                self.follow_up[other] = f"revised by {rec_id}"

    def accept(self, rec_id: str, controller: str, warn_reason: str | None = None) -> Status:
        """A controller accepts (FR-HITL-03); the audit trail names them only by pseudonym."""
        return self._accept(rec_id, [], actor=self._who(controller), warn_reason=warn_reason)

    def reject(self, rec_id: str, reason_code: str, controller: str, note: str = "") -> None:
        """A controller rejects with a reason code (FR-HITL-05)."""
        self.lc.advance(self.now_s)
        self.executor.reject(rec_id, reason_code, note)
        self._events.add("controller_action")
        self._audit_decision(
            rec_id, "reject", self._who(controller), f"{reason_code} {note}".strip(), "REJECTED"
        )

    def present_modified(
        self, rec_id: str, actions: list[PlanAction], controller: str
    ) -> tuple[str, Verdict]:
        """A controller's modification of a presented option (FR-HITL-04; the live demo, issue #300). It is
        presented as a new controller-authored option of the same decision context, so it supersedes the
        original; it carries the original plan's G1-G3 verdict and G0 runs again against the latest state (the
        caller checks the change itself, FR-OPT-16). Once accepted, its holds are the departures its orders
        plan, and its orders are imposed on the next plans (the planner does not reproduce them)."""
        original = self.executor.options[rec_id]
        entry = self._entries[original.option_id]
        self._ids += 1
        new_id = f"REC-{self._ids:04d}"
        option = Option(
            option_id=f"{original.option_id}:mod{self._ids}", actions=actions, authored_by="controller"
        )
        self._entries[option.option_id] = entry
        self.executor.options[new_id] = option  # refresh() re-bases it on the latest state before present
        self.refresh(new_id)
        del self.executor.options[new_id]
        self._held[option.option_id] = {
            (a.run_id, a.station): a.until_s
            for a in actions
            if a.kind == "hold_until" and a.until_s is not None
        }
        self._alternatives[new_id] = []
        context = self.lc.recs[rec_id].context
        verdict = self.executor.present(new_id, context, option, {(a.run_id, a.station) for a in actions})
        self._rec_trains[new_id] = self._rec_trains.get(rec_id, entry.trains)
        self._presented_s[new_id] = self.now_s
        if rec_id in self._rec_keys:
            self._rec_keys[new_id] = self._rec_keys[rec_id]
        if self.audit is not None:
            self.audit.alert(
                self.now_s,
                "controller",
                f"{self._who(controller)} modified {rec_id} as {new_id}: "
                + "; ".join(a.phrase() for a in actions),
                "P3",
            )
        return new_id, verdict

    def refresh(self, rec_id: str) -> None:
        """A controller decides on a presented option after the state has moved on (the live demo, issue #300;
        headless runs accept in the cycle that released it). The option's basis is re-based on the latest
        state, so the pre-execution G0 checks it against now: the snapshot's freshness, the trains' fixes and
        the disruptions known. Its G1-G3 verdicts stand from the cycle that released it (at most a re-plan
        interval old); a material change still makes it stale (``Lifecycle.state_changed``)."""
        option_id = self.executor.options[rec_id].option_id
        if self._view is not None and option_id in self._entries:
            self._entries[option_id] = replace(self._entries[option_id], version=self._view.version)

    def announce_incident(self, incident: Any) -> None:
        """An incident injected live (issue #300): known to the plans from now on; the next tick raises the
        ``disruption`` trigger. The caller changes the ground truth (the DSS feed) and :meth:`recommit`s."""
        self.incidents = (*self.incidents, (incident, self.now_s))

    def recommit(self) -> None:
        """The world under the orders in force and the ground truth as it now is (issue #300)."""
        self._commit()

    def _who(self, controller: str) -> str:
        return pseudonym(controller, self.audit.log.salt if self.audit is not None else "raildss")

    def _accept(
        self,
        rec_id: str,
        out: list[OptionRecord],
        *,
        actor: str = EVALUATION_POLICY,
        warn_reason: str | None = None,
    ) -> Status:
        verdict = self.executor.verdicts[rec_id]
        reason = warn_reason or (
            "auto-accept (evaluation)" if verdict.warn and actor == EVALUATION_POLICY else None
        )
        self.lc.advance(self.now_s)
        self._revise(rec_id)
        status = self.executor.accept(rec_id, reason)
        self._audit_decision(
            rec_id,
            "accept",
            actor,
            reason or ("evaluation policy: best option" if actor == EVALUATION_POLICY else "accepted"),
            str(status),
        )
        for o in out:
            if o.rec_id == rec_id:
                o.status = str(status)
                if status is Status.ORDER_ISSUED and o.reason:  # the reason travels with the orders (FV-05)
                    for t in o.later_min:
                        self.later_reasons.setdefault(t, f"{rec_id}: {o.reason}")
        self._events.add("controller_action")
        if status is Status.ORDER_ISSUED:
            option_id = self.executor.options[rec_id].option_id
            entry = self._entries[option_id]
            held = self._held.get(option_id, {})  # a controller's modified holds (issue #300)
            cand = entry.candidate
            # a greedy plan is exact in its own world; a solver plan is rounded by the IR, so freeze what
            # executing it makes happen (the sandbox replay) rather than the rounded times (VER-FRZ-01)
            made = cand.decisions if cand.g1 is None else cand.g3.departures
            realised = {(d.run_id, d.station): d for d in made}
            # the world now follows the accepted option: it is the plan the next cycle freezes (issue #152;
            # the planner's own plan may be another option)
            self._last_plan = [Decision(d.run_id, d.station, d.line_no, d.dep_s) for d in made]
            for oid, action in zip(
                self.executor.current[rec_id], self.executor.options[rec_id].actions, strict=True
            ):
                if action.kind in END_KINDS:  # short-terminate or cancel (issue #156)
                    self._ends[oid] = (action.run_id, action.station)
                    continue
                d = realised.get((action.run_id, action.station))
                if d is not None:
                    dep_s = held.get((action.run_id, action.station), d.dep_s)
                    self._decisions[oid] = Decision(d.run_id, d.station, d.line_no, dep_s)
                    # an order the planner does not reproduce: a contrasting or a modified option
                    if cand.name not in ("greedy", "cpsat") or held:
                        self._foreign_until_s = max(self._foreign_until_s, dep_s)
                        self._foreign.add(oid)
            self._commit()
        return status

    def _commit(self) -> None:
        """The orders in force change the world the feed observes from now on."""
        holds, lines = self.commitments()
        ends = self.terminations()
        if ends:
            self.dss.commit(holds, lines, ends)
        else:
            self.dss.commit(holds, lines)

    # ------------------------------------------------------------------ the audit trail
    def _audit_view(self, view: DssView) -> None:
        if self.audit is None:
            return
        for c in view.conflicts:
            if c.priority in OPEN_CONFLICT_PRIORITIES and c.key not in self._audited:
                self._audited.add(c.key)
                self.audit.conflict(self.now_s, c)
        for a in view.alerts:
            self.audit.alert(self.now_s, str(a["kind"]), str(a["detail"]), str(a["priority"]))

    def _audit_sweep(self) -> None:
        if self.audit is None:
            return
        for a in self.executor.alerts[self._executor_alerts :]:
            self.audit.alert(self.now_s, "executor", a.text, a.priority)
        self._executor_alerts = len(self.executor.alerts)
        self.audit.outcomes(self.now_s, self.lc, self._rec_trains)

    def _audit_recommendations(
        self,
        conflict: Any,
        built: list[tuple[int, Candidate, Option]],
        ids: dict[int, str],
        out: list[OptionRecord],
        view: DssView,
    ) -> None:
        if self.audit is None:
            return
        shown = [
            {
                "rec_id": ids[rank],
                "rank": rank,
                "candidate": cand.name,
                "explanation": [a.phrase() for a in option.actions],
                "kpi_delta": cand.delta,
            }
            for rank, cand, option in built
        ]
        for rank, cand, option in built:
            rec_id = ids[rank]
            self._presented_s[rec_id] = self.now_s
            self._rec_trains[rec_id] = tuple(conflict.trains)
            self.audit.recommendation(
                self.now_s,
                rec_id=rec_id,
                run_id=self._run_id,
                conflict=conflict,
                rank=rank,
                cand=cand,
                actions=option.actions,
                shown=shown,
                view=view,
                verdict_warn=self.executor.verdicts[rec_id].warn,
                valid_until_s=self.lc.recs[rec_id].valid_until,
            )

    def _audit_decision(self, rec_id: str, action: str, actor: str, reason: str, status: str) -> None:
        if self.audit is None:
            return
        option = self.executor.options[rec_id]
        entry = self._entries.get(option.option_id)
        diff: dict[str, Any] = {"actions": [a.phrase() for a in option.actions]}
        if entry is not None:
            diff["kpi_delta"] = entry.candidate.delta
        self.audit.decision(
            self.now_s,
            rec_id=rec_id,
            action=action,
            actor=actor,
            trains=self._rec_trains.get(rec_id, ()),
            reason=reason,
            presented_s=self._presented_s.get(rec_id),
            diff=diff,
            status=status,
        )

    # ------------------------------------------------------------------ the executor's callbacks
    def _verify(self, option: Option) -> Verdict:
        """The release policy and the pre-execution check: G0 against the latest state, then the
        cached G1-G3 verdict of the plan the option came from."""
        entry = self._entries.get(option.option_id)
        if entry is None or self._view is None:
            return Verdict(fail=["UNVERIFIED"])
        cand, view = entry.candidate, self._view
        known = view.known_trains
        basis = gates.PlanBasis(
            plan_id=cand.plan_id,
            network_version=entry.network_version,
            snapshot_hash=f"v{entry.version}",
            trains=[t for t in entry.trains if t in known],
            assumed_disruptions=entry.closures,
        )
        g0 = gates.g0(basis, self._current(view), self.now_s, stage="pre_execution", register=self.register)
        fail = [f"G0:{f.check}" for f in g0.findings] + cand.fail_rules
        return Verdict(fail=sorted(set(fail)), warn=cand.warn_rules)

    def _replan(self, option: Option, declined: list[PlanAction]) -> Option | None:
        """FR-HITL-09: the next verified option of the decision that does not repeat a declined action."""
        banned = {(a.kind, a.run_id, a.station, a.line_no, a.until_s) for a in declined}
        rec_id = next((r for r, o in self.executor.options.items() if o is option), None)
        for alt in self._alternatives.get(rec_id or "", []):
            if all((a.kind, a.run_id, a.station, a.line_no, a.until_s) not in banned for a in alt.actions):
                return alt
        return None

    def _publish(self, topic: str, payload: dict[str, Any]) -> None:
        self.published.append((topic, payload))
        if self.audit is not None and topic == "ctrl.orders":
            self.audit.order(self.now_s, payload)
        if topic == "ctrl.orders":
            self._acks.append((self.now_s + self.ack_latency_s, str(payload["order_id"])))

    def _answer_acks(self) -> None:
        due = [a for a in self._acks if a[0] <= self.now_s]
        self._acks = [a for a in self._acks if a[0] > self.now_s]
        for _, order_id in due:
            order = self.executor.orders.get(order_id)
            if order is None or order.status != "ISSUED":
                continue
            payload = self.published_order(order_id)
            declined = self.decline is not None and self.decline(payload)
            if self.audit is not None:
                self.audit.ack(
                    self.now_s,
                    order_id,
                    "DECLINED" if declined else "ACKNOWLEDGED",
                    "SM_DECLINE" if declined else None,
                    payload,
                )
            self.executor.on_ack(
                {
                    "order_id": order_id,
                    "status": "DECLINED" if declined else "ACKNOWLEDGED",
                    "reason_code": "SM_DECLINE" if declined else None,
                }
            )
            if declined:
                self._events.add("order_decline")
                self._commit()

    def published_order(self, order_id: str) -> dict[str, Any]:
        return next(p for t, p in self.published if t == "ctrl.orders" and p["order_id"] == order_id)

    def why_not(self, trains: Sequence[str], first: str, resource: str) -> Contrast | None:
        """FR-OPT-06 (issue #154): 'why not ``first`` first at ``resource``?' in the last plan's context: the
        re-solve with that precedence imposed, verified, and its cost difference, or the rules that forbid
        it. None when the planner cannot re-solve."""
        solve = getattr(self.planner, "why_not", None)
        if solve is None or self._last_ctx is None:
            return None
        result: Contrast = solve(self._last_ctx, trains, first, resource)
        return result

    # ------------------------------------------------------------------ orders in force
    def _in_force(self, order_id: str) -> bool:
        order = self.executor.orders.get(order_id)
        return order is not None and order.status != "DECLINED" and order_id not in self._withdrawn

    def orders_in_force(self) -> list[InForce]:
        """The orders in force in the order they were issued: holds and lines, then the ends of runs."""
        out: list[InForce] = []
        for oid, d in self._decisions.items():
            if not self._in_force(oid):
                continue
            order = self.executor.orders[oid]
            if order.action.kind == "hold_until" and order.action.until_s is not None:
                hold, line = order.action.until_s, None
            elif order.action.line_no is not None:
                hold, line = None, order.action.line_no
            else:
                continue
            out.append(InForce(oid, order.rec_id, order.issued_s, d.run_id, d.station, hold, line))
        for oid, (rid, station) in self._ends.items():
            if self._in_force(oid):
                order = self.executor.orders[oid]
                out.append(InForce(oid, order.rec_id, order.issued_s, rid, station, ends=True))
        return out

    def commitments(self) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], int]]:
        """Holds and lines of the orders in force (issued or acknowledged, not declined)."""
        holds, lines, _ = commitments_of(self.orders_in_force())
        return holds, lines

    def terminations(self) -> dict[str, str]:
        """Short-terminations and cancellations in force: run id -> station (issue #156)."""
        return commitments_of(self.orders_in_force())[-1]

    # ------------------------------------------------------------------ result
    def summary(self, from_s: float, to_s: float) -> RunSummary:
        statuses: dict[str, int] = {}
        for r in self.lc.recs.values():
            statuses[str(r.status)] = statuses.get(str(r.status), 0) + 1
        replans: list[ReplanRecord] = self.executor.replans
        return RunSummary(
            from_s=from_s,
            to_s=to_s,
            ticks=self.ticks,
            cycles=self.cycles,
            replan_starts_s=list(self.cadence.starts),
            max_replan_gap_s=self.cadence.max_gap_s,
            released=len(self.lc.recs),
            accepted=sum(1 for r in self.lc.recs.values() if r.decided),
            expired=statuses.get("EXPIRED", 0),
            superseded=statuses.get("SUPERSEDED", 0),
            orders=len(self.executor.orders),
            declined=sum(1 for o in self.executor.orders.values() if o.status == "DECLINED"),
            alerts=[f"{a.priority} {a.text}" for a in self.executor.alerts],
            replans=[r.model_dump() for r in replans],
            statuses=statuses,
            max_options_per_decision=self.max_options,
            follow_up=dict(self.follow_up),
            material_changes=self.material_changes,
            later_reasons=dict(self.later_reasons),
            later_cap_min=self.cap_min,
        )


def order_tolerance_s(register: Register) -> float:
    """How far a re-decided hold may move and still be the order in force, and an order's train leave off the
    plan and still be executed as issued (``hitl.divergence_eta_tolerance_min``, issue #161). The audit
    replay rebuilds a recommendation's orders with it too."""
    return float(register.value("hitl.divergence_eta_tolerance_min")) * SECONDS_PER_MIN


def _excess(over: Mapping[str, float], cap_min: float) -> float:
    """Minutes past the per-train bound, summed over the trains (0 when every train is within it)."""
    return round(sum(v - cap_min for v in over.values()), 1)


def _revealed(d: Any, now_s: float) -> bool:
    """The incident's real end is known: it cleared, or its announced ETR passed (the revision)."""
    return now_s >= d.end_s or (d.etr_s is not None and now_s >= d.etr_s)


def _author(cand: Candidate) -> Literal["optimiser", "greedy"]:
    return "greedy" if cand.name == "greedy" else "optimiser"
