"""Meso-level movement simulator, policy BL-0 (spec FR-TWIN-10/12/14, §12.2; issue #20).

A SimPy discrete-event simulation of one day on the published network ``KTV-PSA-2025-08-r2``:

* **Unit resources.** On VZM-PSA (absolute block) a COA block line is one resource; on KTV-VZM
  (automatic block) each synthetic sub-block of a line is one. Station lines are resources too. A
  block's line is shared by both directions of the block id (see :mod:`raildss_twin.layout`).
* **Movement.** A train holds its station line, asks for a block line (reception and despatch only
  along Connections edges), and when it has one runs the block in the calibrated running time. The
  line it left is released a clearing time later, (train length + adequate distance) over the
  clearing speed, so a block is free only after the previous train clears plus adequate distance.
* **BL-0.** Booked order, first come first served: SimPy queues are FIFO; a train takes the nearest
  free permitted line (platform, then main, then loop; the own-direction block line before MID).
  Passenger trains never leave a stop before the booked departure; freight never stops by plan.
* **Rules enforced** (FR-TWIN-10; issues #51, #101; :data:`ENFORCED_RULES`): absolute block on VZM-PSA
  and one train per sub-block on KTV-VZM, line clear only after the previous train has cleared plus
  adequate distance, reception and despatch only along Connections edges, station-line capacity, the
  direction gate of a reversible line, booked departures, and **CSR**: a train is never received on a
  station line shorter than itself (wherever it might stand or be held), the refusal is logged in
  :attr:`Sim.refusals` with its reason. Every station has a line that fits the longest train.
* **Deadlocks** are detected (a set of waiting trains whose every wanted resource is held by a
  member) and reported with their location; they are never hidden.
* **Ground truth.** Every state, occupancy, route / signal and delay record is an
  :class:`EventEnvelope` for ``gt.*`` (evaluation only, FR-TWIN-14), hashed in emission order; the
  same plans and seed give the same hash.

Stochastic perturbations, the observation model, the injector and the station-master agents are M1.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import math
import uuid
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import simpy
from pydantic import BaseModel

from raildss_common.envelope import EventEnvelope, EventType
from raildss_params import Register
from raildss_schema.entities import StationLine
from raildss_twin.detention import Detention
from raildss_twin.layout import BlockLine, Layout, pair_key
from raildss_twin.perturb import CAUSE_ENTRY, Perturbations
from raildss_twin.plans import SECONDS_PER_DAY, Node, Plan, Timing

SOURCE = "SIM.TWIN"
SECTION = "KTV-PSA"
KMH_PER_MPS = 3.6
SECONDS_PER_HOUR = 3600
M_PER_KM = 1000


def token(run_id: str) -> str:
    """Run ids of freight loads contain a space; the envelope allows none."""
    return run_id.replace(" ", "_")


Sink = Callable[[str, EventEnvelope], None]
Proc = Generator[Any, Any, Any]


class StuckTrain(BaseModel):
    run_id: str
    kind: str
    location: str
    waiting_for: str | None
    held: list[str]
    blocked_by: list[str]
    reason: str


class TrainPosition(BaseModel):
    """Where a train that is running is at one instant: on a block (``block`` set), or at a station."""

    run_id: str
    kind: str
    status: str
    station: str  # the station it is at, or has just left
    block: str | None  # COA block it is on, in its direction of travel (e.g. ``KUK-VZM``)
    towards: str | None  # the block's far station
    km: float
    held: list[str]  # unit resources it occupies


# Rules the movement simulator enforces, by the catalogue rule that audits them (spec §9.2, FR-VER-12).
ENFORCED_RULES: dict[str, str] = {
    "VER-BLK-01": "one train per absolute-block line (VZM-PSA)",
    "VER-HDW-01": "one train per automatic sub-block (KTV-VZM)",
    "VER-BLK-02": "line clear only after the previous train has cleared plus adequate distance",
    "VER-BLK-04": "a reversible line is entered only when empty or running the same way",
    "VER-CON-01": "reception and despatch only along Connections edges",
    "VER-CAP-02": "station-line capacity",
    "VER-XNG-02": "no train is received on a station line shorter than itself (CSR)",
    "VER-PLN-01": "no passenger departure before the booked time",
}


@dataclass
class Directives:
    """What a candidate plan tells the twin to do differently from BL-0 (G3 sandbox, FR-TWIN-16).

    ``holds``: (run id, station) -> do not despatch the train from that station before this time.
    ``lines``: (run id, station) -> receive the train on this station line. A line the rules do not
    permit is not taken: the refusal is logged in :attr:`Sim.directive_refusals` and BL-0 chooses.
    """

    holds: dict[tuple[str, str], float] = field(default_factory=dict)
    lines: dict[tuple[str, str], int] = field(default_factory=dict)
    from_s: float = 0.0  # the fork time: decisions before it are history and are not changed
    # greedy dispatcher (issue #75): request priority per run id (lower is served first; ties by arrival),
    # closed segment lines (single-line working) and closed exits (boundary acceptance windows)
    priority: dict[str, int] = field(default_factory=dict)
    closures: list[Closure] = field(default_factory=list)
    exit_windows: dict[str, list[tuple[float, float]]] = field(default_factory=dict)
    # scripted late entries (scenario entry_delay, FR-SCN-02): run id -> seconds late at the first station
    entry_delays: dict[str, float] = field(default_factory=dict)
    # incidents the planner knows of (TSR, loop out of use, signal failure, ...: injector disruptions,
    # issue #155): the run applies them with the injector, as the ground truth does
    incidents: list[Any] = field(default_factory=list)
    # short-terminations and cancellations (issue #156, FR-OPT-11): run id -> station where the train ends
    # its run (from the fork on); at its first station the train does not enter (cancelled)
    terminations: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Closure:
    """A segment line (``line_id`` None: every line) closed for maintenance from ``start_s`` to ``end_s``."""

    segment: str  # pair key of the block's two stations
    line_id: str | None
    start_s: float
    end_s: float


@dataclass(frozen=True)
class Restriction:
    """A speed limit on a block line for a while (TSR, degraded working after a signal failure)."""

    segment: str  # pair key of the block's two stations
    line_id: str | None  # None: every line of the segment
    start_s: float
    end_s: float
    kmh: float
    extra_s: float = 0.0  # a wait for written authority on entering the block (paper line clear)


class Refusal(BaseModel):
    time_s: float
    run_id: str
    station: str
    line: int
    rule: str
    reason: str


class Crossing(BaseModel):
    """A train that stood at a station because the single line ahead was worked the other way (FR-TWIN-18)."""

    time_s: float
    run_id: str
    station: str
    line: int | None  # the station line it stood on
    gate: str  # the single line it waited for


class Deadlock(BaseModel):
    time_s: float
    trains: list[StuckTrain]


class RunReport(BaseModel):
    network_version: str
    scenario_id: str
    seed: int
    planned: int
    entered: int
    exited: int
    in_progress: int
    stuck: list[StuckTrain]
    deadlocks: list[Deadlock]
    unsupported: list[dict[str, str]]
    csr_refused: int  # station lines refused because the train is longer than their CSR
    rules: list[str]  # catalogue ids of the rules the simulator enforces
    events: dict[str, int]
    trace_hash: str
    sim_end_s: float
    wall_s: float = 0.0
    terminated: int = 0  # short-terminated or cancelled by a directive (issue #156)

    @property
    def completed(self) -> bool:
        """Every planned train entered and exited (or ended its run where a directive said), none is stuck,
        no deadlock."""
        return self.exited + self.terminated == self.planned and not self.stuck and not self.deadlocks


@dataclass
class Train:
    plan: Plan
    status: str = "pending"  # pending | running | waiting | dwelling | done | stuck
    op: str = ""
    block: str | None = None
    held: dict[str, Any] = field(default_factory=dict)  # resource label -> request
    gated: dict[str, str] = field(default_factory=dict)  # resource label -> reversible line it belongs to
    claims: dict[str, int] = field(default_factory=dict)  # reversible line -> claims (held or requested)
    waiting_gates: list[str] = field(
        default_factory=list
    )  # reversible lines it waits to be free of oncoming traffic
    waiting: list[tuple[str, simpy.Resource]] | None = None
    segment: tuple[float, float, float, float] | None = None  # t0, t1, km0, km1
    km: float = 0.0
    stood: bool = False
    line: BlockLine | None = None  # the block line it is running on
    stuck_reason: str = ""
    exit_s: float | None = None
    entered: bool = False
    terminated: bool = False  # short-terminated or cancelled (issue #156)


class Option(NamedTuple):
    """One resource a train may take: label, capacity and, for a reversible line, its direction gate."""

    label: str
    capacity: int = 1
    gate: str = ""
    direction: str = ""


class NoRouteError(RuntimeError):
    """No Connections edge permits the move (the train is reported stuck)."""


class Sim:
    def __init__(
        self,
        layout: Layout,
        timing: Timing,
        register: Register,
        plans: list[Plan],
        day: dt.date,
        *,
        origin: dt.datetime,
        scenario_id: str,
        seed: int,
        sink: Sink | None = None,
        env: simpy.Environment | None = None,
        until_s: float | None = None,
        keep_events: bool = False,
        directives: Directives | None = None,
        perturb: bool = False,
    ) -> None:
        self.register = register
        cfg = register.value("twin.sim")
        self.state_period = float(cfg["state_period_s"])
        self.min_dwell = float(cfg["min_dwell_s"])
        self.clearing_mps = float(cfg["clearing_speed_kmh"]) / KMH_PER_MPS
        self.exit_clear = float(cfg["exit_clear_s"])
        self.hold_stand_s = float(cfg["hold_stand_s"])
        self.grace_s = float(cfg["horizon_grace_h"]) * SECONDS_PER_HOUR
        self.monitor_every = max(1, round(float(cfg["monitor_period_s"]) / self.state_period))
        self.adequate_m = float(register.value("block.adequate_distance_m.macls"))
        self.layout, self.timing = layout, timing
        self.env = env or simpy.Environment()
        self.origin, self.day, self.scenario_id, self.seed = origin, day, scenario_id, seed
        # FR-TWIN-11: seeded entry delays and run-time / dwell noise; off gives the nominal baseline.
        self.pert = Perturbations(register, seed) if perturb else None
        # issue #233 (Monte Carlo G3): perturb only the legs and dwells that start from this time; entry
        # delays stay as they were (a replay forked at a cycle's time and one from midnight agree)
        self.pert_from_s = 0.0
        self.detention = Detention(register, seed)  # freight halts from the K1 dwell statistics (#145)
        self.sink = sink
        self.trains = [Train(p) for p in plans]
        self.resources: dict[str, simpy.PriorityResource] = {}
        self.owner: dict[Any, Train] = {}
        self.gates: dict[str, tuple[str, set[str]]] = {}
        self._gate_events: dict[str, simpy.Event] = {}
        self.seq = 0
        self.hash = hashlib.sha256()
        self.counts: dict[str, int] = {}
        self.events: list[EventEnvelope] = []
        self.keep_events = keep_events
        self.occupancy_log: list[tuple[float, str, str, bool]] = []
        self.deadlocks: list[Deadlock] = []
        self._deadlock_seen: set[frozenset[str]] = set()
        self.refusals: list[Refusal] = []
        self.restrictions: list[Restriction] = []  # speed limits from incidents (TSR, signal failure)
        self.stalls: dict[str, tuple[float, float]] = {}  # run id -> (from, to): loco failure
        # power off over block segments (OHE block or trip, issue #147): a train running there stops
        self.zone_stalls: list[tuple[frozenset[str], float, float]] = []
        # crew out of hours (issue #147): (run id, station) -> (from, to) the train cannot leave
        self.crew_holds: dict[tuple[str, str], tuple[float, float]] = {}
        # Temporary single-line working (FR-TWIN-18): the working line of a segment is a reversible line,
        # and against its own direction a train uses the Connections of the blocked line (the crossover).
        self.reversible: dict[str, int] = {}  # physical line key -> windows making it reversible
        self.borrowed: dict[
            tuple[str, str], tuple[str, str]
        ] = {}  # (block, working line) -> (block, blocked)
        # Connections of a borrowed line, kept after the window for a train still on it: only a train that
        # borrowed the line can be on a working line against its own direction.
        self.borrow_connections: dict[tuple[str, str], tuple[str, str]] = {}
        self.slw_log: list[tuple[str, str]] = []  # (block id, blocked line id) per single-line working
        # single-line working windows (issue #151): [block id, blocked line id, start s, end s (inf: still)]
        self.slw_windows: list[list[Any]] = []
        self.crossings: list[Crossing] = []
        self.directives = directives or Directives()
        self.directive_refusals: list[Refusal] = []
        last_plan = max((t.plan.nodes[-1].dep for t in self.trains), default=0.0)
        self.windowed = until_s is not None
        self.until_s = until_s if until_s is not None else max(last_plan, SECONDS_PER_DAY) + self.grace_s
        self.stop = self.env.event()
        self.pending = len(self.trains)
        # Forking a run at a time (issue #213): when each directive was last consulted, so a fork can tell
        # whether a plan's directives would have changed anything before it. (run id, station) -> time:
        self.reached: dict[tuple[str, str], float] = {}  # the train reached the station (terminations)
        self.line_at: dict[tuple[str, str], float] = {}  # its station line was chosen (line directives)
        self.hold_at: dict[tuple[str, str], float] = {}  # its departure hold was checked (hold directives)
        self.lines_kept: list[bytes] | None = None  # the hashed lines, kept by a fork template (rescope)
        self.grid_s: tuple[float, ...] = ()  # extra stop times a fork template can finish at
        self._started = False

    # ------------------------------------------------------------------ events
    def emit(
        self,
        topic: str,
        etype: EventType,
        train: Train | None,
        payload: dict[str, Any],
        km: float | None = None,
        ne_id: str | None = None,
        source: str = SOURCE,
    ) -> None:
        self.seq += 1
        when = self.origin + dt.timedelta(seconds=self.env.now)
        event = EventEnvelope(
            event_id=uuid.uuid5(
                uuid.NAMESPACE_URL, f"raildss-twin/{self.seed}/{self.scenario_id}/{self.seq}"
            ),
            event_type=etype,
            schema_version="1.0",
            source=source,
            section_id=SECTION,
            network_version=self.layout.network_version,
            scenario_id=self.scenario_id,
            seq=self.seq,
            event_time=when,
            train_run_id=token(train.plan.run_id) if train else None,
            location=({"km": km, "ne_id": ne_id} if km is not None else None),  # type: ignore[arg-type]
            payload=payload,
        )
        line = topic.encode("utf-8") + b"\0" + event.to_json() + b"\n"
        self.hash.update(line)
        if self.lines_kept is not None:
            self.lines_kept.append(line)
        self.counts[topic] = self.counts.get(topic, 0) + 1
        if self.keep_events:
            self.events.append(event)
        if self.sink is not None:
            self.sink(topic, event)

    # ------------------------------------------------------------------ resources
    def resource(self, label: str, capacity: int = 1) -> simpy.PriorityResource:
        r = self.resources.get(label)
        if r is None:
            r = self.resources[label] = simpy.PriorityResource(
                self.env, capacity
            )  # equal priorities: FIFO; incidents go first (#53)
        return r

    def _granted(self, t: Train, opt: Option, req: Any) -> None:
        label = opt.label
        t.held[label] = req
        if opt.gate:
            t.gated[label] = opt.gate  # the gate was claimed when the request was made
        self.owner[req] = t
        self.occupancy_log.append((self.env.now, label, t.plan.run_id, True))
        self.emit("gt.occupancy", EventType.TDS_OCCUPANCY, t, {"tds_id": label, "occupied": True})

    def release(self, t: Train, label: str) -> None:
        req = t.held.pop(label, None)
        if req is None:
            return
        self.owner.pop(req, None)
        self.resources[label].release(req)
        gate = t.gated.pop(label, None)
        if gate:
            self._unclaim(t, gate)
        self.occupancy_log.append((self.env.now, label, t.plan.run_id, False))
        self.emit("gt.occupancy", EventType.TDS_OCCUPANCY, t, {"tds_id": label, "occupied": False})

    def release_later(self, t: Train, labels: list[str], delay: float) -> None:
        if not labels:
            return
        if delay <= 0:
            for label in labels:
                self.release(t, label)
            return

        def later() -> Proc:
            yield self.env.timeout(delay)
            for label in labels:
                self.release(t, label)

        self.env.process(later())

    def clearing_s(self, t: Train) -> float:
        return (t.plan.template.length_m + self.adequate_m) / self.clearing_mps

    def _claim(self, t: Train, opt: Option) -> None:
        """Reserve the direction of a reversible line. Call in the same step as the gate check and request,
        so a train at the same instant sees the claim; the check itself is :meth:`gate_ok`."""
        if not opt.gate:
            return
        assert self.gate_ok(opt)
        _, users = self.gates.setdefault(opt.gate, (opt.direction, set()))
        users.add(t.plan.run_id)
        t.claims[opt.gate] = t.claims.get(opt.gate, 0) + 1

    def _unclaim(self, t: Train, gate: str) -> None:
        left = t.claims[gate] - 1
        if left:
            t.claims[gate] = left
            return
        del t.claims[gate]
        users = self.gates[gate][1]
        users.discard(t.plan.run_id)
        if not users:
            del self.gates[gate]
            ev = self._gate_events.pop(gate, None)
            if ev is not None and not ev.triggered:
                ev.succeed()

    def gate_ok(self, opt: Option) -> bool:
        """A reversible line (MID) may be entered only if it is empty or runs the same way."""
        if not opt.gate:
            return True
        state = self.gates.get(opt.gate)
        return state is None or state[0] == opt.direction

    def gate_event(self, gate: str) -> simpy.Event:
        ev = self._gate_events.get(gate)
        if ev is None or ev.triggered:
            ev = self._gate_events[gate] = self.env.event()
        return ev

    def acquire(self, t: Train, options: list[Option]) -> Proc:
        """BL-0: take the first free permitted option, else wait for any. Returns its index.

        The direction of a reversible line is claimed in the same step as the check and the request, never
        after the process resumes, so two trains at the same instant cannot both enter it in opposite
        directions. A claim that is not used (cancelled or surplus request) is given back.
        """
        previous = t.status
        while True:
            for i, opt in enumerate(options):
                r = self.resource(opt.label, opt.capacity)
                if r.count < r.capacity and self.gate_ok(opt):
                    self._claim(t, opt)
                    req = r.request(priority=self._priority(t))
                    yield req
                    self._granted(t, opt, req)
                    t.waiting, t.waiting_gates, t.status = None, [], previous
                    return i
            t.stood = True
            t.status = "waiting"
            eligible = [(i, o) for i, o in enumerate(options) if self.gate_ok(o)]
            blocked = [o for o in options if not self.gate_ok(o)]
            for o in blocked:
                if (
                    o.gate in self.reversible and t.op
                ):  # a crossing: stand at the station for the opposing train
                    line = next((int(k.split("/")[-1]) for k in t.held if k.startswith(f"SL:{t.op}/")), None)
                    if not any(c.run_id == t.plan.run_id and c.station == t.op for c in self.crossings):
                        self.crossings.append(
                            Crossing(
                                time_s=self.env.now,
                                run_id=t.plan.run_id,
                                station=t.op,
                                line=line,
                                gate=o.gate,
                            )
                        )
            t.waiting = [(o.label, self.resource(o.label, o.capacity)) for _, o in eligible]
            t.waiting_gates = sorted({o.gate for o in blocked})
            requests = []
            for _, o in eligible:
                self._claim(t, o)
                requests.append(self.resource(o.label, o.capacity).request(priority=self._priority(t)))
            wakers = [self.gate_event(o.gate) for o in blocked]
            yield simpy.AnyOf(self.env, [*requests, *wakers])
            granted = [k for k, rq in enumerate(requests) if rq.triggered]
            keep = granted[0] if granted else None
            for k, rq in enumerate(requests):
                if k == keep:
                    continue
                other = eligible[k][1]
                if rq.triggered:
                    self.resource(other.label, other.capacity).release(rq)
                else:
                    rq.cancel()
                if other.gate:
                    self._unclaim(t, other.gate)
            t.waiting, t.waiting_gates = None, []
            if keep is not None:
                i, opt = eligible[keep]
                self._granted(t, opt, requests[keep])
                t.status = previous
                return i

    # ------------------------------------------------------------------ station and block lines
    def refuse_short_lines(self, t: Train, op: str, cands: list[StationLine]) -> list[StationLine]:
        """VER-XNG-02: a train may stand or be held on any line it is received on, so a line whose CSR is
        shorter than the train is refused (and the refusal logged), not just avoided at booked stops."""
        length = t.plan.template.length_m
        keep = []
        for sl in cands:
            if sl.csr_m is not None and sl.csr_m < length:
                self.refusals.append(
                    Refusal(
                        time_s=self.env.now,
                        run_id=t.plan.run_id,
                        station=op,
                        line=sl.line_no,
                        rule="VER-XNG-02",
                        reason=f"CSR {sl.csr_m:.0f} m is shorter than the train ({length:.0f} m)",
                    )
                )
            else:
                keep.append(sl)
        return keep

    def directed_line(
        self, t: Train, op: str, permitted: list[StationLine], fitting: list[StationLine]
    ) -> list[StationLine]:
        """Apply a plan's line choice at ``op``. A line the rules forbid is refused and logged (G3)."""
        self.line_at.setdefault((t.plan.run_id, op), self.env.now)
        want = self.directives.lines.get((t.plan.run_id, op))
        if want is None or self.env.now < self.directives.from_s:
            return fitting
        chosen = [sl for sl in fitting if sl.line_no == want]
        if chosen:
            return chosen
        too_short = any(sl.line_no == want for sl in permitted)
        self.directive_refusals.append(
            Refusal(
                time_s=self.env.now,
                run_id=t.plan.run_id,
                station=op,
                line=want,
                rule="VER-XNG-02" if too_short else "VER-CON-01",
                reason=(
                    f"planned line {want} at {op} is shorter than the train"
                    if too_short
                    else f"planned line {want} at {op} is not permitted for this move (Connections, direction"
                    " or traffic kind)"
                ),
            )
        )
        return fitting

    def station_candidates(
        self,
        t: Train,
        node: Node,
        incoming: BlockLine | None,
        hop: tuple[str, str] | None,
        stands: bool,
        crossing: bool = False,
    ) -> list[StationLine]:
        direction = self.layout.direction(*hop) if hop else None
        passenger = t.plan.kind == "passenger"
        nxt = self.layout.block_by_pair[hop] if hop else None
        out: list[StationLine] = []
        for sl in self.layout.station_lines.get(node.op, []):
            if sl.kind not in ("main", "loop") or sl.status != "in_use":
                continue
            if not (sl.passenger_ok if passenger else sl.goods_ok):
                continue
            if incoming is not None and self.connection_of(incoming) not in self.layout.receive.get(
                (node.op, sl.line_no), set()
            ):
                continue
            if nxt is not None and direction is not None:
                sends = self.layout.send.get((node.op, sl.line_no), set())
                if not any(self.connection_of(ln) in sends for ln in self.usable_lines(nxt.id, direction)):
                    continue
            out.append(sl)

        def rank(sl: StationLine) -> tuple[int, int]:
            if crossing:  # a train that will stand for an opposing train takes a loop, not the main line
                order = 0 if sl.kind == "loop" else 1
            elif passenger and stands:
                order = 0 if sl.platform else 1 if sl.kind == "main" else 2
            else:
                order = 0 if sl.kind == "main" else 1
            return (order, sl.line_no)

        return sorted(out, key=rank)

    # ------------------------------------------------------------------ temporary single-line working
    def slw_begin(self, block_id: str, blocked_line_id: str) -> list[str]:
        """Start single-line working of the segment of ``block_id`` with ``blocked_line_id`` out of use: the
        other absolute-block lines become reversible; where a direction has no line of its own left, its
        trains use the working line with the Connections of the blocked line. Returns the keys to end."""
        segment = pair_key(*(self.layout.blocks[block_id].from_op, self.layout.blocks[block_id].to_op))
        self.slw_log.append((block_id, blocked_line_id))
        self.slw_windows.append([block_id, blocked_line_id, self.env.now, math.inf])
        keys: list[str] = []
        for b in self.layout.blocks.values():
            if pair_key(b.from_op, b.to_op) != segment:
                continue
            lines = self.layout.lines[b.id]
            blocked = next((ln for ln in lines if ln.line_id == blocked_line_id), None)
            working = [ln for ln in lines if ln.line_id != blocked_line_id and ln.system != "AUTO"]
            if blocked is None or not working:
                continue
            own = [
                ln for ln in lines if ln.line_id != blocked_line_id and ln.direction in (b.direction, "BOTH")
            ]
            for ln in working:
                self.reversible[ln.key] = self.reversible.get(ln.key, 0) + 1
                keys.append(ln.key)
                if not own and blocked.direction in (b.direction, "BOTH"):
                    self.borrowed[(b.id, ln.line_id)] = (b.id, blocked.line_id)
                    self.borrow_connections[(b.id, ln.line_id)] = (b.id, blocked.line_id)
        return keys

    def slw_end(self, block_id: str, blocked_line_id: str, keys: list[str]) -> None:
        for w in self.slw_windows:
            if w[0] == block_id and w[1] == blocked_line_id and w[3] == math.inf:
                w[3] = self.env.now
                break
        for key in keys:
            self.reversible[key] -= 1
            if not self.reversible[key]:
                del self.reversible[key]
        block = self.layout.blocks[block_id]
        segment = pair_key(block.from_op, block.to_op)
        for (bid, working), (_, blocked) in list(self.borrowed.items()):
            b = self.layout.blocks[bid]
            if pair_key(b.from_op, b.to_op) == segment and blocked == blocked_line_id:
                del self.borrowed[(bid, working)]

    def connection_of(self, ln: BlockLine) -> tuple[str, str]:
        """The (block, line) whose Connections edges a move onto ``ln`` follows."""
        return self.borrow_connections.get((ln.block_id, ln.line_id), (ln.block_id, ln.line_id))

    def usable_lines(self, block_id: str, direction: str) -> list[BlockLine]:
        out = self.layout.lines_for(block_id, direction)
        for (bid, lid), _ in self.borrowed.items():
            if bid == block_id and all(ln.line_id != lid for ln in out):
                out.append(next(ln for ln in self.layout.lines[bid] if ln.line_id == lid))
        return out

    def must_cross(self, hop: tuple[str, str]) -> bool:
        """Is every single line ahead worked the other way or occupied, so the train will have to stand?"""
        if not self.reversible:
            return False
        block = self.layout.block_by_pair[hop]
        singles = [
            ln for ln in self.usable_lines(block.id, self.layout.direction(*hop)) if ln.key in self.reversible
        ]
        return bool(singles) and all(
            not self.gate_ok(Option("", 1, ln.key, block.direction)) for ln in singles
        )

    def block_options(self, t: Train, a: str, b: str, sl: StationLine) -> list[BlockLine]:
        block = self.layout.block_by_pair[(a, b)]
        direction = self.layout.direction(a, b)
        sends = self.layout.send.get((a, sl.line_no), set())
        return [ln for ln in self.usable_lines(block.id, direction) if self.connection_of(ln) in sends]

    # ------------------------------------------------------------------ the train process
    def km_of(self, op: str) -> float:
        return self.layout.km(op)

    def run_train(self, t: Train) -> Proc:
        plan, layout = t.plan, self.layout
        entry_delay = 0.0
        if self.pert is not None and self.pert_from_s <= 0 and plan.timetabled and plan.entry_s >= 0:
            entry_delay = self.pert.entry_delay_s(plan.kind, plan.category, plan.run_id)
        entry_delay += self.directives.entry_delays.get(plan.run_id, 0.0)
        # running at the start of the run (booked to enter before it): decided before a late entry is waited
        # for, so a train entering late enters at its first station, not where its timetable is by then
        # (issue #158: a 31 min late entry put SCN-02's 20830 at VZM)
        running = plan.entry_s < self.env.now
        yield self.env.timeout(max(0.0, plan.entry_s + entry_delay - self.env.now))
        self.pending -= 1
        idx = [i for i, n in enumerate(plan.nodes) if not layout.ops[n.op].is_halt]
        self.reached.setdefault((plan.run_id, plan.nodes[idx[0]].op), self.env.now)
        term = self.directives.terminations.get(plan.run_id)
        if term == plan.nodes[idx[0]].op and plan.entry_s >= self.directives.from_s:
            self._terminate(t, term)  # cancelled: it does not enter the section
            return
        t.entered, t.status = True, "running"
        if entry_delay:
            self.emit(
                "gt.delay",
                EventType.DELAY_RECORD,
                t,
                {
                    "station": plan.nodes[0].op,
                    "kind": "entry",
                    "delay_s": round(entry_delay, 1),
                    "primary": True,
                    "cause_code": CAUSE_ENTRY,
                    "root_incident_id": None,
                },
                self.km_of(plan.nodes[0].op),
                plan.nodes[0].op,
            )
        # A train booked before the start of the day is already running: it resumes inside the block it is
        # on at the start, on the booked plan, instead of entering at a station.
        resume_k = self.resume_hop(plan, idx) if running else None
        incoming: BlockLine | None = None
        incoming_labels: list[str] = []
        try:
            for k, ni in enumerate(idx):
                if resume_k is not None and k < resume_k:
                    continue
                node = plan.nodes[ni]
                self.reached.setdefault((plan.run_id, node.op), self.env.now)
                ends = node.op == self.directives.terminations.get(plan.run_id) and (
                    self.env.now >= self.directives.from_s
                )
                last = k == len(idx) - 1 or ends
                if resume_k == k and not last:
                    incoming = yield from self._resume_in_block(t, k, idx)
                    incoming_labels = [lab for lab in t.held if lab.startswith(("BL:", "SB:"))]
                    resume_k = None
                    continue
                resume_k = None
                hop = None if last else (node.op, plan.nodes[idx[k + 1]].op)
                t.op, t.block, t.segment, t.km = node.op, None, None, self.km_of(node.op)
                # ---- reception: take a station line, then release the block it came by
                # a freight train detained here (crew change, path wait, long halt; issue #145) stands
                detain = (
                    self.detention.seconds(plan.run_id, node.op)
                    if plan.kind == "freight" and 0 < k < len(idx) - 1
                    else 0.0
                )
                stands = node.stop or last or detain > 0
                crossing = hop is not None and self.must_cross(hop)
                cands = self.station_candidates(t, node, incoming, hop, stands, crossing)
                if not cands:
                    raise NoRouteError(f"no station line at {node.op} permits the move")
                permitted = cands
                cands = self.refuse_short_lines(t, node.op, cands)
                if not cands:
                    raise NoRouteError(f"no station line at {node.op} is long enough for the train")
                cands = self.directed_line(t, node.op, permitted, cands)
                if detain:  # it takes a loop if one is free (loops first), and halts only on a loop
                    cands = sorted(cands, key=lambda sl: sl.kind != "loop")  # stable: loops first
                i = yield from self.acquire(
                    t, [Option(f"SL:{node.op}/{sl.line_no}", sl.capacity_trains) for sl in cands]
                )
                sl = cands[i]
                if sl.kind != "loop":  # received on a main line: it goes on, off the main lines only (#145)
                    detain = 0.0
                self.emit(
                    "gt.signal",
                    EventType.ROUTE_SET,
                    t,
                    {"station": node.op, "line": sl.line_no, "mode": "receive"},
                    self.km_of(node.op),
                    node.op,
                )
                self.release_later(t, incoming_labels, self.clearing_s(t))
                incoming_labels = []
                arrived = self.env.now
                if plan.timetabled:
                    self._delay(t, node, "arrival", arrived - node.arr)
                if last:
                    t.status = "dwelling"
                    yield self.env.timeout(self.exit_clear)
                    if ends:
                        self._terminate(t, node.op)  # short-terminated: it ends its run here
                    self.release(t, f"SL:{node.op}/{sl.line_no}")
                    t.status = "done"
                    if not ends:
                        t.exit_s = self.env.now
                    return
                # ---- dwell
                if node.stop:
                    t.status = "dwelling"
                    t.stood = True
                    yield self.env.timeout(
                        self._dwell(t, node.op, max(self.min_dwell, node.dep - arrived, 0.0))
                    )
                    t.status = "running"
                if detain:
                    t.status, t.stood = "dwelling", True
                    yield self.env.timeout(detain)
                    t.status = "running"
                self.hold_at.setdefault((plan.run_id, node.op), self.env.now)
                hold = self.directives.holds.get((plan.run_id, node.op))
                # a plan hold (G3) applies to a departure after the fork, also for a train that was ready to
                # leave before the fork (it was queueing): only a hold before the fork is history (#166)
                if hold is not None and hold > self.env.now and hold > self.directives.from_s:
                    # A held train starts from rest; a hold that only rounds the recorded time does not
                    # stop a passing train. It joins the queue for its block line hold_stand_s before the
                    # hold and leaves at the hold, so a replan with frozen decisions keeps the queue order
                    # of the plan they come from (VER-FRZ-01).
                    t.status = "dwelling"
                    t.stood = t.stood or hold - self.env.now >= self.hold_stand_s
                    yield self.env.timeout(max(0.0, hold - self.hold_stand_s - self.env.now))
                    t.status = "running"
                else:
                    hold = None
                crew = self.crew_holds.get((plan.run_id, node.op))
                if crew is not None and crew[0] <= self.env.now < crew[1]:  # the crew ran out of hours here
                    t.status, t.stood = "dwelling", True
                    yield self.env.timeout(crew[1] - self.env.now)
                    t.status = "running"
                if plan.timetabled and node.stop:
                    self._delay(t, node, "departure", self.env.now - node.dep)
                # ---- despatch: take a block line, then free the station line
                assert hop is not None
                lines = self.block_options(t, *hop, sl)
                if not lines:
                    raise NoRouteError(
                        f"no block line from {hop[0]} to {hop[1]} permitted by line {sl.line_no}"
                    )
                options = lines
                while True:
                    lines = yield from self._open_lines(t, k, idx, node, options)
                    first = [self._line_resource(ln, hop) for ln in lines]
                    j = yield from self.acquire(t, first)
                    if hold is not None and hold > self.env.now:  # line taken early: leave at the hold
                        t.status = "dwelling"
                        yield self.env.timeout(hold - self.env.now)
                        t.status = "running"
                    # the exit may have shut while it waited for the line: give it back and wait (#157)
                    until = self._exit_shut(t, k, idx, node)
                    if until is None:
                        break
                    self.release(t, first[j].label)
                    t.status, t.stood = "dwelling", True
                    yield self.env.timeout(max(until, self.env.now + 1.0) - self.env.now)
                    t.status = "running"
                chosen = lines[j]
                self.emit(
                    "gt.signal",
                    EventType.ROUTE_SET,
                    t,
                    {
                        "station": node.op,
                        "line": sl.line_no,
                        "mode": "send",
                        "block": chosen.block_id,
                        "block_line": chosen.line_id,
                    },
                    self.km_of(node.op),
                    node.op,
                )
                self.release_later(t, [f"SL:{node.op}/{sl.line_no}"], self.clearing_s(t))
                yield from self._traverse(t, k, idx, chosen)
                incoming = chosen
                incoming_labels = [lab for lab in t.held if lab.startswith("BL:") or lab.startswith("SB:")]
        except NoRouteError as exc:
            t.status, t.stuck_reason = "stuck", str(exc)
            for label in list(t.held):
                self.release(t, label)

    def _terminate(self, t: Train, op: str) -> None:
        """The train ends its run at ``op`` (a short-termination, or a cancellation at its first station)."""
        t.terminated, t.status = True, "done"
        self.emit(
            "gt.state",
            EventType.TRAIN_STATE,
            t,
            {"speed_kmh": 0.0, "status": "terminated", "station": op},
            self.km_of(op),
            op,
        )

    def _priority(self, t: Train) -> int:
        """Request priority under a plan from its fork on (BL-0: everyone 0, first come first served)."""
        if self.env.now < self.directives.from_s:
            return 0
        return self.directives.priority.get(t.plan.run_id, 0)

    def _open_lines(self, t: Train, k: int, idx: list[int], node: Node, lines: list[BlockLine]) -> Proc:
        """The permitted lines not closed during the coming traversal; wait at the station while there is
        none (single-line working, a closed exit). Returns them."""
        d = self.directives
        if not d.closures and not d.exit_windows:
            return lines
        nxt = t.plan.nodes[idx[k + 1]]
        final = k + 1 == len(idx) - 1
        while True:
            now = self.env.now
            if now < d.from_s:
                return lines
            span = self.run_time(t, node, nxt, True, nxt.stop) + self.clearing_s(t)

            def during(a: float, b: float) -> bool:
                return a < now + span and now < b  # noqa: B023 (evaluated in this iteration)

            exit_shut = [b for a, b in d.exit_windows.get(nxt.op, []) if final and during(a, b)]
            shut = {
                ln.line_id: [
                    c.end_s
                    for c in d.closures
                    if c.segment == ln.segment
                    and c.line_id in (None, ln.line_id)
                    and during(c.start_s, c.end_s)
                ]
                for ln in lines
            }
            usable = [ln for ln in lines if not shut[ln.line_id]]
            if usable and not exit_shut:
                return usable
            ends = exit_shut or [e for v in shut.values() for e in v]
            t.status, t.stood = "dwelling", True
            yield self.env.timeout(max(min(ends), now + 1.0) - now)
            t.status = "running"

    def _exit_shut(self, t: Train, k: int, idx: list[int], node: Node) -> float | None:
        """The end of the boundary acceptance window that shuts the train's exit if it set off into its final
        hop now (issue #157), else None."""
        d = self.directives
        if k + 1 != len(idx) - 1 or not d.exit_windows or self.env.now < d.from_s:
            return None
        nxt, now = t.plan.nodes[idx[k + 1]], self.env.now
        span = self.run_time(t, node, nxt, True, nxt.stop) + self.clearing_s(t)
        ends = [b for a, b in d.exit_windows.get(nxt.op, []) if a < now + span and now < b]
        return max(ends) if ends else None

    def resume_hop(self, plan: Plan, idx: list[int]) -> int:
        """The hop (index into the block stations) a train booked before now is on: the first ending ahead."""
        for k in range(len(idx) - 1):
            if plan.nodes[idx[k + 1]].arr > self.env.now:
                return k
        return len(idx) - 1

    def _resume_progress(self, plan: Plan, k: int, idx: list[int]) -> float:
        """Fraction of the block already run now, by the booked times at its two ends."""
        a, b = plan.nodes[idx[k]], plan.nodes[idx[k + 1]]
        span = b.arr - a.dep
        return min(1.0, max(0.0, (self.env.now - a.dep) / span)) if span > 0 else 0.0

    @staticmethod
    def _resume_sub_block(subs: list[tuple[str, float]], progress: float) -> int:
        length = sum(m for _, m in subs)
        done = 0.0
        for n, (_, metres) in enumerate(subs):
            done += metres
            if done > progress * length:
                return n
        return len(subs) - 1

    def _resume_option(self, ln: BlockLine, progress: float) -> Option:
        """What a resumed train holds: the whole line, or the sub-block at ``progress`` of the block."""
        if ln.system == "AUTO":
            subs = self.layout.canonical_sub_blocks(ln.block_id, ln.line_id)
            if subs:
                return self._option(ln, f"SB:{subs[self._resume_sub_block(subs, progress)][0]}")
        return self._option(ln, f"BL:{ln.key}")

    def _resume_in_block(self, t: Train, k: int, idx: list[int]) -> Proc:
        """Place a train already between block stations ``k`` and ``k + 1``; run the rest of the block."""
        plan, layout = t.plan, self.layout
        a, b = plan.nodes[idx[k]], plan.nodes[idx[k + 1]]
        block = layout.block_by_pair[(a.op, b.op)]
        progress = self._resume_progress(plan, k, idx)
        lines = layout.lines_for(block.id, layout.direction(a.op, b.op))
        t.op, t.block, t.km = a.op, block.id, self.km_of(a.op)
        j = yield from self.acquire(t, [self._resume_option(ln, progress) for ln in lines])
        yield from self._traverse(t, k, idx, lines[j], resume_progress=progress)
        return lines[j]

    def run_time(self, t: Train, x: Node, y: Node, start_stopped: bool, end_stopped: bool) -> float:
        """Calibrated running time. A booked train does not pass a point before its booked time: where the
        timetable is padded it runs to time (a stop is simply reached early and waits for its departure)."""
        span = self.timing.leg(t.plan, x.op, y.op, start_stopped, end_stopped, x.platform, y.platform)
        if self.pert is not None and self.env.now >= self.pert_from_s:
            span *= self.pert.leg_factor(t.plan.kind, t.plan.run_id, x.op, y.op)
        if t.plan.timetabled and not y.stop:
            span = max(span, y.arr - self.env.now)
        return self.incident_span(t, x, y, span)

    def incident_span(self, t: Train, x: Node, y: Node, span: float) -> float:
        """Running time under the incidents active now: speed limits on the line, a stalled loco."""
        now, line = self.env.now, t.line
        if line is not None:
            for r in self.restrictions:
                if (
                    r.segment == line.segment
                    and r.line_id in (None, line.line_id)
                    and r.start_s <= now < r.end_s
                ):
                    metres = abs(self.km_of(y.op) - self.km_of(x.op)) * M_PER_KM
                    span = max(span, metres / (r.kmh / KMH_PER_MPS))
                    if r.extra_s and not self.layout.ops[x.op].is_halt:  # entering the block
                        span += r.extra_s
        if line is not None:
            for segments, a, b in self.zone_stalls:  # the power fails while it runs in the zone
                if line.segment in segments and now < a < now + span:
                    span += b - a
        stall = self.stalls.get(t.plan.run_id)
        if stall is not None and stall[0] < now + span and now < stall[1]:
            span += stall[1] - max(now, stall[0])
        return span

    def _option(self, ln: BlockLine, label: str) -> Option:
        if ln.direction != "BOTH" and ln.key not in self.reversible:
            return Option(label)
        return Option(label, 1, ln.key, self.layout.blocks[ln.block_id].direction)

    def _line_resource(self, ln: BlockLine, hop: tuple[str, str]) -> Option:
        if ln.system == "AUTO":
            subs = self.layout.canonical_sub_blocks(ln.block_id, ln.line_id)
            if subs:
                return self._option(ln, f"SB:{subs[0][0]}")
        return self._option(ln, f"BL:{ln.key}")

    def _traverse(
        self, t: Train, k: int, idx: list[int], line: BlockLine, resume_progress: float | None = None
    ) -> Proc:
        plan, layout = t.plan, self.layout
        a, b = plan.nodes[idx[k]], plan.nodes[idx[k + 1]]
        block = layout.blocks[line.block_id]
        t.line = line
        route = [a, *plan.nodes[idx[k] + 1 : idx[k + 1]], b]
        stopped_at = [n.stop or (n is a and t.stood) for n in route]
        stopped_at[-1] = b.stop or (idx[k + 1] == len(plan.nodes) - 1 and plan.timetabled)
        t.stood = False
        subs = layout.canonical_sub_blocks(line.block_id, line.line_id) if line.system == "AUTO" else []
        t.block = block.id
        if subs:
            total_s = self.run_time(t, a, b, stopped_at[0], stopped_at[-1])
            length = sum(m for _, m in subs)
            km0, km1 = self.km_of(a.op), self.km_of(b.op)
            start_m = 0.0 if resume_progress is None else resume_progress * length
            first = 0 if resume_progress is None else self._resume_sub_block(subs, resume_progress)
            done_m = 0.0  # metres at the start of the current sub-block
            for n, (key, metres) in enumerate(subs):
                label = f"SB:{key}"
                begin = max(done_m, start_m) if n == first else done_m
                end = done_m + metres
                done_m = end
                if n < first:
                    continue
                if n > first:
                    prev = f"SB:{subs[n - 1][0]}"
                    yield from self.acquire(t, [self._option(line, label)])
                    self._signal(t, line, label)
                    self.release_later(t, [prev], self.clearing_s(t))
                else:
                    self._signal(t, line, label)
                span = total_s * (end - begin) / length
                t.segment = (
                    self.env.now,
                    self.env.now + span,
                    km0 + (km1 - km0) * begin / length,
                    km0 + (km1 - km0) * end / length,
                )
                yield self.env.timeout(span)
            return
        now0 = self.env.now
        live = resume_progress is None  # a resumed train skips the legs it has already run
        for x, y, sx, sy in zip(route, route[1:], stopped_at, stopped_at[1:], strict=False):
            if live:
                span = self.run_time(t, x, y, sx, sy)
            elif y.arr <= now0:  # this leg is behind the train
                if y is not b and y.stop and y.dep > now0:  # it is dwelling at this halt now
                    t.op, t.segment, t.km = y.op, None, self.km_of(y.op)
                    t.status = "dwelling"
                    yield self.env.timeout(y.dep - now0)
                    t.status = "running"
                    live = True
                continue
            else:
                live = True
                span = max(0.0, y.arr - now0)  # the rest of this leg, on the booked plan
            t.segment = (self.env.now, self.env.now + span, self.km_of(x.op), self.km_of(y.op))
            yield self.env.timeout(span)
            if y is not b and y.stop:  # a halt inside the block
                t.op, t.segment, t.km = y.op, None, self.km_of(y.op)
                arrived = self.env.now
                if plan.timetabled:
                    self._delay(t, y, "arrival", arrived - y.arr)
                t.status = "dwelling"
                yield self.env.timeout(self._dwell(t, y.op, max(self.min_dwell, y.dep - arrived, 0.0)))
                t.status = "running"
                if plan.timetabled:
                    self._delay(t, y, "departure", self.env.now - y.dep)

    def _signal(self, t: Train, line: BlockLine, label: str) -> None:
        key = label.split("#")[-1]
        sid = self.layout.entry_signal(line.block_id, line.line_id, int(key)) if key.isdigit() else None
        if sid:
            self.emit("gt.signal", EventType.SIGNAL_ASPECT, t, {"signal_id": sid, "aspect": "DANGER"})

    def _dwell(self, t: Train, op: str, base_s: float) -> float:
        if self.pert is None or self.env.now < self.pert_from_s:
            return base_s
        return self.pert.dwell_s(base_s, t.plan.run_id, op)

    def _delay(self, t: Train, node: Node, kind: str, seconds: float) -> None:
        self.emit(
            "gt.delay",
            EventType.DELAY_RECORD,
            t,
            {"station": node.op, "kind": kind, "delay_s": round(seconds, 1), "primary": False},
            self.km_of(node.op),
            node.op,
        )

    # ------------------------------------------------------------------ monitor
    def position(self, t: Train) -> tuple[float, float]:
        """(km, km/h) now. A train that has run its segment and waits (at the signal of the next automatic
        sub-block, for a station line) stands at the segment's end, not at the station it last left (FV-01,
        issue #144: the old fallback made it jump back to that station's km tick after tick)."""
        if t.segment is not None:
            t0, t1, k0, k1 = t.segment
            if t1 > t0 and t0 <= self.env.now <= t1:
                f = (self.env.now - t0) / (t1 - t0)
                return k0 + (k1 - k0) * f, abs(k1 - k0) * M_PER_KM / (t1 - t0) * KMH_PER_MPS
            return (k1 if self.env.now > t1 else k0), 0.0
        return t.km, 0.0

    def monitor(self) -> Proc:
        n = 0
        while True:
            for t in self.trains:
                if t.entered and t.status not in ("done", "stuck"):
                    km, speed = self.position(t)
                    self.emit(
                        "gt.state",
                        EventType.TRAIN_STATE,
                        t,
                        {"speed_kmh": round(speed, 1), "status": t.status, "station": t.op},
                        round(km, 3),
                        t.block or t.op,
                    )
            n += 1
            if n % self.monitor_every == 0:
                self.check_deadlock()
            active = [t for t in self.trains if t.entered and t.status not in ("done", "stuck")]
            if not active and not self.pending:
                self.stop.succeed()
                return
            if active and not self.pending and all(t.waiting is not None for t in active):
                self.check_deadlock()
                if self.deadlocks and len(self.deadlocked(active)) == len(active):
                    self.stop.succeed()
                    return
            yield self.env.timeout(self.state_period)

    def _can_proceed(self, t: Train, stuck: dict[str, Train]) -> bool:
        """True if something ``t`` waits for is free, or held by a train that is not itself stuck."""
        for _, r in t.waiting or []:
            holders = [self.owner.get(req) for req in r.users]
            if r.count < r.capacity or any(h is None or h.plan.run_id not in stuck for h in holders):
                return True
        for gate in t.waiting_gates:
            state = self.gates.get(gate)
            if state is None or any(u not in stuck for u in state[1] if u != t.plan.run_id):
                return True
        return False

    def deadlocked(self, active: list[Train]) -> list[Train]:
        """Waiting trains whose every wanted resource (or oncoming-free line) is held only by such trains."""
        w = {t.plan.run_id: t for t in active if t.waiting is not None}
        changed = True
        while changed:
            changed = False
            for key, t in list(w.items()):
                if self._can_proceed(t, w):
                    del w[key]
                    changed = True
        return list(w.values())

    def stuck_info(self, t: Train, reason: str) -> StuckTrain:
        waiting = t.waiting
        blocked_by = {
            self.owner[req].plan.run_id for _, r in (waiting or []) for req in r.users if req in self.owner
        }
        for gate in t.waiting_gates:
            blocked_by |= self.gates.get(gate, ("", set()))[1] - {t.plan.run_id}
        wanted = [lab for lab, _ in waiting or []] + [f"{g} (clear of oncoming)" for g in t.waiting_gates]
        return StuckTrain(
            run_id=t.plan.run_id,
            kind=t.plan.kind,
            location=f"{t.block} (towards {t.op})" if t.block else t.op,
            waiting_for=" or ".join(wanted) if wanted else None,
            held=sorted(t.held),
            blocked_by=sorted(blocked_by),
            reason=reason,
        )

    def check_deadlock(self) -> None:
        active = [t for t in self.trains if t.entered and t.status not in ("done", "stuck")]
        dead = self.deadlocked(active)
        ids = frozenset(t.plan.run_id for t in dead)
        if dead and ids not in self._deadlock_seen:
            self._deadlock_seen.add(ids)
            self.deadlocks.append(
                Deadlock(time_s=self.env.now, trains=[self.stuck_info(t, "deadlock") for t in dead])
            )

    # ------------------------------------------------------------------ run
    def run(self) -> RunReport:
        self.start()
        return self.finish()

    def start(self) -> None:
        """Start the trains, the monitor and the stop timers (once). A run stops at ``until_s``: the timer
        is created here, at time 0, whether the run goes on at once or is forked later (issue #213), so a
        fork stops exactly where a run from the start of the day stops."""
        if self._started:
            return
        self._started = True
        for t in self.trains:
            self.env.process(self.run_train(t))
        self.env.process(self.monitor())

        def horizon() -> Proc:
            for at in sorted({self.until_s, *self.grid_s}):
                timer = self.env.timeout(at)
                timer.callbacks.append(self._at_stop)
            yield self.env.timeout(0)  # the timers are made at this slot, as one timer was before

        self.env.process(horizon())

    def _at_stop(self, _event: Any) -> None:
        if self.env.now >= self.until_s and not self.stop.triggered:
            self.stop.succeed()

    def advance(self, to_s: float) -> None:
        """Run up to ``to_s`` (events at ``to_s`` itself are left for later): a fork template (issue #213)."""
        self.start()
        if to_s > self.env.now:
            self.env.run(until=to_s)

    def finish(self, until_s: float | None = None) -> RunReport:
        """Run on to ``until_s`` (default: this run's own end) and report. A forked run's end must be one
        of the template's stop times (``grid_s``)."""
        if until_s is not None and until_s != self.until_s:
            if until_s not in self.grid_s:
                raise ValueError(f"{until_s} s is not a stop time of this run")
            self.until_s, self.windowed = until_s, True
        self.start()
        if self.env.now >= self.until_s and not self.stop.triggered:
            self.stop.succeed()
        self.env.run(until=self.stop)
        return self.report()

    def rescope(self, scenario_id: str) -> None:
        """A fork's own scenario id (issue #213): the events so far get the ids and the trace hash a run
        under that id would have given them. Needs the hashed lines (``lines_kept``)."""
        if scenario_id == self.scenario_id:
            return
        if self.lines_kept is None:
            raise ValueError("this run did not keep its hashed lines: it cannot be rescoped")
        old_sid, new_sid = self.scenario_id.encode("utf-8"), scenario_id.encode("utf-8")
        h = hashlib.sha256()
        kept: list[bytes] = []
        for k, line in enumerate(self.lines_kept, start=1):
            old_id = uuid.uuid5(uuid.NAMESPACE_URL, f"raildss-twin/{self.seed}/{self.scenario_id}/{k}")
            new_id = uuid.uuid5(uuid.NAMESPACE_URL, f"raildss-twin/{self.seed}/{scenario_id}/{k}")
            line = line.replace(str(old_id).encode("ascii"), str(new_id).encode("ascii"), 1)
            line = line.replace(b'"scenario_id":"' + old_sid + b'"', b'"scenario_id":"' + new_sid + b'"', 1)
            h.update(line)
            kept.append(line)
        self.lines_kept, self.hash, self.scenario_id = kept, h, scenario_id

    def positions(self) -> list[TrainPosition]:
        """Every train that has entered and not left, placed on its current block or station line."""
        out = []
        for t in self.trains:
            if not t.entered or t.status in ("done", "stuck"):
                continue
            km, _ = self.position(t)
            block = self.layout.blocks.get(t.block) if t.block else None
            out.append(
                TrainPosition(
                    run_id=t.plan.run_id,
                    kind=t.plan.kind,
                    status=t.status,
                    station=t.op,
                    block=block.id if block else None,
                    towards=block.to_op if block else None,
                    km=round(km, 3),
                    held=sorted(t.held),
                )
            )
        return out

    def report(self) -> RunReport:
        windowed = self.windowed and not self.deadlocks
        stuck: list[StuckTrain] = []
        in_progress = 0
        for t in self.trains:
            if t.status == "done":
                continue
            if t.status == "stuck":
                stuck.append(self.stuck_info(t, t.stuck_reason))
            elif t.entered and not windowed:
                stuck.append(self.stuck_info(t, "still inside the section at the end of the run"))
            elif t.entered:
                in_progress += 1
            elif not windowed:
                stuck.append(self.stuck_info(t, "never entered"))
        return RunReport(
            network_version=self.layout.network_version,
            scenario_id=self.scenario_id,
            seed=self.seed,
            planned=len(self.trains),
            entered=sum(t.entered for t in self.trains),
            exited=sum(t.status == "done" and not t.terminated for t in self.trains),
            terminated=sum(t.terminated for t in self.trains),
            in_progress=in_progress,
            stuck=stuck,
            deadlocks=self.deadlocks,
            unsupported=[],
            csr_refused=len(self.refusals),
            rules=sorted(ENFORCED_RULES),
            events=dict(sorted(self.counts.items())),
            trace_hash=self.hash.hexdigest(),
            sim_end_s=self.env.now,
        )


def occupancy_violations(
    log: list[tuple[float, str, str, bool]], capacity: Callable[[str], int]
) -> list[str]:
    """Invariant over the ground-truth trace: no unit resource holds more trains than its capacity."""
    held: dict[str, set[str]] = {}
    problems: list[str] = []
    for time_s, label, train, occupied in log:
        users = held.setdefault(label, set())
        if occupied:
            users.add(train)
            if len(users) > capacity(label):
                problems.append(f"{label} holds {sorted(users)} at {time_s:.0f} s")
        else:
            users.discard(train)
    return problems
