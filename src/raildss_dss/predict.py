"""DS-4 prediction: process times and ETA propagation (spec FR-PRED-03/04/05, REC-08; issue #72).

* **Process times** (FR-PRED-03, :class:`ProcessTimes`). Freight: P10 / P50 / P90 running time per block,
  direction and loaded/empty, and dwell per station and loaded/empty, from the real Aug 2025 freight log,
  trained on its first ``pred.train_days`` days. Below ``runtime.calibration.min_samples`` samples the
  table falls back to the technical minimum (block length over the calibrated freight cap) plus the
  calibrated block allowance. Passenger: the WTT's booked running and dwell times (a booked train never
  leaves before its booked time; there is no passenger running history to learn from).
* **Propagation** (FR-PRED-04, :class:`Predictor`). From the current state ``S_t`` (DS-3), each train's
  remaining path becomes a chain of events (DEP, ARR) linked by run and dwell activities; a plan adds
  ordering activities (``Ordering``: the second train may enter a block only after the first has left
  it). Earliest times are propagated twice, with P50 and with P90 process times (longest path over the
  event-activity graph), giving ETA/ETD P50 and P90 for every event in the horizon (``cd.horizon_min``).
* **Evaluation** (FR-PRED-05, :func:`evaluate`). On the held-out days of the log, every departure of a load
  predicts its arrivals downstream; errors are binned by lead time at ``pred.eval_horizons_min`` and
  compared with a persistence baseline (the speed of the last block persists) and a schedule baseline
  (technical minimum plus allowance, what a planner would book). Passenger ETAs cannot be evaluated: there
  is no real running record (no NTES, C-03).
* **Degraded mode** (BL-3, :class:`DegradedPredictor`). The same predictor with its ETAs disturbed by the
  register's ``pred.degraded`` noise model: a bias and a spread that grows with the lead time, seeded per
  event, so a BL-3 run differs from BL-2 only through what the predictor says (spec §12.2, FR-SCN-08).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import functools
import json
import math
import random
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pandas as pd

from raildss_dss.state import PlanDirectory, StateEstimator, token
from raildss_etl.mapping import REPO
from raildss_params import Register, load

if TYPE_CHECKING:
    from raildss_dss.passenger_model import PassengerModel
    from raildss_dss.runtime_model import FreightRuntimeModel

SECONDS_PER_MINUTE = 60
KMH_PER_MPS = 3.6
M_PER_KM = 1000
P50_COL, P90_COL = 2, 3  # columns of an activity (u, v, P50 s, P90 s, P10 s)
P10_COL = P90_COL + 1
P10, P50, P90 = 0.1, 0.5, 0.9  # the quantile levels of the tables
EVAL_DOC = REPO / "docs" / "dss" / "eta-evaluation.md"


# --------------------------------------------------------------------------- process times
@dataclass(frozen=True)
class Quantiles:
    """A process time in seconds. ``n`` samples (0 for a fallback or a booked time)."""

    p10: float
    p50: float
    p90: float
    n: int = 0
    source: str = "log"

    @classmethod
    def fixed(cls, seconds: float, source: str) -> Quantiles:
        return cls(seconds, seconds, seconds, 0, source)

    @classmethod
    def of(cls, samples: Sequence[float]) -> Quantiles:
        s = pd.Series(samples, dtype=float)
        return cls(float(s.quantile(P10)), float(s.quantile(P50)), float(s.quantile(P90)), len(samples))


@dataclass
class LogCall:
    station: str
    arr: dt.datetime
    dep: dt.datetime | None


@dataclass
class LogTrace:
    """One freight load's calls at section stations, in order (from the real log)."""

    load_id: str
    loaded: bool
    day: dt.date
    calls: list[LogCall]
    wagon_type: str = ""  # the log's ``Load Type`` (issue #159)


def log_traces(tables: dict[str, pd.DataFrame], directory: PlanDirectory) -> list[LogTrace]:
    """Section calls of every load of the freight log (stage-1 tables)."""
    from raildss_etl.mapping import load_mapping
    from raildss_etl.topology import Codec

    codec = Codec(load_mapping())
    f = tables["FREIGHT"]
    f = f[f["Sttn"].isin(directory.km.keys()) & f["Arrival Time"].notna()]
    out = []
    for load_id, rows in f.groupby("LoadId", sort=False):
        rows = rows.sort_values("Arrival Time", kind="stable")
        calls: list[LogCall] = []
        for _, r in rows.iterrows():
            dep = r["Depart Time"].to_pydatetime() if pd.notna(r["Depart Time"]) else None
            if calls and calls[-1].station == r["Sttn"]:
                continue
            calls.append(LogCall(str(r["Sttn"]), r["Arrival Time"].to_pydatetime(), dep))
        if len(calls) > 1:
            loaded = bool(codec.decode("loaded_empty", rows.iloc[0]["LE"]))
            wagon = str(rows.iloc[0]["Load Type"] or "").strip()
            out.append(LogTrace(token(str(load_id)), loaded, calls[0].arr.date(), calls, wagon))
    return out


