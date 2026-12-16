"""The live interactive demo session (issue #300).

:class:`LiveSession` runs the twin (:class:`~raildss_orchestrator.twin.TwinDss`, the ground truth and the DSS
chain on its ``obs.*`` feed) and the rolling decision loop (:class:`~raildss_orchestrator.loop.Orchestrator`)
in process, on a simulated clock the caller steps (:meth:`LiveSession.step`, one ``live.demo.tick_s`` each).
Nobody accepts automatically: the controller's accept, reject and modify go through the HITL lifecycle and
executor (pre-execution check, orders, the station masters' acknowledgements) and the orders in force change
the twin's directives, so the trains do what was ordered. Disruptions injected from the UI go through the
twin's injector (ground truth) and are announced to the plans (``ops.disruptions``). The audit trail is
written when the session has an audit directory. Kafka is not needed; :mod:`raildss_orchestrator.serve`
carries the messages below over a WebSocket.

Message schema (version :data:`SCHEMA`; times are seconds since the start of the day, distances km from KTV):

Server to client

* ``hello``: ``{"type", "schema", "session", "doc"}``. ``doc`` is a chart document (``raildss-chart``, the
  shape of the web exports: stations, trains with their booked and actual lines so far, alerts, the mimic,
  ``preview``) and ``session`` is ``{day, from_s, to_s, tick_s, now_s, speed, paused, planner, ended,
  reject_reasons, inject}``; ``inject`` lists the blocks (id, from, to, lines), the station lines and the
  trains (id, entry_s) a disruption can be injected on, the kinds and their defaults.
* ``tick``: ``{"type", "seq", "now_s", "speed", "paused", "paused_for", "ended", "points", "replace",
  "positions", "alerts", "cards", "kpis", "disruptions", "events", "occupancy", "cycle"}``. ``points``: run id
  -> new ``[t, km]`` of its actual line; ``replace``: run id -> its whole actual line (the world was simulated
  again and it differs); ``positions``: run id -> ``{km, status, station, block}`` of every train running;
  ``alerts``: what the alert manager shows (FR-UI-08 shape, with ``p_conflict``); ``cards``: the
  recommendation cards (the ``preview`` shape, one per decision and cycle, with a ``live`` status block, each
  option with its ``live`` block: rec id, lifecycle status, orders and how they were followed up); ``kpis``:
  the live KPIs; ``disruptions``: the injected incidents (the FR-UI-11 shape); ``events``: what happened since
  the last tick (``{time_s, kind, text}``); ``occupancy``: the mimic's occupancy around now; ``cycle``: the
  planning cycle of this tick (``{cycle, triggers, conflicts, released, wall_s}``) or null.
* ``result``: ``{"type", "action", "ok", "detail", ...}``: the outcome of a client action.
* ``error``: ``{"type", "detail"}``.

Client to server: ``{"action": ...}``

* ``accept`` ``{rec_id, reason?}`` (a reason is needed for an option with warnings; a default is used);
* ``reject`` ``{rec_id | card_id, reason_code, note?}`` (``reason_code`` one of ``reject_reasons``);
* ``modify`` ``{rec_id, run_id, station, until_s}``: hold a train of the option until ``until_s`` instead.
  The change is checked by the optimiser (FR-OPT-16) and, when feasible, presented as the controller's
  option of the same decision (it supersedes the original, the controller then accepts it);
* ``inject`` ``{kind, ...}``: ``signal_failure`` ``{block_id, line_id?, duration_min?}``, ``point_failure``
  ``{station, line_no, duration_min?}``, ``tsr`` ``{block_id, line_id?, speed_kmh?, duration_min?}``,
  ``late_train`` ``{run_id, delay_min?}``; ``start_in_min?`` delays the start;
* ``pause``, ``resume``, ``speed`` ``{speed}``: the clock. With ``live.demo.pause_on_new_decision`` the clock
  also pauses when a card is presented for a decision not seen before (``paused_for`` names it, ``waiting``
  lists every such card not decided yet); each accept or reject moves on to the next, and the clock runs on
  once none is left. ``resume`` runs it on at once.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from raildss_common.envelope import EventType
from raildss_hitl.executor import REJECT_REASONS, PlanAction
from raildss_hitl.lifecycle import COMMITTED, OPEN, Status, TransitionError
from raildss_orchestrator.loop import CycleRecord, OptionRecord, Orchestrator
from raildss_orchestrator.model import rank_delta
from raildss_orchestrator.twin import TwinDss, TwinPlanner
from raildss_twin import chart, run
from raildss_twin.injector import Disruption as Incident
from raildss_twin.mimic import mimic_data, occupancy
from raildss_twin.plans import Plan
from raildss_twin.sim import token

SCHEMA = 1
SECTION = "KTV-PSA"
SECONDS_PER_MIN = 60
KINDS = ("signal_failure", "point_failure", "tsr", "late_train")
CONTROLLER = "controller (live demo)"
WARN_REASON = "controller accepted the warnings (live demo)"
PLAN_WINDOW = "plan_window"
CARD_STATUS = {  # option status -> card status, the most advanced first
    Status.COMPLETED: "completed",
    Status.DIVERGED: "diverged",
    Status.EXECUTING: "executing",
    Status.ACKNOWLEDGED: "acknowledged",
    Status.ORDER_ISSUED: "order issued",
    Status.ORDER_DECLINED: "order declined",
    Status.PRE_EXEC_CHECK: "accepted",
    Status.ACCEPTED: "accepted",
    Status.PRESENTED: "open",
    Status.SANDBOX: "open",
    Status.REJECTED: "rejected",
    Status.EXPIRED: "expired",
    Status.SUPERSEDED: "superseded",
}


def live_world(world: run.World) -> run.World:
    """The world with the live demo's register overrides (``live.demo.overrides``): the cycle's extras a
    small machine cannot afford at the demo's speed. Each replaces keys of a mapping value, or the value."""
    reg = world.register
    params = dict(reg.parameters)
    for key, value in dict(reg.value("live.demo")["overrides"]).items():
        old = params[key].value
        new = {**old, **value} if isinstance(old, Mapping) and isinstance(value, Mapping) else value
        params[key] = params[key].model_copy(update={"value": new})
    return dataclasses.replace(world, register=reg.model_copy(update={"parameters": params}))


