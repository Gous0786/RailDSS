"""Per-cycle attribution of the predicted against the realised A5 change (issue #221, spec §12.5 M3-SC-2).

The loop releases an option when G3 predicts it beats doing nothing over the window: its
``weighted_delay_min`` delta (issue #216), the change in the window's priority-weighted delay. Whether that
gain reaches the day's A5 depends on which of the plan's decisions become orders and stay in force.

**Realised gain of a cycle.** The ground truth runs the day under the orders in force at the end of the loop
(:meth:`~raildss_orchestrator.loop.Orchestrator.orders_in_force`). Cycle k's realised gain is the A5 of the
day under the orders of cycles before k, minus the A5 under the orders of cycles up to k (the same day, seed
and disruptions; a later order at a train and station replaces an earlier one, as in the loop). The gains add
up: over every cycle they are BL-0's A5 minus the arm's. A cycle whose orders were all withdrawn, replaced or
declined realises nothing. Each distinct prefix of orders costs one replay of the day, forked in parallel
where the platform allows (``opt.parallel``).

**Predicted gain of a cycle.** The G3 gain of the best option accepted in it (by the KPI the loop ranks with,
``opt.judge_horizon``): the options of one cycle are whole plans judged over the same window, so their gains
do not add. It is given on both horizons: the window's (minus ``weighted_delay_min``) and, when G3 measured
it, the settle horizon's (minus ``a5_settled_min``: the window's trains' A5 once they have left the
section, #223).

The Spearman rank correlation between predicted and realised, over the cycles that accepted an option, is the
measure #223 improves (M3-SC-2: at least 0.5); it is given for each horizon.
"""

from __future__ import annotations

import datetime as dt
import multiprocessing
import statistics
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from raildss_twin import run
from raildss_twin.kpi_eval import run_arm
from raildss_twin.sandbox import A5_SETTLED

from .loop import InForce, Orchestrator, RunSummary, commitments_of
from .model import KPI_RANK, rank_delta
from .twin import standing_directives

A5 = "A5_weighted_delay_train_min"
ISSUED = "ORDER_ISSUED"


@dataclass
class CycleGain:
    cycle: int
    now_s: float
    candidate: str  # the accepted option with the largest predicted gain ("" when none was accepted)
    predicted_min: float | None  # G3's predicted window gain (weighted delay-min; positive: better)
    realised_min: float  # the day's A5 change its orders in force make (train-min; positive: better)
    orders_issued: int  # control orders of the options accepted in the cycle
    orders_in_force: int  # of those, in force at the end (not withdrawn, replaced or declined)
    decisions: int  # the accepted plan's decisions
    without_order: int  # its decisions no order of the cycle carries
    predicted_settled_min: float | None = None  # its predicted gain on the settle horizon (#223)


@dataclass
class Attribution:
    rows: list[CycleGain]
    a5_none: float  # the day with no order (BL-0 under the same disruptions)
    a5_all: float  # the day under every order in force (the arm)
    replays: int
    spearman: float | None  # over the window's predicted gain
    notes: list[str] = field(default_factory=list)
    spearman_settled: float | None = None  # over the settle horizon's (issue #223)

    @property
    def predicted_total(self) -> float:
        return sum(r.predicted_min or 0.0 for r in self.rows)

    @property
    def predicted_settled_total(self) -> float:
        return sum(r.predicted_settled_min or 0.0 for r in self.rows)

    @property
    def realised_total(self) -> float:
        return self.a5_none - self.a5_all

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Attribution:
        return cls(
            rows=[CycleGain(**r) for r in d["rows"]],
            a5_none=float(d["a5_none"]),
            a5_all=float(d["a5_all"]),
            replays=int(d["replays"]),
            spearman=d["spearman"],
            notes=list(d.get("notes", [])),
            spearman_settled=d.get("spearman_settled"),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "a5_none": self.a5_none,
            "a5_all": self.a5_all,
            "replays": self.replays,
            "spearman": self.spearman,
            "spearman_settled": self.spearman_settled,
            "predicted_total": self.predicted_total,
            "predicted_settled_total": self.predicted_settled_total,
            "realised_total": self.realised_total,
            "rows": [vars(r) for r in self.rows],
            "notes": self.notes,
        }