@dataclass(frozen=True)
class RunContext:
    """What DS-4 knows about a freight load's run over a block when it predicts it (issue #159)."""

    start: dt.datetime  # (predicted) start of the run
    wagon_type: str
    congestion: int  # other freight loads in the section
    at_start: int  # other freight loads standing at the block's first station
    at_end: int  # ... at its last station
    in_block: int  # other freight loads inside the block
    from_stop: bool  # the load starts the block from a stop
    entry: str  # first and last block stations of the load's path
    exit: str
    index: int  # place of the block's first station on the path


@functools.cache
def _ist() -> dt.tzinfo:
    """The section's local time (the hour the passenger model is trained on)."""
    from raildss_etl.timetable import ist

    return ist()


@dataclass(frozen=True)
class PaxContext:
    """What DS-4 knows about a passenger train's next activity (issue #231): when it starts (P50) and how
    late the train is then, and the last block's booked over predicted running time."""

    start: dt.datetime
    delay_s: float
    prev_speed: float = 1.0


def split_days(traces: Sequence[LogTrace], train_days: int) -> tuple[list[dt.date], list[dt.date]]:
    days = sorted({t.day for t in traces})
    return days[:train_days], days[train_days:]


@dataclass
class ProcessTimes:
    """Process-time tables (FR-PRED-03) with the fallbacks."""

    directory: PlanDirectory
    caps_kmh: dict[str, float]  # "loaded" / "empty" (calibrated freight caps)
    passenger_cap_kmh: float
    allowance_s: dict[str, float]  # "A-B/DN" (calibrated block allowances)
    min_samples: int
    runs: dict[tuple[str, bool], Quantiles] = field(default_factory=dict)  # (block id, loaded)
    dwells: dict[tuple[str, bool], Quantiles] = field(default_factory=dict)  # (station, loaded)
    model: FreightRuntimeModel | None = None  # freight runs from LightGBM (FR-PRED-11, issue #159)
    passenger: PassengerModel | None = None  # passenger runs and dwells (FR-PRED-06, issue #231)

    @classmethod
    def from_log(
        cls,
        traces: Iterable[LogTrace],
        directory: PlanDirectory,
        register: Register | None = None,
        calibration: dict[str, Any] | None = None,
        model: FreightRuntimeModel | None = None,
    ) -> ProcessTimes:
        reg = register or load()
        cal = calibration or read_calibration()
        from raildss_dss.passenger_model import load_model as load_passenger  # issue #231, by the switch

        pt = cls(
            directory=directory,
            caps_kmh={k: float(v) for k, v in cal["freight_caps_kmh"].items()},
            passenger_cap_kmh=float(cal["passenger_cap_kmh"]),
            allowance_s={k: float(v) for k, v in cal["block_allowance_s"].items()},
            min_samples=int(reg.value("runtime.calibration")["min_samples"]),
            model=model,
            passenger=load_passenger(reg),
        )
        runs: dict[tuple[str, bool], list[float]] = defaultdict(list)
        dwells: dict[tuple[str, bool], list[float]] = defaultdict(list)
        for tr in traces:
            for i, (a, b) in enumerate(zip(tr.calls, tr.calls[1:], strict=False)):
                block = directory.blocks.get((a.station, b.station))
                start = a.dep or a.arr
                if block is not None and b.arr >= start:
                    runs[(block, tr.loaded)].append((b.arr - start).total_seconds())
                if i > 0 and a.dep is not None and a.dep >= a.arr:
                    dwells[(a.station, tr.loaded)].append((a.dep - a.arr).total_seconds())
        pt.runs = {k: Quantiles.of(v) for k, v in runs.items() if len(v) >= pt.min_samples}
        pt.dwells = {k: Quantiles.of(v) for k, v in dwells.items() if len(v) >= pt.min_samples}
        return pt

    def direction(self, a: str, b: str) -> str:
        km = self.directory.km
        return "DN" if km[b] > km[a] else "UP"

    def technical_s(self, a: str, b: str, cap_kmh: float) -> float:
        """Technical minimum over the block at a constant cap plus the calibrated allowance."""
        block = self.directory.blocks.get((a, b), f"{a}-{b}")
        length = (
            self.directory.length_m.get(block) or abs(self.directory.km[b] - self.directory.km[a]) * M_PER_KM
        )
        return length / (cap_kmh / KMH_PER_MPS) + self.allowance_s.get(f"{a}-{b}/{self.direction(a, b)}", 0.0)

    def freight_run(self, a: str, b: str, loaded: bool, ctx: RunContext | None = None) -> Quantiles:
        """The LightGBM model given the run's context (when it has the block), else the empirical
        table, else the technical minimum plus allowance."""
        block = self.directory.blocks.get((a, b))
        if block is not None and ctx is not None and self.model is not None:
            learnt = self.model.run(block, self.direction(a, b) == "DN", loaded, ctx)
            if learnt is not None:
                return learnt
        hit = self.runs.get((block, loaded)) if block else None
        if hit is not None:
            return hit
        cap = self.caps_kmh["loaded" if loaded else "empty"]
        return Quantiles.fixed(self.technical_s(a, b, cap), "fallback")

    def freight_dwell(self, station: str, loaded: bool) -> Quantiles:
        return self.dwells.get((station, loaded)) or Quantiles.fixed(0.0, "fallback")

    def passenger_run(self, run_id: str, a: str, b: str, ctx: PaxContext | None = None) -> Quantiles:
        """The WTT's booked running time; with the passenger model (``pred.passenger_model``) and the
        train's context, the booked time plus the model's residual quantiles (issue #231)."""
        booked = self.directory.booked
        dep, arr = booked.get((run_id, a, "DEP")), booked.get((run_id, b, "ARR"))
        if dep is not None and arr is not None and arr >= dep:
            base = (arr - dep).total_seconds()
            block = self.directory.blocks.get((a, b))
            if self.passenger is not None and ctx is not None and block is not None:
                residual = self.pax_residual(self.passenger, run_id, a, b, "run", ctx)
                if residual is not None:
                    return self._learnt(base, residual)
            return Quantiles.fixed(base, "wtt")
        return Quantiles.fixed(self.technical_s(a, b, self.passenger_cap_kmh), "fallback")

    def passenger_dwell(self, run_id: str, station: str, ctx: PaxContext | None = None) -> Quantiles:
        booked = self.directory.booked
        arr, dep = booked.get((run_id, station, "ARR")), booked.get((run_id, station, "DEP"))
        seconds = (dep - arr).total_seconds() if arr is not None and dep is not None and dep >= arr else 0.0
        if self.passenger is not None and ctx is not None and seconds > 0:
            residual = self.pax_residual(self.passenger, run_id, station, "", "dwell", ctx)
            if residual is not None:
                return self._learnt(seconds, residual)
        return Quantiles.fixed(seconds, "wtt")

    def pax_residual(
        self, model: PassengerModel, run_id: str, a: str, b: str, kind: str, ctx: PaxContext
    ) -> tuple[float, float, float] | None:
        """The passenger model's P10 / P50 / P90 residual (s) of a run (a -> b) or dwell (at a), #231."""
        base = self._pax_row(model, run_id, ctx)
        if kind == "dwell":
            return model.dwell.residual(base | {"station": a})
        block = self.directory.blocks.get((a, b))
        if block is None:
            return None
        row = base | {
            "block": block,
            "down": float(self.directory.km[b] > self.directory.km[a]),
            "tsr": 0.0,
            "prev_speed": round(ctx.prev_speed, 2),
        }
        return model.run.residual(row)

    def _pax_row(self, model: PassengerModel, run_id: str, ctx: PaxContext) -> dict[str, Any]:
        category = self.directory.priority_class(run_id)
        trailing, length = model.consist(category)
        return {
            "category": category,
            "hour": ctx.start.astimezone(_ist()).hour,
            "delay_min": round(ctx.delay_s / SECONDS_PER_MINUTE),  # minutes: a cache key, as the model reads
            "trailing_t": trailing,
            "length_m": length,
        }

    @staticmethod
    def _learnt(base_s: float, residual: tuple[float, float, float]) -> Quantiles:
        p10, p50, p90 = (max(0.0, base_s + r) for r in residual)
        return Quantiles(p10, p50, p90, 0, "lightgbm")