@dataclasses.dataclass
class Card:
    """The options one planning cycle released for one decision (or the plan window's orders)."""

    id: str
    cycle: int
    created_s: float
    context: str
    kind: str  # decision | plan_window
    trains: list[str]
    resource: str
    rec_ids: list[str]
    conflict: dict[str, Any]


class LiveSession:
    """One live demo day: the twin, the DSS chain and the decision loop, stepped by the caller."""

    def __init__(
        self,
        world: run.World,
        day: dt.date,
        *,
        from_s: float,
        to_s: float,
        planner: str = "greedy",
        time_limit_s: float | None = None,
        speed: float | None = None,
        profile: str = "D0",
        audit_dir: Path | None = None,
        overrides: bool = True,
    ) -> None:
        self.world = live_world(world) if overrides else world
        reg = self.world.register
        self.cfg = dict(reg.value("live.demo"))
        self.day, self.from_s, self.to_s = day, from_s, to_s
        self.tick_s = float(self.cfg["tick_s"])
        self.speed = float(speed if speed is not None else self.cfg["speed"])
        self.paused = False
        self.planner_name = planner
        self.plans: list[Plan] = run.plans_for(self.world, day)[0]
        self.dss = TwinDss(self.world, day, profile=profile, until_s=to_s, keep_events=True)
        self.planner = TwinPlanner(
            self.world,
            day,
            cpsat_enabled=planner == "cpsat",
            planner=planner,
            time_limit_s=time_limit_s,
            options=bool(self.cfg["disruption_options"]),
        )
        recorder = None
        if audit_dir is not None:
            from raildss_audit.chain import AuditLog
            from raildss_orchestrator.auditing import AuditRecorder
            from raildss_twin.plans import day_start

            recorder = AuditRecorder(
                AuditLog(audit_dir, SECTION), reg, day_start(day), day=day, solver=self.planner.solver_info()
            )
        self.loop = Orchestrator(reg, self.dss, self.planner, auto_accept=False, audit=recorder)
        self.loop.cadence.min_interval_s = float(self.cfg["replan_min_interval_min"]) * SECONDS_PER_MIN
        self.weights = {k: float(v) for k, v in reg.value("policy.weights").items()}
        self.hard_rules = [str(r) for r in reg.value("policy.hard_rules")]
        self.layout = self.world.layout
        self.now_s = from_s
        self.next_s = from_s
        self.seq = 0
        self.started = False
        self.cards: list[Card] = []
        self._card_of: dict[str, str] = {}  # rec id -> card id
        self._cycle_of: dict[int, CycleRecord] = {}
        self.incidents: list[dict[str, Any]] = []
        self._events: list[dict[str, Any]] = []
        self._statuses: dict[str, str] = {}
        self._log_seen = 0
        self._alerts_seen = 0
        self._sim_id = 0
        self._ev_seen = 0
        self._sent: dict[str, list[list[float]]] = {}  # run id -> the actual line sent
        self._names: dict[str, str] = {}
        self._delay: dict[str, float] = {}  # run id -> its last recorded delay (s)
        self._rids = {token(p.run_id): p.run_id for p in self.plans}  # the loop's ids -> the chart's
        self._class = {p.run_id: chart._class_of(p) for p in self.plans}
        self._booked = {p.run_id: chart._booked(self.world, p) for p in self.plans}
        self._last_cycle: dict[str, Any] | None = None
        self._injected = 0
        self._decided: set[str] = set()  # decision contexts a card was shown for
        self.paused_for: str | None = None  # the card the clock paused for
        self.waiting: list[str] = []  # cards of new decisions the controller has not decided yet

    # ------------------------------------------------------------------ the clock
    @property
    def ended(self) -> bool:
        return self.next_s > self.to_s

    def start(self) -> dict[str, Any]:
        """Warm the planner and run the first tick (the world up to ``from_s``): the first ``tick``."""
        self.loop._warm(self.from_s)
        self.started = True
        return self.step()

    def step(self) -> dict[str, Any]:
        """One tick of the simulated clock: the DSS chain, the loop's cycle when one is due, the follow-up."""
        if not self.started:
            self.loop._warm(self.from_s)
            self.started = True
        if self.ended:
            return self.tick_message(None)
        now = self.next_s
        record = self.loop.tick(now)
        self.now_s = now
        self.next_s = now + self.tick_s
        if record is not None:
            new = self._cards_of(record)
            # a recommendation for a decision not seen before: the clock waits for the controller (a card
            # is valid for a re-plan interval, seconds of wall time at the demo's speed)
            if new and self.cfg["pause_on_new_decision"]:
                self.waiting += new
                self._wait_for_next()
        return self.tick_message(record)

    # ------------------------------------------------------------------ the world as drawn
    @property
    def sim(self) -> Any:
        return self.dss.feed.sim

    def _lines(self, events: Sequence[Any]) -> dict[str, list[list[float]]]:
        """Actual-line points of the ground-truth train states, and the delays they record, up to now."""
        origin = self.dss.origin
        if not self._names:
            self._names = {token(t.plan.run_id): t.plan.run_id for t in self.sim.trains}
        out: dict[str, list[list[float]]] = {}
        for ev in events:
            rid = self._names.get(ev.train_run_id or "")
            if rid is None or ev.location is None:
                continue
            t = (ev.event_time - origin).total_seconds()
            if t > self.now_s:
                continue
            if ev.event_type is EventType.DELAY_RECORD:
                self._delay[rid] = float(ev.payload["delay_s"])
            elif ev.event_type is EventType.TRAIN_STATE and ev.location.km is not None:
                out.setdefault(rid, []).append([round(t), round(ev.location.km, chart.KM_DIGITS)])
        return out

    def _points(self) -> tuple[dict[str, list[list[float]]], dict[str, list[list[float]]]]:
        """New points since the last tick, and the lines to replace when the world was simulated again."""
        sim = self.sim
        events = sim.events
        if self.dss.feed.simulations != self._sim_id:  # simulated again: compare with what was sent
            self._sim_id, self._names = self.dss.feed.simulations, {}
            full = self._lines(events)
            self._ev_seen = len(events)
            points: dict[str, list[list[float]]] = {}
            replace: dict[str, list[list[float]]] = {}
            for rid, line in full.items():
                sent = self._sent.get(rid, [])
                if line[: len(sent)] == sent:
                    if len(line) > len(sent):
                        points[rid] = line[len(sent) :]
                else:
                    replace[rid] = line
                self._sent[rid] = line
            for rid in set(self._sent) - set(full):
                replace[rid], self._sent[rid] = [], []
            return points, replace
        upto = len(events)
        while (
            upto > self._ev_seen
            and (events[upto - 1].event_time - self.dss.origin).total_seconds() > self.now_s
        ):
            upto -= 1
        new = self._lines(events[self._ev_seen : upto])
        self._ev_seen = upto
        for rid, pts in new.items():
            self._sent.setdefault(rid, []).extend(pts)
        return new, {}

    def document(self) -> dict[str, Any]:
        """The chart document of the session so far (the ``hello`` message's ``doc``)."""
        sim = self.sim
        report = SimpleNamespace(
            scenario_id=f"LIVE-{self.day.isoformat()}", trace_hash="live", completed=False
        )
        doc = chart.document(self.world, self.day, self.plans, sim, report)
        lines = {rid: list(pts) for rid, pts in self._sent.items()}
        for t in doc["trains"]:
            t["actual"] = lines.get(t["id"], [])
            t["entry_delay_s"], t["exit_delay_s"] = chart._delays(t["booked"], t["actual"])
        doc["alerts"] = self.alerts()
        doc["mimic"] = mimic_data(self.world, sim, [p.run_id for p in self.plans])
        doc["mimic"]["occupancy"] = self._occupancy()
        open_cards = [c for c in self.cards_json() if c["live"]["status"] == "open"]
        doc["preview"] = open_cards[0] if open_cards else self.empty_preview()
        doc["disruptions"] = list(self.incidents)
        doc["live"] = True
        return doc

    def empty_preview(self) -> dict[str, Any]:
        return {
            "id": "LIVE-NONE",
            "demo": False,
            "context": "No recommendation open: the DSS presents one when it plans for a conflict.",
            "options": [],
            "valid_until_s": 0,
        }

    def _occupancy(self) -> dict[str, Any]:
        """The mimic's occupancy around now (``live.demo.occupancy_window_min`` back)."""
        occ = occupancy(self.sim, [p.run_id for p in self.plans])
        since = self.now_s - float(self.cfg["occupancy_window_min"]) * SECONDS_PER_MIN
        occ["intervals"] = [
            [r, t, start, end]
            for r, t, start, end in occ["intervals"]
            if start <= self.now_s and (end is None or end >= since)
        ]
        return occ

    def positions(self) -> dict[str, dict[str, Any]]:
        return {
            p.run_id: {"km": p.km, "status": p.status, "station": p.station, "block": p.block}
            for p in self.sim.positions()
        }

    def session(self) -> dict[str, Any]:
        return {
            "day": self.day.isoformat(),
            "from_s": self.from_s,
            "to_s": self.to_s,
            "tick_s": self.tick_s,
            "now_s": self.now_s,
            "speed": self.speed,
            "paused": self.paused,
            "ended": self.ended,
            "planner": self.planner_name,
            "reject_reasons": list(REJECT_REASONS),
            "inject": self.inject_options(),
        }

    def hello(self) -> dict[str, Any]:
        self._points()  # the lines sent so far are the document's
        return {"type": "hello", "schema": SCHEMA, "session": self.session(), "doc": self.document()}

    def inject_options(self) -> dict[str, Any]:
        lay = self.layout
        return {
            "kinds": list(KINDS),
            "defaults": {
                "duration_min": self.cfg["inject_duration_min"],
                "speed_kmh": self.cfg["tsr_speed_kmh"],
                "delay_min": self.cfg["late_train_min"],
            },
            "blocks": [
                {
                    "id": b.id,
                    "from": b.from_op,
                    "to": b.to_op,
                    "direction": b.direction,
                    "lines": [ln.line_id for ln in lay.lines.get(b.id, [])],
                }
                for b in sorted(lay.blocks.values(), key=lambda b: (lay.km(b.from_op), b.direction))
            ],
            "stations": [
                {
                    "code": code,
                    "lines": [s.line_no for s in lay.station_lines.get(code, []) if s.status == "in_use"],
                }
                for code in lay.order
                if lay.station_lines.get(code)
            ],
            "trains": [
                {"id": p.run_id, "name": p.name, "entry_s": round(p.entry_s)}
                for p in sorted(self.plans, key=lambda p: p.entry_s)
            ],
        }

    # ------------------------------------------------------------------ the tick message
    def tick_message(self, record: CycleRecord | None) -> dict[str, Any]:
        self.seq += 1
        points, replace = self._points()
        self._track_events()
        if record is not None:
            self._last_cycle = {
                "cycle": record.cycle,
                "now_s": record.now_s,
                "triggers": record.triggers,
                "conflicts": record.conflicts,
                "released": len(record.released),
                "wall_s": record.wall_s,
                "planner": record.planner,
            }
        events, self._events = self._events, []
        return {
            "type": "tick",
            "seq": self.seq,
            "now_s": self.now_s,
            "speed": self.speed,
            "paused": self.paused,
            "paused_for": self.paused_for,
            "waiting": list(self.waiting),
            "ended": self.ended,
            "points": points,
            "replace": replace,
            "positions": self.positions(),
            "alerts": self.alerts(),
            "cards": self.cards_json(),
            "kpis": self.kpis(),
            "disruptions": list(self.incidents),
            "events": events,
            "occupancy": self._occupancy(),
            "cycle": self._last_cycle if record is not None else None,
        }

    def _event(self, kind: str, text: str) -> None:
        self._events.append({"time_s": self.now_s, "kind": kind, "text": text})

    def _track_events(self) -> None:
        """Lifecycle transitions, orders and acknowledgements, and executor alerts since the last tick."""
        ex = self.loop.executor
        for entry in ex.log[self._log_seen :]:
            if entry["event"] == "order":
                self._event("order", f"{entry['order']} issued: {entry['text']}")
        self._log_seen = len(ex.log)
        for rec_id, rec in self.loop.lc.recs.items():
            status = str(rec.status)
            if self._statuses.get(str(rec_id)) != status:
                if str(rec_id) in self._statuses or rec.status not in OPEN:
                    follow = self.loop.follow_up.get(str(rec_id))
                    text = f"{rec_id} {status}" + (f": {follow}" if follow else "")
                    self._event("recommendation", text)
                self._statuses[str(rec_id)] = status
        for a in ex.alerts[self._alerts_seen :]:
            self._event("alert", f"{a.priority} {a.text}")
        self._alerts_seen = len(ex.alerts)

    # ------------------------------------------------------------------ alerts
    def alerts(self) -> list[dict[str, Any]]:
        """What the alert manager shows (DS-14), with the P(conflict) and the card of the trains."""
        view = self.loop._view
        conflicts: list[Any] = list(view.conflicts) if view is not None else []
        covered = {
            t: self._card_of[r]
            for r, trains in self._rec_trains().items()
            for t in trains
            if r in self._card_of
        }
        out: list[dict[str, Any]] = []
        notes = self.loop.alert_log.manager.notifications[-int(self.cfg["alerts_kept"]) :]
        for n in notes:
            trains, resources = set(n.trains), set(n.resources)
            live = [c for c in conflicts if set(c.trains) & trains or c.resource in resources]
            shown = [self.rid(t) for t in n.trains]
            p = max((c.p_conflict for c in live if c.p_conflict is not None), default=None)
            lead = min(((c.time - c.detected).total_seconds() for c in live), default=0.0)
            resource = n.resources[0] if n.resources else ""
            station = resource.split("~")[0]
            km = self.layout.km(station) if station in self.layout.ops else 0.0
            text = f"{' / '.join(shown)} at {resource}" if shown else f"{n.kind} ({n.members} alerts)"
            out.append(
                {
                    "id": n.id,
                    "priority": n.priority,
                    "type": "conflict" if n.source == "conflict" else n.source,
                    "trains": shown,
                    "location": resource,
                    "km": round(km, chart.KM_DIGITS),
                    "time_s": round(n.time_s),
                    "lead_min": round(max(0.0, lead) / SECONDS_PER_MIN),
                    "recommendation": next((covered[t] for t in shown if t in covered), None),
                    "state": "open" if live else "cleared",
                    "raised_by": "DSS alert manager (DS-5 conflicts, Monte Carlo P(conflict))",
                    "detail": f"{n.kind}: {text}"
                    + (f", P(conflict) {round(100 * p)} %" if p is not None else ""),
                    **({"p_conflict": round(p, 3)} if p is not None else {}),
                }
            )
        for i, a in enumerate(self.loop.executor.alerts, 1):
            out.append(
                {
                    "id": f"X-{i}",
                    "priority": a.priority,
                    "type": "order",
                    "trains": [],
                    "location": "",
                    "km": 0.0,
                    "time_s": round(a.time_s),
                    "lead_min": 0,
                    "recommendation": None,
                    "state": "open",
                    "raised_by": "executor (station-master feedback)",
                    "detail": a.text,
                }
            )
        return out

    def rid(self, run_id: str) -> str:
        """The chart's id of a train the loop names (the loop uses the feed's tokens)."""
        return self._rids.get(token(run_id), run_id)

    def _rec_trains(self) -> dict[str, tuple[str, ...]]:
        return {
            r: tuple(self.rid(a.run_id) for a in o.actions) for r, o in self.loop.executor.options.items()
        }

    # ------------------------------------------------------------------ cards
    def _cards_of(self, record: CycleRecord) -> list[str]:
        """The cards of a cycle's released options; returns those of decisions not seen before."""
        self._cycle_of[record.cycle] = record
        new: list[str] = []
        by_context: dict[str, list[OptionRecord]] = {}
        for o in record.released:
            key = o.context.rsplit("|", 1)[0] if o.context.startswith("type") else o.context
            by_context.setdefault(key, []).append(o)
        found: list[Any] = list(self.loop._view.conflicts) if self.loop._view else []
        conflicts = {self.loop._context(c, ""): c for c in found}
        for key, options in by_context.items():
            plan_window = PLAN_WINDOW in key
            _, trains_s, resource = ("", "", "") if plan_window else key.split("|")
            trains = (
                [self.rid(t) for t in trains_s.split("/")]
                if trains_s
                else sorted({self.rid(a.run_id) for o in options for a in self._actions(o.rec_id)})
            )
            c = conflicts.get(f"{key}|")
            conflict = (
                {
                    "type": c.type,
                    "priority": c.priority,
                    "time_s": round((c.time - self.dss.origin).total_seconds()),
                    "p_conflict": c.p_conflict,
                }
                if c is not None
                else {}
            )
            card = Card(
                id=f"CARD-{len(self.cards) + 1:04d}",
                cycle=record.cycle,
                created_s=record.now_s,
                context=key,
                kind=PLAN_WINDOW if plan_window else "decision",
                trains=trains,
                resource=resource,
                rec_ids=[o.rec_id for o in options],
                conflict=conflict,
            )
            self.cards.append(card)
            for o in options:
                self._card_of[o.rec_id] = card.id
            self._event("card", f"{card.id}: {self._title(card)} ({len(options)} option(s))")
            if card.kind == "decision" and key not in self._decided:
                self._decided.add(key)
                new.append(card.id)
        return new

    def _actions(self, rec_id: str) -> list[PlanAction]:
        option = self.loop.executor.options.get(rec_id)
        return list(option.actions) if option is not None else []

    def _title(self, card: Card) -> str:
        if card.kind == PLAN_WINDOW:
            return "the plan's other orders in the freeze window"
        return f"{' / '.join(card.trains)} at {card.resource}"

    def card_status(self, card: Card) -> str:
        statuses = [self.loop.lc.recs[r].status for r in card.rec_ids if r in self.loop.lc.recs]
        for status, name in CARD_STATUS.items():
            if status in statuses:
                return name
        return "superseded"

    def cards_json(self) -> list[dict[str, Any]]:
        """The cards to show: every open or committed one and the latest others (``live.demo.cards_kept``)."""
        keep = int(self.cfg["cards_kept"])
        shown = [
            c
            for i, c in enumerate(self.cards)
            if i >= len(self.cards) - keep or self.card_status(c) not in ("superseded", "expired", "rejected")
        ]
        return [self.card_json(c) for c in reversed(shown)]

    def card_json(self, card: Card) -> dict[str, Any]:
        record = self._cycle_of.get(card.cycle)
        options = [self.option_json(card, r) for r in card.rec_ids if r in self.loop.executor.options]
        valid = [self.loop.lc.recs[r].valid_until for r in card.rec_ids if r in self.loop.lc.recs]
        decision = None
        why_not: list[dict[str, Any]] = []
        if record is not None and card.kind == "decision":
            decision = next(
                (d.model_dump() for d in record.decisions if set(d.trains) == set(card.trains)), None
            )
            why_not = [
                {
                    "first": c.first,
                    "resource": c.resource,
                    "verified": c.verified,
                    "reversed": c.reversed,
                    "cost_min": c.cost_min,
                    "fail": list(c.fail),
                    "answer": c.answer,
                }
                for c in record.contrasts
                if set(c.trains) == set(card.trains)
            ]
        return {
            "id": card.id,
            "demo": False,
            "context": self._title(card).capitalize()
            if card.kind == PLAN_WINDOW
            else f"Conflict: {self._title(card)}",
            "options": options,
            "valid_until_s": round(max(valid, default=card.created_s)),
            "decision": decision,
            "why_not": why_not,
            "live": {
                "status": self.card_status(card),
                "created_s": card.created_s,
                "cycle": card.cycle,
                "kind": card.kind,
                "trains": card.trains,
                "resource": card.resource,
                "conflict": card.conflict,
            },
        }

    def option_json(self, card: Card, rec_id: str) -> dict[str, Any]:
        """One option in the card's ``Option`` shape, from the loop's records of it."""
        ex, loop = self.loop.executor, self.loop
        option, verdict, rec = ex.options[rec_id], ex.verdicts[rec_id], loop.lc.recs[rec_id]
        entry = loop._entries.get(option.option_id)
        cand = entry.candidate if entry is not None else None
        actions = [a.phrase() for a in option.actions]
        trains = sorted({self.rid(a.run_id) for a in option.actions})
        delta = cand.delta if cand is not None else {}
        weighted = rank_delta(delta, loop.rank_kpi) if delta else None
        orders = [
            {"order_id": o.order_id, "text": o.text, "status": o.status, "reason_code": o.reason_code}
            for oid in ex.current.get(rec_id, [])
            if (o := ex.orders.get(oid)) is not None
        ]
        modified = option.authored_by == "controller"
        rank = card.rec_ids.index(rec_id) + 1
        title = f"Option {rank}" + (
            " (modified by the controller)" if modified else f" ({option.authored_by})"
        )
        return {
            "id": rec_id,
            "title": f"{title}: {actions[0]}" + (f" (+{len(actions) - 1})" if len(actions) > 1 else ""),
            "orders": actions,
            "orders_total": len(actions),
            "order_groups": chart.group_orders(actions, [token(t) for t in card.trains]),
            "trains": self._proposed(cand, trains, option.actions),
            "impacts": self._impacts(cand, trains),
            "weighted_delay_delta_min": round(weighted, 1) if weighted is not None else 0.0,
            "verification": {
                "status": "PASS" if verdict.releasable else "FAIL",
                "gate": "G0-G3, the loop's release policy (FR-VER-07)"
                + ("; the change checked by FR-OPT-16" if modified else ""),
                "violations": len(verdict.fail),
                "warnings": len(verdict.warn),
                "rules": [{"rule_id": r, "status": "FAIL", "violations": 1} for r in verdict.fail]
                + [{"rule_id": r, "status": "WARN", "violations": 0} for r in verdict.warn],
            },
            "explanation": {
                "why": (
                    f"The DSS predicted a conflict of {' / '.join(card.trains)} at {card.resource}; this "
                    f"plan changes the priority-weighted delay by {weighted:+.1f} train-min against doing "
                    "nothing."
                    if weighted is not None and card.kind == "decision"
                    else "The orders of the plan in force for the trains it sequences in the freeze window."
                ),
                "why_not": "Doing nothing leaves the twin as it runs under the orders already in force.",
                "weights": self.weights,
                "hard_rules": [
                    {"rule": r, "applied": False, "note": "checked by the verifier gates G0-G3"}
                    for r in self.hard_rules
                ],
            },
            "robustness": _robustness(cand.mc) if cand is not None and cand.mc else None,
            "confidence": None,
            "assumptions": [
                "Live twin: the orders change the ground truth once the station masters acknowledge them.",
                f"Planner: {self.planner_name}.",
            ],
            "live": {
                "rec_id": rec_id,
                "status": str(rec.status),
                "authored_by": option.authored_by,
                "valid_until_s": rec.valid_until,
                "warn": list(verdict.warn),
                "fail": list(verdict.fail),
                "kpi_delta": delta,
                "orders": orders,
                "follow_up": loop.follow_up.get(rec_id),
                "holds": [
                    {"run_id": a.run_id, "station": a.station, "until_s": a.until_s}
                    for a in option.actions
                    if a.kind == "hold_until"
                ],
            },
        }

    def _proposed(
        self, cand: Any, trains: Sequence[str], actions: Sequence[PlanAction]
    ) -> dict[str, list[list[float]]]:
        """The proposed lines of the option's trains: from now, through the plan's departures (and holds)."""
        if cand is None:
            return {}
        made = cand.decisions if cand.g1 is None else cand.g3.departures
        out: dict[str, list[list[float]]] = {}
        held = {
            (token(a.run_id), a.station): a.until_s for a in actions if a.kind == "hold_until" and a.until_s
        }
        for d in made:
            rid = self.rid(d.run_id)
            if rid not in trains or d.dep_s < self.now_s or d.station not in self.layout.ops:
                continue
            dep = held.get((token(d.run_id), d.station), d.dep_s)
            out.setdefault(rid, []).append([round(dep), round(self.layout.km(d.station), chart.KM_DIGITS)])
        for rid, pts in out.items():
            pts.sort()
            sent = self._sent.get(rid)
            if sent:
                pts.insert(0, list(sent[-1]))
        return out

    def _impacts(self, cand: Any, trains: Sequence[str]) -> list[dict[str, Any]]:
        """Per train of the option: how much later than doing nothing (BL-0) the plan makes it, weighted."""
        later = cand.later_min if cand is not None else {}
        rows = []
        for rid in trains:
            klass = self._class.get(rid, chart.FREIGHT_CLASS)
            booked = self._booked.get(rid) or [[0, 0]]
            delta_s = float(later.get(rid, later.get(token(rid), 0.0))) * SECONDS_PER_MIN
            exit_before = booked[-1][0] + self._delay.get(rid, 0.0)
            rows.append(
                {
                    "id": rid,
                    "name": rid,
                    "class": klass,
                    "weight": self.weights.get(klass, 1.0),
                    "delta_s": round(delta_s),
                    "exit_before_s": round(exit_before),
                    "exit_after_s": round(exit_before + delta_s),
                }
            )
        return sorted(rows, key=lambda r: (-r["weight"] * abs(r["delta_s"]), r["id"]))

    # ------------------------------------------------------------------ KPIs
    def kpis(self) -> dict[str, Any]:
        recs = self.loop.lc.recs.values()
        orders = self.loop.executor.orders.values()
        running = self.sim.positions()
        delays = [self._delay.get(p.run_id, 0.0) / SECONDS_PER_MIN for p in running]
        weighted = sum(
            self.weights.get(self._class.get(p.run_id, chart.FREIGHT_CLASS), 1.0) * max(0.0, d)
            for p, d in zip(running, delays, strict=True)
        )
        view = self.loop._view

        def count(*statuses: Status) -> int:
            return sum(1 for r in recs if r.status in statuses)

        return {
            "now_s": self.now_s,
            "trains_running": len(running),
            "trains_done": sum(1 for t in self.sim.trains if t.status == "done"),
            "mean_delay_min": round(sum(delays) / len(delays), 1) if delays else 0.0,
            "max_delay_min": round(max(delays, default=0.0), 1),
            "weighted_delay_min": round(weighted, 1),
            "conflicts": len(view.conflicts) if view is not None else 0,
            "alerts": len(self.loop.alert_log.manager.notifications),
            "cards_open": sum(1 for c in self.cards if self.card_status(c) == "open"),
            "presented": count(*OPEN),
            "accepted": sum(1 for r in recs if r.decided),
            "rejected": count(Status.REJECTED),
            "in_force": count(*COMMITTED),
            "completed": count(Status.COMPLETED),
            "diverged": count(Status.DIVERGED),
            "superseded": count(Status.SUPERSEDED),
            "expired": count(Status.EXPIRED),
            "orders_issued": len(self.loop.executor.orders),
            "orders_acknowledged": sum(1 for o in orders if o.status == "ACKNOWLEDGED"),
            "orders_declined": sum(1 for o in orders if o.status == "DECLINED"),
            "cycles": len(self.loop.cycles),
            "last_cycle_wall_s": self.loop.cycles[-1].wall_s if self.loop.cycles else None,
            "incidents": len(self.incidents),
            "simulations": self.dss.feed.simulations,
        }

    # ------------------------------------------------------------------ actions
    def handle(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        """A client action; the ``result`` message. Errors are results with ``ok`` false, never raised."""
        action = str(msg.get("action", ""))
        try:
            detail = getattr(self, f"_do_{action}")(msg) if action in ACTIONS else None
            if detail is None:
                return _result(action, False, f"unknown action {action!r}")
            return {"type": "result", "action": action, "ok": True, **detail}
        except (TransitionError, KeyError, ValueError, TypeError) as e:
            return _result(action, False, f"{type(e).__name__}: {e}")

    def _wait_for_next(self) -> None:
        """Pause for the next card of a new decision still open; run on once none is left."""
        self.waiting = [c for c in self.waiting if self._card_open(c)]
        if self.waiting:
            if self.paused_for != self.waiting[0]:
                self._event(
                    "clock",
                    f"paused: {self.waiting[0]} waits for the controller ({len(self.waiting)} waiting)",
                )
            self.paused, self.paused_for = True, self.waiting[0]
        elif self.paused_for is not None:  # the controller decided them all: the trains are seen to react
            self.paused, self.paused_for = False, None

    def _card_open(self, card_id: str) -> bool:
        card = next((c for c in self.cards if c.id == card_id), None)
        return card is not None and self.card_status(card) == "open"

    def _resume_after_decision(self) -> None:
        """The controller decided: pause for the next waiting card, or run on."""
        if self.paused_for is not None:
            self._wait_for_next()

    def _do_accept(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        rec_id = str(msg["rec_id"])
        verdict = self.loop.executor.verdicts[rec_id]
        reason = msg.get("reason") or (WARN_REASON if verdict.warn else None)
        self.loop.refresh(rec_id)  # the controller decides on the state as it is now
        status = self.loop.accept(rec_id, CONTROLLER, warn_reason=reason)
        issued = [self.loop.executor.orders[o].text for o in self.loop.executor.current.get(rec_id, [])]
        self._event("decision", f"accepted {rec_id}: {status}")
        self._resume_after_decision()
        detail = f"{rec_id} {status}" + (f": {len(issued)} order(s) issued" if issued else "")
        return {"rec_id": rec_id, "status": str(status), "orders": issued, "detail": detail}

    def _do_reject(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        code, note = str(msg.get("reason_code", "")), str(msg.get("note", ""))
        if "card_id" in msg:
            card = next(c for c in self.cards if c.id == msg["card_id"])
            targets = [r for r in card.rec_ids if self.loop.lc.recs[r].status in OPEN]
        else:
            targets = [str(msg["rec_id"])]
        if not targets:
            raise ValueError("nothing open to reject")
        for rec_id in targets:
            self.loop.reject(rec_id, code, CONTROLLER, note)
        self._event("decision", f"rejected {', '.join(targets)}: {code} {note}".strip())
        self._resume_after_decision()
        return {
            "rec_ids": targets,
            "status": str(Status.REJECTED),
            "detail": f"rejected {', '.join(targets)}",
        }

    def _do_modify(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        """Hold a train of the option until another time; checked (FR-OPT-16), then presented."""
        rec_id, run_id, station = str(msg["rec_id"]), str(msg["run_id"]), str(msg["station"])
        until_s = float(msg["until_s"])
        if until_s < self.now_s:
            raise ValueError("the hold ends before now")
        original = self.loop.executor.options[rec_id]
        if self.loop.lc.recs[rec_id].status not in OPEN:
            raise ValueError(f"{rec_id} is {self.loop.lc.recs[rec_id].status}, not open")
        actions = [a for a in original.actions if not (a.run_id == run_id and a.station == station)]
        actions.append(PlanAction(kind="hold_until", run_id=run_id, station=station, until_s=until_s))
        check = self._check_hold(run_id, station, until_s)
        if check["feasible"] is False:
            self._event("decision", f"modify {rec_id} refused: {check['explanation']}")
            return {"rec_id": rec_id, "presented": None, "check": check, "detail": check["explanation"]}
        new_id, verdict = self.loop.present_modified(rec_id, actions, CONTROLLER)
        card_id = self._card_of[rec_id]
        card = next(c for c in self.cards if c.id == card_id)
        card.rec_ids.append(new_id)
        self._card_of[new_id] = card_id
        self._event("decision", f"modified {rec_id} as {new_id} ({check['explanation']})")
        status = str(self.loop.lc.recs[new_id].status)
        return {
            "rec_id": rec_id,
            "presented": new_id,
            "status": status,
            "check": check,
            "fail": verdict.fail,
            "detail": f"{new_id} {status}: {check['explanation']}",
        }

    def _check_hold(self, run_id: str, station: str, until_s: float) -> dict[str, Any]:
        """FR-OPT-16 on the window from now: can the train be held until then? (CP-SAT, named assumptions)."""
        from raildss_orchestrator import modify
        from raildss_twin import displib

        span_s = float(self.cfg["modify_span_min"]) * SECONDS_PER_MIN
        try:
            instance, _ = displib.build_instance(self.world, self.day, self.now_s, self.now_s + span_s)
            m = modify.Modification(kind="hold", run_id=run_id, station=station, time_s=until_s)
            c = modify.check(
                instance,
                [m],
                time_limit_s=float(self.cfg["modify_time_limit_s"]),
                tolerance_s=int(float(self.world.register.value("ver.frozen_tolerance_s"))),
            )
        except (KeyError, ValueError) as e:  # the train is not in the window: nothing to check against
            return {"feasible": None, "explanation": f"not checked ({e})", "conflict": []}
        return {"feasible": c.feasible, "explanation": c.explanation, "conflict": c.conflict}

    def _do_inject(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        kind = str(msg["kind"])
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        start_s = self.now_s + float(msg.get("start_in_min", 0.0)) * SECONDS_PER_MIN
        self._injected += 1
        incident_id = f"LIVE-{self._injected}"
        if kind == "late_train":
            run_id = str(msg["run_id"])
            plan = next(p for p in self.plans if p.run_id == run_id)
            if plan.entry_s <= self.now_s:
                raise ValueError(f"{run_id} has entered already")
            delay_s = float(msg.get("delay_min", self.cfg["late_train_min"])) * SECONDS_PER_MIN
            self.dss.entry_delays[run_id] = self.dss.entry_delays.get(run_id, 0.0) + delay_s
            # the controller is told (a late train is announced by the neighbouring division)
            self.loop.entry_delays = {**self.loop.entry_delays, run_id: self.dss.entry_delays[run_id]}
            record = self._record(incident_id, kind, run_id, None, plan.entry_s, plan.entry_s + delay_s)
            record["linked_trains"] = [run_id]
            self.loop._events.add("disruption")
        else:
            duration_s = float(msg.get("duration_min", self.cfg["inject_duration_min"])) * SECONDS_PER_MIN
            line_no = int(msg["line_no"]) if msg.get("line_no") is not None else None
            incident = Incident(
                incident_id=incident_id,
                kind=kind,  # type: ignore[arg-type]
                start_s=start_s,
                duration_s=duration_s,
                block_id=msg.get("block_id"),
                line_id=msg.get("line_id") or None,
                station=msg.get("station"),
                line_no=line_no,
                speed_kmh=float(msg.get("speed_kmh", self.cfg["tsr_speed_kmh"])) if kind == "tsr" else None,
            )
            self._validate(incident)
            self.dss.incidents.append(incident)
            self.loop.announce_incident(incident)
            where = incident.block_id or f"{incident.station} line {line_no}"
            record = self._record(incident_id, kind, where, incident.line_id, start_s, incident.end_s)
            if incident.block_id is not None:
                b = self.layout.blocks[incident.block_id]
                kms = sorted((self.layout.km(b.from_op), self.layout.km(b.to_op)))
                record["km_from"], record["km_to"] = (round(k, chart.KM_DIGITS) for k in kms)
                record["lines_affected"] = [f"{incident.block_id}/{incident.line_id or 'all lines'}"]
            else:
                km = round(self.layout.km(str(incident.station)), chart.KM_DIGITS)
                record["km_from"] = record["km_to"] = km
                record["lines_affected"] = [f"{incident.station}/line {line_no}"]
        self.incidents.append(record)
        self.loop.recommit()  # the ground truth under the incident from now on
        self._event("disruption", f"{incident_id} injected: {kind} at {record['location']}")
        return {"incident": record, "detail": f"{incident_id}: {kind} at {record['location']}"}

    def _validate(self, incident: Incident) -> None:
        lay = self.layout
        if incident.kind in ("signal_failure", "tsr"):
            if incident.block_id not in lay.blocks:
                raise ValueError(f"unknown block section {incident.block_id!r}")
            lines = {ln.line_id for ln in lay.lines.get(str(incident.block_id), [])}
            if incident.line_id is not None and incident.line_id not in lines:
                raise ValueError(f"{incident.block_id} has no line {incident.line_id!r}")
        elif not any(
            sl.line_no == incident.line_no for sl in lay.station_lines.get(incident.station or "", [])
        ):
            raise ValueError(f"unknown station line {incident.station}/{incident.line_no}")

    def _record(
        self, incident_id: str, kind: str, location: str, line: str | None, start_s: float, end_s: float
    ) -> dict[str, Any]:
        return {
            "id": incident_id,
            "type": kind,
            "cause_code": None,
            "location": location,
            "line": line,
            "km_from": None,
            "km_to": None,
            "start_s": start_s,
            "end_s": end_s,
            "etr_s": end_s,
            "etr_sigma_min": None,
            "etr_source": "LIVE",
            "lines_affected": [],
            "linked_trains": [],
            "single_line_working": False,
            "status": "injected",
            "owner": "controller (live injection)",
            "note": f"injected at {chart_clock(self.now_s)}",
        }

    def _do_pause(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        self.paused, self.paused_for = True, None
        return {"paused": True, "detail": "paused"}

    def _do_resume(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        """Run on: the cards still waiting stay open until they expire or a newer plan supersedes them."""
        self.paused, self.paused_for, self.waiting = False, None, []
        return {"paused": False, "detail": "running"}

    def _do_speed(self, msg: Mapping[str, Any]) -> dict[str, Any]:
        speed = float(msg["speed"])
        if not math.isfinite(speed) or speed <= 0:
            raise ValueError("speed must be positive")
        self.speed = min(speed, float(self.cfg["max_speed"]))
        return {"speed": self.speed, "detail": f"speed x{self.speed:g}"}


ACTIONS = frozenset({"accept", "reject", "modify", "inject", "pause", "resume", "speed"})


def _result(action: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"type": "result", "action": action, "ok": ok, "detail": detail}


def _robustness(mc: Mapping[str, float]) -> dict[str, Any]:
    return {
        k: mc[k]
        for k in ("p_hard", "p_deadlock", "weighted_p10", "weighted_p90", "weighted_mean", "n")
        if k in mc
    }


def chart_clock(t_s: float) -> str:
    return (dt.datetime.min + dt.timedelta(seconds=max(0.0, t_s))).strftime("%H:%M")