def spearman(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Spearman's rank correlation (average ranks for ties); None for fewer than two pairs or a constant
    series."""

    def ranks(v: Sequence[float]) -> list[float]:
        order = sorted(range(len(v)), key=lambda i: v[i])
        out = [0.0] * len(v)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
                j += 1
            for k in range(i, j + 1):
                out[order[k]] = statistics.fmean((i, j)) + 1
            i = j + 1
        return out

    if len(xs) != len(ys) or len(xs) <= 1:
        return None
    rx, ry = ranks(xs), ranks(ys)
    if len(set(rx)) == 1 or len(set(ry)) == 1:
        return None
    return statistics.correlation(rx, ry)


def cycle_of_orders(summary: RunSummary, orders: Sequence[InForce]) -> dict[str, int]:
    """order id -> the cycle that released its recommendation (an order of a re-planned recommendation goes to
    the last cycle before it was issued)."""
    by_rec = {o.rec_id: c.cycle for c in summary.cycles for o in c.released}
    starts = [(c.now_s, c.cycle) for c in summary.cycles]
    out = {}
    for o in orders:
        k = by_rec.get(o.rec_id)
        if k is None:
            k = max((c for t, c in starts if t <= o.issued_s), default=0)
        out[o.order_id] = k
    return out


# the job of the forked replays: set before the pool forks, read by the workers (nothing large is pickled)
_JOB: Callable[[int], float] | None = None


def _replay(i: int) -> float:
    assert _JOB is not None
    return _JOB(i)


def _map(job: Callable[[int], float], n: int, workers: int, fork: bool) -> list[float]:
    global _JOB
    if not fork or workers <= 1 or n <= 1 or "fork" not in multiprocessing.get_all_start_methods():
        return [job(i) for i in range(n)]
    _JOB = job
    try:
        with ProcessPoolExecutor(min(workers, n), mp_context=multiprocessing.get_context("fork")) as pool:
            return list(pool.map(_replay, range(n)))
    finally:
        _JOB = None


def attribute(
    world: run.World,
    day: dt.date,
    loop: Orchestrator,
    summary: RunSummary,
    *,
    closures: Sequence[Any],
    exit_windows: Mapping[str, list[tuple[float, float]]],
    incidents: Sequence[Any] = (),
    entry_delays: Mapping[str, float] | None = None,
    fork: bool | None = None,
) -> Attribution:
    """The predicted and realised gain of every cycle that accepted an option or left an order in force."""
    orders = loop.orders_in_force()
    cycle = cycle_of_orders(summary, orders)
    accepted = {
        c.cycle: [o for o in c.released if o.status == ISSUED] for c in summary.cycles
    }  # the options accepted in each cycle
    cycles = sorted({k for k, opts in accepted.items() if opts} | set(cycle.values()))
    # one replay per distinct prefix of orders: before the first cycle, and after each cycle that adds one
    prefixes: list[list[InForce]] = [[]]
    at: dict[int, int] = {}  # cycle -> index of the prefix after it
    for k in cycles:
        mine = [o for o in orders if cycle[o.order_id] == k]
        if mine:
            prefixes.append([o for o in orders if cycle[o.order_id] <= k])
        at[k] = len(prefixes) - 1
    scope = f"day {day.isoformat()}"
    same = {
        "closures": closures,
        "exit_windows": exit_windows,
        "incidents": incidents,
        "entry_delays": entry_delays,
    }

    def a5_of(i: int) -> float:
        holds, lines, ends = commitments_of(prefixes[i])
        directives = standing_directives(
            world,
            day,
            holds=holds,
            lines=lines,
            terminations=ends,
            **same,  # type: ignore[arg-type]
        )
        return float(run_arm(world, day, "attribution", scope, directives=directives).kpis[A5])

    par = world.register.value("opt.parallel")
    a5 = _map(a5_of, len(prefixes), int(par["workers"]), bool(par["fork"]) if fork is None else fork)
    rows = []
    by_cycle = {c.cycle: c for c in summary.cycles}
    for k in cycles:
        rec = by_cycle[k]
        opts = accepted.get(k, [])
        best = max(opts, key=lambda o: -(rank_delta(o.kpi_delta, loop.rank_kpi) or 0.0), default=None)
        predicted = None if best is None or KPI_RANK not in best.kpi_delta else -best.kpi_delta[KPI_RANK]
        settled = None if best is None or A5_SETTLED not in best.kpi_delta else -best.kpi_delta[A5_SETTLED]
        plan = next((c for c in rec.candidates if best is not None and c.name == best.candidate), None)
        issued = sum(len(o.actions) for o in opts)
        before = at[cycles[cycles.index(k) - 1]] if cycles.index(k) else 0
        rows.append(
            CycleGain(
                cycle=k,
                now_s=rec.now_s,
                candidate=best.candidate if best is not None else "",
                predicted_min=predicted,
                realised_min=a5[before] - a5[at[k]],
                orders_issued=issued,
                orders_in_force=sum(1 for o in orders if cycle[o.order_id] == k),
                decisions=plan.decisions if plan is not None else 0,
                without_order=max(0, (plan.decisions if plan is not None else 0) - issued),
                predicted_settled_min=settled,
            )
        )
    return Attribution(
        rows=rows,
        a5_none=a5[0],
        a5_all=a5[-1],
        replays=len(prefixes),
        spearman=_rho(rows, lambda r: r.predicted_min),
        spearman_settled=_rho(rows, lambda r: r.predicted_settled_min),
    )


def _rho(rows: Sequence[CycleGain], predicted: Callable[[CycleGain], float | None]) -> float | None:
    paired = [(p, r.realised_min) for r in rows if (p := predicted(r)) is not None]
    return spearman([p for p, _ in paired], [q for _, q in paired]) if paired else None


def _fmt(x: float | None, spec: str = "+.1f") -> str:
    return "-" if x is None else format(x, spec)


def markdown(att: Attribution, title: str = "Gain attribution") -> str:
    """The per-cycle table (issue #221)."""
    out = [
        f"### {title}",
        "",
        "Predicted: G3's gain of the accepted option (weighted delay-min), over the window and over the "
        "settle horizon (the window's trains until they have left the section, #223). Realised: the day's "
        f"A5 change its cycle's orders in force make (train-min; positive is better). Day A5 with no order "
        f"{att.a5_none:.0f}, under every order in force {att.a5_all:.0f}: realised in total "
        f"{att.realised_total:+.0f} against {att.predicted_total:+.0f} predicted over the window and "
        f"{att.predicted_settled_total:+.0f} over the settle horizon. Spearman rank correlation (predicted, "
        f"realised) over {sum(r.predicted_min is not None for r in att.rows)} cycles: window "
        f"{_fmt(att.spearman, '.2f')}, settle horizon {_fmt(att.spearman_settled, '.2f')}. "
        f"{att.replays} replays of the day.",
        "",
        *(f"Note: {n}." for n in att.notes),
        *([""] if att.notes else []),
        "| Cycle | Time | Option | Predicted, window (min) | Predicted, settle (min) | Realised (min) | "
        "Orders issued | In force at the end | Plan decisions | Without an order |",
        "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in att.rows:
        clock = (dt.datetime.min + dt.timedelta(seconds=r.now_s)).strftime("%H:%M")
        out.append(
            f"| {r.cycle} | {clock} | {r.candidate or '-'} | {_fmt(r.predicted_min)} | "
            f"{_fmt(r.predicted_settled_min)} | {r.realised_min:+.1f} | "
            f"{r.orders_issued} | {r.orders_in_force} | {r.decisions} | {r.without_order} |"
        )
    return "\n".join(out) + "\n"