def read_calibration() -> dict[str, Any]:
    from raildss_etl.gradients import OUT_DIR

    doc = json.loads((OUT_DIR / "ktv_psa_runtime_calibration.json").read_text(encoding="utf-8"))
    return dict(doc["calibration"])


# --------------------------------------------------------------------------- propagation
@dataclass(frozen=True)
class Ordering:
    """Plan ordering: ``second`` may enter ``block`` (from its start station) only after ``first`` left it."""

    first: str
    second: str
    block: str


@dataclass(frozen=True)
class EventPrediction:
    run_id: str
    station: str
    kind: str  # ARR | DEP
    eta_p50: dt.datetime
    eta_p90: dt.datetime
    booked: dt.datetime | None
    stale: bool


@dataclass
class _Node:
    run_id: str
    station: str
    kind: str
    release: tuple[float, float]  # earliest time (P50, P90), seconds after t
    booked: dt.datetime | None
    stale: bool


@dataclass
class _Occupancy:
    """Freight loads of a snapshot by resource (the congestion features of :class:`RunContext`)."""

    by_resource: Counter[str | None]
    total: int
    resource: dict[str, str | None]

    def others(self, run_id: str, resource: str | None) -> int:
        return self.by_resource[resource] - int(self.resource.get(run_id, "") == resource)

    def section(self, run_id: str) -> int:
        return self.total - int(run_id in self.resource)


class CycleError(ValueError):
    """The plan's orderings and the trains' paths form a cycle (no feasible propagation)."""


@dataclass(frozen=True)
class _Activity:
    """What an edge of the event graph is: a run (a -> b) or a dwell (at a) of a train."""

    run_id: str
    a: str
    b: str
    kind: str  # run | dwell
    pax: PaxContext | None


@dataclass
class Spread:
    """The spread Monte Carlo samples around an activity DS-4 times without one (issue #232). The DSS in the
    loop predicts with the twin's technical and booked times (a single value each); the trajectories take:

    * freight: the real log's P10 and P90 offsets from its median, per (block, loaded) run and (station,
      loaded) dwell (FR-PRED-03 tables, :attr:`freight`);
    * passenger: the passenger model's residual P10 and P90 offsets from its P50 for the train's context
      (issue #231, trained on the twin's stochastic passenger running, :attr:`passenger`).

    The offsets keep DS-4's P50 as the median of the samples."""

    freight: ProcessTimes | None = None
    passenger: PassengerModel | None = None

    def offsets(self, process: ProcessTimes, m: _Activity) -> tuple[float, float] | None:
        """(P10 - P50, P90 - P50) of the activity, s; None when there is nothing to take them from."""
        if "@" in m.run_id:
            if self.passenger is None or m.pax is None:
                return None
            r = process.pax_residual(self.passenger, m.run_id, m.a, m.b, m.kind, m.pax)
            return None if r is None else (r[0] - r[1], r[2] - r[1])
        if self.freight is None:
            return None
        loaded = process.directory.loaded.get(m.run_id, True)
        if m.kind == "dwell":
            q = self.freight.dwells.get((m.a, loaded))
        else:
            block = process.directory.blocks.get((m.a, m.b))
            q = self.freight.runs.get((block, loaded)) if block else None
        return None if q is None else (q.p10 - q.p50, q.p90 - q.p50)


class Predictor:
    """FR-PRED-04: ETA/ETD P50 and P90 for every event of every train in the horizon, under a plan."""

    def __init__(self, process: ProcessTimes, register: Register | None = None) -> None:
        reg = register or load()
        self.process = process
        self.directory = process.directory
        self.horizon = dt.timedelta(minutes=float(reg.value("cd.horizon_min")))
        self.spread: Spread | None = None  # what Monte Carlo samples around a fixed time (issue #232)

    def _activity(
        self,
        run_id: str,
        a: str,
        b: str,
        kind: str,
        ctx: RunContext | None = None,
        pax: PaxContext | None = None,
    ) -> Quantiles:
        """Run (a -> b) or dwell (at a) of a train."""
        passenger = "@" in run_id
        loaded = self.directory.loaded.get(run_id, True)
        if kind == "run":
            return (
                self.process.passenger_run(run_id, a, b, pax)
                if passenger
                else self.process.freight_run(a, b, loaded, ctx)
            )
        if passenger:
            return self.process.passenger_dwell(run_id, a, pax)
        return self.process.freight_dwell(a, loaded)

    def _pax(
        self, run_id: str, station: str, kind: str, t: dt.datetime, clock_s: float, prev_speed: float
    ) -> PaxContext | None:
        """A passenger train's context at its P50 time ``t + clock_s`` (issue #231; None without the model):
        how late it is against the booked time there; it never leaves before its booked departure."""
        wanted = self.process.passenger is not None or (self.spread is not None and self.spread.passenger)
        if not wanted or "@" not in run_id:
            return None
        booked = self.directory.booked.get((run_id, station, kind))
        if booked is None:
            return None
        when = t + dt.timedelta(seconds=clock_s)
        if kind == "DEP":
            when = max(when, booked)
        return PaxContext(when, (when - booked).total_seconds(), prev_speed)

    def _context(
        self, run_id: str, a: str, b: str, start: dt.datetime, from_stop: bool, occ: _Occupancy
    ) -> RunContext | None:
        """The context of a freight run for the LightGBM model (None without a model, or for passenger)."""
        if self.process.model is None or "@" in run_id:
            return None
        path = self.directory.path(run_id) or [a, b]
        return RunContext(
            start=start,
            wagon_type=self.directory.wagon_type.get(run_id, ""),
            congestion=occ.section(run_id),
            at_start=occ.others(run_id, a),
            at_end=occ.others(run_id, b),
            in_block=occ.others(run_id, self.directory.blocks.get((a, b))),
            from_stop=from_stop,
            entry=path[0],
            exit=path[-1],
            index=path.index(a) if a in path else 0,
        )

    def predict(
        self, estimator: StateEstimator, t: dt.datetime, orderings: Sequence[Ordering] = ()
    ) -> list[EventPrediction]:
        nodes, edges, _ = self._graph(estimator, t, orderings)
        return self._events(nodes, _longest(nodes, edges, P50_COL), _longest(nodes, edges, P90_COL), t)

    def sample(
        self,
        estimator: StateEstimator,
        t: dt.datetime,
        n: int,
        seed: int,
        orderings: Sequence[Ordering] = (),
    ) -> list[list[EventPrediction]]:
        """``n`` trajectories drawn from DS-4's distributions (issue #232, Monte Carlo): every activity and
        release takes a value of its quantile function (:func:`draw`, through its P10, P50 and P90) at a
        uniform draw seeded by ``seed`` and the sample; the event times are their longest paths. In each,
        ETA P50 and P90 are the sampled time. An activity DS-4 times without a spread (a technical or booked
        time) takes the :attr:`spread`'s around its P50, when there is one."""
        nodes, edges, meta = self._graph(estimator, t, orderings)
        bands = [self._band(e, m) for e, m in zip(edges, meta, strict=True)]
        out = []
        for k in range(n):
            rng = random.Random(f"raildss-mc/{seed}/{k}")
            releases = [
                draw(rng.random(), max(0.0, 2 * x.release[0] - x.release[1]), *x.release) for x in nodes
            ]
            weights = [draw(rng.random(), *band) for band in bands]
            times = _propagate(len(nodes), edges, weights, releases)
            out.append(self._events(nodes, times, times, t))
        return out

    def _band(
        self, e: tuple[int, int, float, float, float], m: _Activity | None
    ) -> tuple[float, float, float]:
        """(P10, P50, P90) an activity is sampled from: its own, or with the spread's offsets around its P50
        when DS-4 times it without a spread."""
        p10, p50, p90 = e[P10_COL], e[P50_COL], e[P90_COL]
        if m is None or self.spread is None or p10 != p90:
            return p10, p50, p90
        offsets = self.spread.offsets(self.process, m)
        if offsets is None:
            return p10, p50, p90
        return max(0.0, p50 + offsets[0]), p50, max(p50, p50 + offsets[1])

    def _events(
        self, nodes: list[_Node], p50: list[float], p90: list[float], t: dt.datetime
    ) -> list[EventPrediction]:
        limit = self.horizon.total_seconds()
        return [
            EventPrediction(
                n.run_id,
                n.station,
                n.kind,
                t + dt.timedelta(seconds=p50[k]),
                t + dt.timedelta(seconds=p90[k]),
                n.booked,
                n.stale,
            )
            for k, n in enumerate(nodes)
            if p50[k] <= limit
        ]

    def _graph(
        self, estimator: StateEstimator, t: dt.datetime, orderings: Sequence[Ordering]
    ) -> tuple[list[_Node], list[tuple[int, int, float, float, float]], list[_Activity | None]]:
        """The event-activity graph of every train in the horizon under ``orderings``, with what each
        activity is (None for an ordering), for the Monte Carlo spread (issue #232)."""
        snap = estimator.snapshot(t)
        nodes: list[_Node] = []
        edges: list[tuple[int, int, float, float, float]] = []  # u, v, P50 s, P90 s, P10 s
        meta: list[_Activity | None] = []
        index: dict[tuple[str, str, str], int] = {}

        def node(run_id: str, station: str, kind: str, release: tuple[float, float], stale: bool) -> int:
            booked = self.directory.booked.get((run_id, station, kind))
            if booked is not None and kind == "DEP" and "@" in run_id:  # never before the booked time
                floor = (booked - t).total_seconds()
                release = (max(release[0], floor), max(release[1], floor))
            index[(run_id, station, kind)] = len(nodes)
            nodes.append(_Node(run_id, station, kind, release, booked, stale))
            return len(nodes) - 1

        def since(when: dt.datetime | None) -> float:
            return (when - t).total_seconds() if when else 0.0

        freight = [s for s in snap.trains if "@" not in s.run_id]
        occ = _Occupancy(
            Counter(s.resource for s in freight), len(freight), {s.run_id: s.resource for s in freight}
        )

        for st in snap.trains:
            tr = estimator.trains[st.run_id]
            path = self.directory.path(st.run_id) or []
            if not path:
                continue
            if tr.station in path and tr.kind == "ARR":
                i = path.index(tr.station)
                if i == len(path) - 1:
                    continue
                dwell = self._activity(st.run_id, tr.station, "", "dwell")
                at = since(tr.station_time)
                start = node(
                    st.run_id,
                    tr.station,
                    "DEP",
                    (max(0.0, at + dwell.p50), max(0.0, at + dwell.p90)),
                    st.stale,
                )
            elif tr.station in path and tr.kind == "DEP":
                i = path.index(tr.station)
                if i == len(path) - 1:
                    continue
                left_at = tr.station_time or t
                ctx = self._context(st.run_id, tr.station, path[i + 1], left_at, False, occ)
                run = self._activity(st.run_id, tr.station, path[i + 1], "run", ctx)
                i += 1
                at = since(tr.station_time)
                start = node(
                    st.run_id, path[i], "ARR", (max(0.0, at + run.p50), max(0.0, at + run.p90)), st.stale
                )
            else:  # inside a block, no station event yet: place by km
                block = self.directory.block_at(st.run_id, tr.km) if tr.km is not None else None
                pair = next(
                    (k for k, v in self.directory.blocks.items() if v == block and k[0] in path), None
                )
                if pair is None or pair[1] not in path:
                    continue
                a, b = pair
                run = self._activity(st.run_id, a, b, "run", self._context(st.run_id, a, b, t, False, occ))
                km = self.directory.km
                left = abs(km[b] - (tr.km or km[a])) / (abs(km[b] - km[a]) or 1.0)
                i = path.index(b)
                start = node(st.run_id, b, "ARR", (run.p50 * left, run.p90 * left), st.stale)
            prev, here = start, path[i]
            kind = nodes[start].kind
            clock = nodes[start].release[0]  # the train's own P50 time (for the run contexts)
            standing = tr.station in path and tr.kind == "ARR"
            prev_speed = 1.0  # the passenger model's recent section speed (issue #231)
            while True:
                if kind == "ARR":
                    if i == len(path) - 1:
                        break
                    pax = self._pax(st.run_id, here, "ARR", t, clock, prev_speed)
                    q = self._activity(st.run_id, here, "", "dwell", pax=pax)
                    standing = q.p50 > 0
                    activity = _Activity(st.run_id, here, "", "dwell", pax)
                    nxt = node(st.run_id, here, "DEP", (0.0, 0.0), st.stale)
                else:
                    when = t + dt.timedelta(seconds=clock)
                    ctx = self._context(st.run_id, here, path[i + 1], when, standing, occ)
                    pax = self._pax(st.run_id, here, "DEP", t, clock, prev_speed)
                    q = self._activity(st.run_id, here, path[i + 1], "run", ctx, pax)
                    activity = _Activity(st.run_id, here, path[i + 1], "run", pax)
                    if pax is not None and q.p50 > 0:
                        booked_run = self.process.passenger_run(st.run_id, here, path[i + 1]).p50
                        prev_speed = booked_run / q.p50
                    i += 1
                    here = path[i]
                    nxt = node(st.run_id, here, "ARR", (0.0, 0.0), st.stale)
                edges.append((prev, nxt, q.p50, q.p90, q.p10))
                meta.append(activity)
                clock += q.p50
                prev, kind = nxt, nodes[nxt].kind
        for o in orderings:
            ends = next((k for k, v in self.directory.blocks.items() if v == o.block), None)
            if ends is None:
                continue
            left_block = index.get((token(o.first), ends[1], "ARR"))
            enter_block = index.get((token(o.second), ends[0], "DEP"))
            if left_block is not None and enter_block is not None:
                edges.append((left_block, enter_block, 0.0, 0.0, 0.0))
                meta.append(None)
        return nodes, edges, meta


class DegradedPredictor(Predictor):
    """BL-3: the predictor with noisy ETAs (spec §12.2 "DSS with noisy predictions").

    Every event's ETA P50 and P90 are shifted by ``bias_min`` plus a normal draw whose standard deviation is
    ``spread_frac`` of the lead time (``pred.degraded`` in the register). The draw is fixed per ``seed``,
    run, station and event kind, so the same event keeps the same error from one cycle to the next and
    the shrinking spread follows the lead time as the event nears. Nothing before ``t`` is predicted.
    """

    def __init__(
        self,
        process: ProcessTimes,
        register: Register | None = None,
        seed: int = 0,
        *,
        fixed_bias_min: float | None = None,
    ) -> None:
        reg = register or load()
        super().__init__(process, reg)
        model = reg.value("pred.degraded")
        self.bias_s = (
            float(model["bias_min"] if fixed_bias_min is None else fixed_bias_min) * SECONDS_PER_MINUTE
        )
        # a fixed bias (SCN-18, the automation-bias test) is a constant error: no random spread
        self.spread_frac = 0.0 if fixed_bias_min is not None else float(model["spread_frac"])
        self.seed = seed

    def _shift_s(self, e: EventPrediction, lead_s: float) -> float:
        z = random.Random(f"raildss-degraded/{self.seed}/{e.run_id}/{e.station}/{e.kind}").gauss(0.0, 1.0)
        return self.bias_s + z * self.spread_frac * lead_s

    def predict(
        self, estimator: StateEstimator, t: dt.datetime, orderings: Sequence[Ordering] = ()
    ) -> list[EventPrediction]:
        return self._degrade(super().predict(estimator, t, orderings), t)

    def sample(
        self,
        estimator: StateEstimator,
        t: dt.datetime,
        n: int,
        seed: int,
        orderings: Sequence[Ordering] = (),
    ) -> list[list[EventPrediction]]:
        """The Monte Carlo trajectories with the same per-event error as :meth:`predict` (issue #232)."""
        return [self._degrade(s, t) for s in super().sample(estimator, t, n, seed, orderings)]

    def _degrade(self, events: Sequence[EventPrediction], t: dt.datetime) -> list[EventPrediction]:
        out = []
        for e in events:
            shift = dt.timedelta(seconds=self._shift_s(e, (e.eta_p50 - t).total_seconds()))
            p50 = max(t, e.eta_p50 + shift)
            out.append(dataclasses.replace(e, eta_p50=p50, eta_p90=max(p50, e.eta_p90 + shift)))
        return out


def draw(u: float, p10: float, p50: float, p90: float) -> float:
    """The value at ``u`` of the quantile function through (0.1, P10), (0.5, P50) and (0.9, P90), linear in
    between and continued with the end slopes below P10 and above P90; never negative (issue #232)."""
    if u <= P50:
        q = p10 + (u - P10) * (p50 - p10) / (P50 - P10)
    else:
        q = p50 + (u - P50) * (p90 - p50) / (P90 - P50)
    return max(0.0, q)


def _longest(
    nodes: list[_Node], edges: Sequence[tuple[int, int, float, float, float]], col: int
) -> list[float]:
    """Earliest event times: longest path from the releases over the activity durations in column ``col``."""
    releases = [n.release[0] if col == P50_COL else n.release[1] for n in nodes]
    return _propagate(len(nodes), edges, [float(e[col]) for e in edges], releases)


def _propagate(
    n: int,
    edges: Sequence[tuple[int, int, float, float, float]],
    weights: Sequence[float],
    releases: list[float],
) -> list[float]:
    """Longest path from ``releases`` over the edges with ``weights`` (one per edge, in order)."""
    out_edges: dict[int, list[tuple[int, float]]] = defaultdict(list)
    indeg = [0] * n
    for e, w in zip(edges, weights, strict=True):
        out_edges[e[0]].append((e[1], w))
        indeg[e[1]] += 1
    time = list(releases)
    ready = [k for k, d in enumerate(indeg) if d == 0]
    done = 0
    while ready:
        u = ready.pop()
        done += 1
        for v, dur in out_edges[u]:
            time[v] = max(time[v], time[u] + dur)
            indeg[v] -= 1
            if indeg[v] == 0:
                ready.append(v)
    if done != n:
        raise CycleError("the plan orderings and train paths form a cycle")
    return time


# --------------------------------------------------------------------------- evaluation (FR-PRED-05)
@dataclass
class HorizonScore:
    horizon_min: float
    n: int = 0
    errors: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))  # method -> minutes

    def mae(self, method: str) -> float | None:
        e = self.errors.get(method) or []
        return statistics.fmean(abs(x) for x in e) if e else None

    def rmse(self, method: str) -> float | None:
        e = self.errors.get(method) or []
        return math.sqrt(statistics.fmean(x * x for x in e)) if e else None


METHODS = ("model", "lightgbm", "persistence", "schedule")


@dataclass
class EvalReport:
    train_days: list[dt.date]
    test_days: list[dt.date]
    tables_from_log: int
    loads_evaluated: int
    scores: list[HorizonScore]

    @property
    def methods(self) -> list[str]:
        """The methods scored (``lightgbm`` only when the register selects the model)."""
        return [m for m in METHODS if any(s.errors.get(m) for s in self.scores)]

    def render_markdown(self) -> str:
        train, test = self.train_days, self.test_days
        lines = [
            "# ETA accuracy on held-out real freight days (issue #72, FR-PRED-05)",
            "",
            "Generated by `python -m raildss_dss predict-eval --write`.",
            "",
            f"- Trained on {len(train)} days ({train[0]} to {train[-1]}); evaluated on {len(test)} "
            f"held-out days ({test[0]} to {test[-1]}), {self.loads_evaluated} loads.",
            f"- Process-time tables learnt from the log (n >= min samples): {self.tables_from_log}; "
            "the others fall back to the technical minimum plus the calibrated allowance.",
            "- Every departure of a held-out load predicts its arrivals downstream; an error is binned "
            "by its lead time (actual arrival minus departure) into the first horizon that covers it.",
            "- **model**: P50 running and dwell times from the training days. **lightgbm**: the same, "
            "with the running times from the quantile LightGBM model (issue #159, "
            "[freight-runtime-model.md](freight-runtime-model.md)) given what DS-3 shows at the departure: "
            "congestion and occupancy then, the hour and day of each run's P50 start. "
            "**persistence**: the speed of the load's last block persists. **schedule**: technical "
            "minimum plus allowance per block (what a planner would book; freight has no timetable).",
            "- Passenger ETAs are not evaluated: there is no real passenger running record (no NTES, C-03).",
            "",
            "| Horizon (min) | Predictions | "
            + " | ".join(f"MAE {m}" for m in self.methods)
            + " | "
            + " | ".join(f"RMSE {m}" for m in self.methods)
            + " |",
            "|---:|---:|" + "---:|" * (2 * len(self.methods)),
        ]

        def f(x: float | None) -> str:
            return f"{x:.1f}" if x is not None else "-"

        for s in self.scores:
            lines.append(
                f"| {s.horizon_min:g} | {s.n} | "
                + " | ".join(f(s.mae(m)) for m in self.methods)
                + " | "
                + " | ".join(f(s.rmse(m)) for m in self.methods)
                + " |"
            )
        lines.append("")
        lines.append("Errors in minutes (predicted minus actual arrival).")
        return "\n".join(lines) + "\n"


def evaluate(
    traces: Sequence[LogTrace], directory: PlanDirectory, register: Register | None = None
) -> tuple[EvalReport, ProcessTimes]:
    """Train on the first ``pred.train_days`` days of the log and score ETAs on the rest (with the
    LightGBM run-time model too when the register selects it)."""
    from raildss_dss import runtime_model as rm

    reg = register or load()
    train_days, test_days = split_days(traces, int(reg.value("pred.train_days")))
    train = set(train_days)
    learnt = rm.load_model(reg)
    process = ProcessTimes.from_log([t for t in traces if t.day in train], directory, reg, model=learnt)
    occupancy = rm.LogOccupancy(traces, directory) if learnt is not None else None
    horizons = sorted(float(h) for h in reg.value("pred.eval_horizons_min"))
    scores = [HorizonScore(h) for h in horizons]
    km = directory.km
    test = [t for t in traces if t.day not in train]
    for tr in test:
        cap = process.caps_kmh["loaded" if tr.loaded else "empty"]
        for i in range(1, len(tr.calls) - 1):
            origin, before = tr.calls[i], tr.calls[i - 1]
            tau = origin.dep or origin.arr
            last_s = (origin.arr - (before.dep or before.arr)).total_seconds()
            if last_s <= 0 or (before.station, origin.station) not in directory.blocks:
                continue
            speed = abs(km[origin.station] - km[before.station]) / last_s  # km per s, the last block
            model = sched = dist = light = 0.0
            standing = rm.stopped(origin)
            for j in range(i + 1, len(tr.calls)):
                a, b = tr.calls[j - 1], tr.calls[j]
                if (a.station, b.station) not in directory.blocks:
                    break
                if j - 1 > i:
                    dwell = process.freight_dwell(a.station, tr.loaded).p50
                    model += dwell
                    light += dwell
                    standing = dwell > 0
                model += process.freight_run(a.station, b.station, tr.loaded).p50
                if occupancy is not None:
                    block = directory.blocks[(a.station, b.station)]
                    when = tau + dt.timedelta(seconds=light)
                    ctx = rm.log_context(tr, a, b, block, tau, when, occupancy, directory, standing)
                    light += process.freight_run(a.station, b.station, tr.loaded, ctx).p50
                sched += process.technical_s(a.station, b.station, cap)
                dist += abs(km[b.station] - km[a.station])
                lead_min = (b.arr - tau).total_seconds() / SECONDS_PER_MINUTE
                if lead_min <= 0:
                    continue
                bin_ = next((s for s in scores if lead_min <= s.horizon_min), None)
                if bin_ is None:
                    break
                actual = (b.arr - tau).total_seconds()
                bin_.n += 1
                bin_.errors["model"].append((model - actual) / SECONDS_PER_MINUTE)
                if occupancy is not None:
                    bin_.errors["lightgbm"].append((light - actual) / SECONDS_PER_MINUTE)
                bin_.errors["persistence"].append((dist / speed - actual) / SECONDS_PER_MINUTE)
                bin_.errors["schedule"].append((sched - actual) / SECONDS_PER_MINUTE)
    report = EvalReport(train_days, test_days, len(process.runs) + len(process.dwells), len(test), scores)
    return report, process


def run_evaluation(register: Register | None = None) -> EvalReport:
    """Load the log (stage 1) and the published network, then :func:`evaluate`."""
    from raildss_etl.load import run_stage1

    reg = register or load()
    directory = PlanDirectory.from_published(register=reg)
    tables = run_stage1(write=False)[0]
    report, _ = evaluate(log_traces(tables, directory), directory, reg)
    return report
