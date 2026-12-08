"""CP-SAT model of a DISPLIB 2025 problem (spec FR-OPT-01, DS-6 (b); issue #76).

``solve`` takes the solver-facing IR as a DISPLIB document (``Instance.to_displib()``, #74) and
returns a DISPLIB solution, so the independent G1 evaluator (#77) can check it. The model:

* **Paths.** A presence literal per operation and one per successor edge. The entry (index 0) and the
  exit (the last one) are present; a present operation with successors takes exactly one outgoing
  edge, and every present operation but the entry has exactly one incoming edge.
* **Times.** A start per operation within ``[start_lb, start_ub]``. Along a chosen edge the next
  operation starts at least ``min_duration`` later, and the operation ends when it does.
* **Resources.** Each use is an optional interval from the start to the end plus the release time;
  the intervals of a resource do not overlap (DISPLIB resources are exclusive).
* **Objective.** ``op_delay``: ``coeff * max(0, t - threshold) + increment * [t > threshold]``.
* **Direction gates** (issue #153). Operations on a reversible line (``gate: [line, direction]``) of trains
  of opposite directions do not overlap: one train's whole run over the line (from its first operation's
  start to its last one's end plus release) is before or after the other's. Trains of one direction
  follow each other block by block (the resource terms).
* **Unavailable resources** (issue #153). A line block makes its resources unavailable over a window: a
  fixed interval in the resource's no-overlap.
* **Closed exits** (issue #157, FR-OPT-20). An operation with ``closed`` windows (the final hop of a train
  leaving through an exit whose boundary acceptance window is shut) ends before each window or starts after
  it: the train waits at the last block station.
* **Hint.** A known feasible schedule (the BL-0 twin's, FR-OPT-03) can warm-start the search.
* **Rolling horizon** (issue #152, FR-OPT-07). ``fixed`` operations (frozen decisions and accepted orders)
  must be used and end within their bounds. ``preferred`` operations (the previous plan's decisions)
  are kept by a stability penalty: ``per_s`` per second their end moves and ``drop`` when the operation
  is not used. ``delay_cap`` bounds the delay objective, e.g. by the greedy hint's, so the plan is never
  worse than greedy on the delay objective (DSC-07).

Events of equal time are ordered so that a train releasing a resource comes before the train that
takes it (the DISPLIB global-order rule).
"""

from __future__ import annotations

import itertools
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ortools.sat.python import cp_model
from pydantic import BaseModel, Field

Problem = Mapping[str, Any]
Path = list[tuple[int, int]]  # [(operation index, start time)] from entry to exit


class SolveResult(BaseModel):
    status: str
    objective: float | None = None  # the delay objective (op_delay components), without stability
    stability: float | None = None  # the stability penalty of the solution (rolling horizon)
    bound: float | None = None
    wall_s: float
    build_s: float | None = None  # building the model, before the solver starts (issue #158)
    # the solver's deterministic time used (issue #220); with a deterministic limit the result does not depend
    # on the machine's load, unless the wall-clock safety cap stopped it first (``wall_capped``)
    deterministic_time: float | None = None
    wall_capped: bool = False
    # FR-OPT-16 (issue #236): with named assumptions, an infeasible model's sufficient assumptions for
    # infeasibility, by name (a conflicting set; None when the model is not infeasible or had none)
    core: list[str] | None = None
    first_feasible_s: float | None = None
    trajectory: list[tuple[float, float]] = Field(default_factory=list)  # (wall s, objective) improvements
    solution: dict[str, Any] | None = None
    size: dict[str, int] = Field(default_factory=dict)


class _Progress(cp_model.CpSolverSolutionCallback):
    def __init__(self, t0: float) -> None:
        super().__init__()
        self.t0 = t0
        self.points: list[tuple[float, float]] = []

    def on_solution_callback(self) -> None:
        self.points.append((round(time.perf_counter() - self.t0, 3), self.objective_value))


def _horizon(problem: Problem) -> int:
    """A time no schedule needs to pass: the latest bound (or start lower bound, issue #238: a DISPLIB
    operation may have only a lower bound) plus every duration and release time, as if all ran in turn."""
    ops = [op for t in problem["trains"] for op in t]
    bounds = [int(op["start_ub"]) for op in ops if "start_ub" in op]
    bounds += [int(op.get("start_lb", 0)) for op in ops]
    bounds += [int(u["end"]) for u in problem.get("unavailable", [])]  # a block can outlast every bound
    durs = sum(int(op.get("min_duration", 0)) for op in ops)
    durs += sum(int(r.get("release_time", 0)) for op in ops for r in op.get("resources", []))
    return max(bounds, default=0) + min(durs, 7 * 24 * 3600) + 1


def _uses(op: Mapping[str, Any]) -> dict[str, int]:
    """An operation's resources and their release times; a resource listed twice (DISPLIB allows it, issue
    #238) is one use with the longer release."""
    out: dict[str, int] = {}
    for u in op.get("resources", []):
        res = str(u["resource"])
        out[res] = max(out.get(res, 0), int(u.get("release_time", 0)))
    return out


def _gate_runs(ops: Sequence[Mapping[str, Any]]) -> list[tuple[str, str, int, int]]:
    """A train's runs over reversible lines: ``(gate, direction, first op, last op)`` per chain of
    operations on one gate (alternative chains on other lines are other runs)."""
    runs: list[tuple[str, str, int, int]] = []
    for oi, op in enumerate(ops):
        g = op.get("gate")
        if not g:
            continue
        gate, direction = str(g[0]), str(g[1])
        preds = [pi for pi, p in enumerate(ops) if oi in p.get("successors", []) and p.get("gate")]
        if any(ops[pi]["gate"][0] == gate for pi in preds):
            continue  # inside a chain: the run starts at its first operation
        last = oi
        while True:
            nxt = [n for n in ops[last].get("successors", []) if (ops[n].get("gate") or [None])[0] == gate]
            if not nxt:
                break
            last = nxt[0]
        runs.append((gate, direction, oi, last))
    return runs


def _event_order(
    m: cp_model.CpModel,
    trains: Sequence[Sequence[Mapping[str, Any]]],
    x: Sequence[Sequence[Any]],
    s: Sequence[Sequence[Any]],
    end: Sequence[Sequence[Any]],
    edges: Sequence[Mapping[tuple[int, int], Any]],
    handovers: Mapping[str, Sequence[tuple[int, int]]],
) -> None:
    """DISPLIB's global event order (issue #238): a rank per operation start; an operation's release rank is
    its successor's start rank; a train taking a resource at the instant another releases it (zero release
    time) ranks after that release."""
    n = sum(len(ops) for ops in trains) + 1
    rank = [[m.new_int_var(0, n, f"r{ti}_{oi}") for oi in range(len(ops))] for ti, ops in enumerate(trains)]
    leave = [[m.new_int_var(0, n, f"q{ti}_{oi}") for oi in range(len(ops))] for ti, ops in enumerate(trains)]
    for ti, ed in enumerate(edges):
        for (oi, nj), e in ed.items():
            m.add(leave[ti][oi] == rank[ti][nj]).only_enforce_if(e)
    for res, uses in handovers.items():
        for ta, oa in uses:
            for tb, ob in uses:
                if ta == tb:
                    continue
                on = [x[ta][oa], x[tb][ob]]
                tie = m.new_bool_var(f"h{res}_{ta}_{oa}_{tb}_{ob}")
                m.add(end[ta][oa] == s[tb][ob]).only_enforce_if([tie, *on])
                m.add(end[ta][oa] != s[tb][ob]).only_enforce_if([~tie, *on])
                m.add(leave[ta][oa] < rank[tb][ob]).only_enforce_if([tie, *on])


def paths_from_solution(problem: Problem, solution: Mapping[str, Any]) -> dict[int, Path]:
    out: dict[int, Path] = defaultdict(list)
    for e in solution["events"]:
        out[int(e["train"])].append((int(e["operation"]), int(e["time"])))
    return dict(out)


def order_events(problem: Problem, paths: Mapping[int, Path]) -> list[dict[str, int]]:
    """DISPLIB events in global order: by time, a train's own events in path order (operations may last 0 s,
    issue #238), and a releasing train before the train that takes the resource."""
    trains = problem["trains"]
    events = []
    for ti, path in paths.items():
        for n, (oi, t) in enumerate(path):
            ended = path[n - 1][0] if n else None
            released = (
                {str(r["resource"]) for r in trains[ti][ended].get("resources", [])}
                if ended is not None
                else set()
            )
            taken = {str(r["resource"]) for r in trains[ti][oi].get("resources", [])}
            events.append((t, ti, oi, released, taken, n))
    by_time: dict[int, list[Any]] = defaultdict(list)
    for ev in events:
        by_time[ev[0]].append(ev)
    ordered: list[dict[str, int]] = []
    for t in sorted(by_time):
        group = sorted(by_time[t], key=lambda e: (e[1], e[-1]))
        after: dict[int, set[int]] = {i: set() for i in range(len(group))}
        for i, a in enumerate(group):
            for j, b in enumerate(group):
                if a[1] != b[1] and a[3] & b[4]:
                    after[j].add(i)  # b takes what a releases: a first
                elif a[1] == b[1] and a[-1] < b[-1]:
                    after[j].add(i)  # one train's operations in the order of its path
        done: list[int] = []
        left = set(range(len(group)))
        while left:
            ready = sorted(i for i in left if not (after[i] & left)) or sorted(
                left
            )  # a cycle: keep stable order
            done.append(ready[0])
            left.remove(ready[0])
        ordered += [{"time": t, "train": group[i][1], "operation": group[i][2]} for i in done]
    return ordered


def objective_of(problem: Problem, paths: Mapping[int, Path]) -> float:
    starts = {(ti, oi): t for ti, p in paths.items() for oi, t in p}
    total = 0.0
    for c in problem.get("objective", []):
        t = starts.get((int(c["train"]), int(c["operation"])))
        if t is not None:
            thr = float(c.get("threshold", 0))
            total += float(c.get("coeff", 0)) * max(0.0, t - thr) + float(c.get("increment", 0)) * (t > thr)
    return total


Fixed = tuple[int, int, int, int]  # (train, operation, end lower bound, end upper bound)
Op = tuple[int, int]  # (train, operation)


@dataclass(frozen=True)
class Assume:
    """A named constraint the solve may give up to explain an infeasible model (FR-OPT-16, issue #236).

    ``kind``: ``end_ge`` / ``end_le`` (whichever of ``ops`` the train uses ends no earlier / no later than
    ``value``), ``start_le`` (starts no later than ``value``), ``use`` (one of ``ops`` is used), ``avoid``
    (none of ``ops`` is used), ``before`` (the used one of ``ops`` ends strictly before the used one of
    ``other``), ``fixed`` (one of ``ops`` is used and ends within ``value``..``upper``)."""

    name: str
    kind: str
    ops: tuple[Op, ...]
    value: int = 0
    other: tuple[Op, ...] = ()
    upper: int = 0


Preferred = tuple[int, int, int]  # (train, operation, end): an operation of the previous plan


def stability_of(paths: Mapping[int, Path], preferred: Sequence[Preferred], per_s: int, drop: int) -> float:
    """Stability penalty of a schedule: ``per_s`` per second a preferred operation's end moves, ``drop``
    when it is not used. An operation ends when the train starts its next one."""
    ends = {(ti, a): t for ti, p in paths.items() for (a, _), (_, t) in itertools.pairwise(p)}
    total = 0.0
    for ti, oi, t in preferred:
        e = ends.get((ti, oi))
        total += drop if e is None else per_s * abs(e - t)
    return total


def solve(
    problem: Problem,
    *,
    time_limit_s: float,
    workers: int,
    hint: Mapping[str, Any] | None = None,
    seed: int = 0,
    fixed: Sequence[Fixed] = (),
    preferred: Sequence[Preferred] = (),
    stability: tuple[int, int] = (0, 0),
    delay_cap: float | None = None,
    deterministic_time: float | None = None,
    assume: Sequence[Assume] = (),
    strict_order: bool = False,
) -> SolveResult:
    """Build and solve the CP-SAT model; the result carries a DISPLIB solution when one is found.

    ``deterministic_time`` (issue #220, evaluation) makes the solve reproducible: the search stops after that
    much of CP-SAT's deterministic time instead of a wall-clock budget, and its workers are interleaved
    deterministically (``interleave_search``, with more than one), so the same model and seed give the same
    solution on any machine and load. ``time_limit_s`` is then only a wall-clock safety cap; a solve it
    stops is flagged ``wall_capped`` (not reproducible).

    ``assume`` (FR-OPT-16, issue #236): named constraints, each enforced by a literal the solve assumes;
    when they cannot all hold, ``core`` names a conflicting set of them (CP-SAT's sufficient assumptions
    for infeasibility).

    ``strict_order`` (issue #238): DISPLIB's event order. Two uses of a resource may touch (one released at
    the instant the other takes it) only when the release can come first: with a zero release time, the
    resource is released when its train starts its next operation, so that start must precede the other
    train's in the event order. A cycle of such handovers (two trains swapping two resources at the same
    instant) is then infeasible, as DISPLIB requires; without it the model allows it and G1 rejects the
    plan."""
    called = time.perf_counter()
    trains: Sequence[Sequence[Mapping[str, Any]]] = problem["trains"]
    horizon = _horizon(problem)
    m = cp_model.CpModel()
    x: list[list[Any]] = []
    s: list[list[Any]] = []
    end: list[list[Any]] = []
    edges: list[dict[tuple[int, int], Any]] = []
    by_resource: dict[str, list[Any]] = defaultdict(list)
    # gate -> [(train, direction, start, end + release, presence)]: one run over a reversible line each
    gated: dict[str, list[tuple[int, str, Any, Any, Any]]] = defaultdict(list)
    handovers: dict[str, list[tuple[int, int]]] = defaultdict(list)  # uses released as the train moves on
    for ti, ops in enumerate(trains):
        xs, ss, es = [], [], []
        for oi, op in enumerate(ops):
            lb = int(op.get("start_lb", 0))
            ub = min(int(op["start_ub"]), horizon) if "start_ub" in op else horizon
            xs.append(m.new_bool_var(f"x{ti}_{oi}"))
            ss.append(m.new_int_var(lb, max(lb, ub), f"s{ti}_{oi}"))
            es.append(m.new_int_var(0, 2 * horizon, f"e{ti}_{oi}"))
        m.add(xs[0] == 1)
        m.add(xs[-1] == 1)
        inc: dict[int, list[Any]] = defaultdict(list)
        ed: dict[tuple[int, int], Any] = {}
        for oi, op in enumerate(ops):
            succ = [int(n) for n in op.get("successors", [])]
            if not succ:
                m.add(es[oi] == ss[oi] + int(op["min_duration"])).only_enforce_if(xs[oi])
                continue
            out = []
            for nj in succ:
                e = m.new_bool_var(f"y{ti}_{oi}_{nj}")
                ed[(oi, nj)] = e
                out.append(e)
                inc[nj].append(e)
                m.add(ss[nj] >= ss[oi] + int(op["min_duration"])).only_enforce_if(e)
                m.add(es[oi] == ss[nj]).only_enforce_if(e)
            m.add(sum(out) == xs[oi])
        for oi in range(1, len(ops)):
            m.add(sum(inc[oi]) == xs[oi])
        for oi, op in enumerate(ops):
            for res, rel in _uses(op).items():
                # DISPLIB (issue #238): a train whose next operation uses the same resource keeps holding it,
                # so the release time counts only when it leaves the resource
                keep = [ed[(oi, nj)] for nj in op.get("successors", []) if res in _uses(ops[int(nj)])]
                held: Any = es[oi] + rel
                if rel and keep:
                    held = m.new_int_var(0, 3 * horizon, f"w{ti}_{oi}_{res}")
                    m.add(held == es[oi] + rel * (1 - sum(keep)))
                size = m.new_int_var(0, 3 * horizon, f"z{ti}_{oi}_{res}")
                iv = m.new_optional_interval_var(ss[oi], size, held, xs[oi], f"i{ti}_{oi}")
                by_resource[res].append(iv)
                if rel == 0 or keep:
                    handovers[res].append((ti, oi))
        for gate, direction, first, last in _gate_runs(ops):
            rel = max((int(u.get("release_time", 0)) for u in ops[last].get("resources", [])), default=0)
            gated[gate].append((ti, direction, ss[first], es[last] + rel, xs[first]))
        x.append(xs)
        s.append(ss)
        end.append(es)
        edges.append(ed)
    for k, u in enumerate(problem.get("unavailable", [])):
        a, z = int(u["start"]), int(u["end"])
        by_resource[str(u["resource"])].append(m.new_fixed_size_interval_var(a, max(0, z - a), f"u{k}"))
    if strict_order:
        _event_order(m, trains, x, s, end, edges, handovers)
    for ivs in by_resource.values():
        if len(ivs) > 1:
            m.add_no_overlap(ivs)
    for ti, ops in enumerate(trains):
        for oi, op in enumerate(ops):
            for k, (a, z) in enumerate(op.get("closed", [])):
                before = m.new_bool_var(f"c{ti}_{oi}_{k}")
                m.add(end[ti][oi] <= int(a)).only_enforce_if([x[ti][oi], before])
                m.add(s[ti][oi] >= int(z)).only_enforce_if([x[ti][oi], ~before])
    for gate, runs in gated.items():
        for (ta, da, sa, ea, pa), (tb, db, sb, eb, pb) in itertools.combinations(runs, 2):
            if ta == tb or da == db:
                continue
            before = m.new_bool_var(f"g{gate}_{ta}_{tb}")  # a's run over the line before b's
            m.add(ea <= sb).only_enforce_if([pa, pb, before])
            m.add(eb <= sa).only_enforce_if([pa, pb, ~before])
    terms = []
    for k, c in enumerate(problem.get("objective", [])):
        ti, oi = int(c["train"]), int(c["operation"])
        thr = int(c.get("threshold", 0))
        coeff, incr = int(c.get("coeff", 0)), int(c.get("increment", 0))
        d = m.new_int_var(0, 2 * horizon, f"d{k}")
        m.add(d >= s[ti][oi] - thr).only_enforce_if(x[ti][oi])
        terms.append(coeff * d)
        if incr:
            late = m.new_bool_var(f"l{k}")
            m.add(s[ti][oi] <= thr).only_enforce_if([x[ti][oi], ~late])
            terms.append(incr * late)
    for ti, oi, lo, hi in fixed:
        m.add(x[ti][oi] == 1)
        m.add(end[ti][oi] >= lo)
        m.add(end[ti][oi] <= hi)
    if delay_cap is not None:
        m.add(sum(terms) <= int(delay_cap))
    literals = {}
    for asm in assume:
        lit = m.new_bool_var(asm.name)
        literals[lit.index] = asm.name
        used = [x[ti][oi] for ti, oi in asm.ops]
        if asm.kind == "use":
            m.add(sum(used) >= 1).only_enforce_if(lit)
        elif asm.kind == "avoid":
            m.add(sum(used) == 0).only_enforce_if(lit)
        elif asm.kind == "fixed":
            m.add(sum(used) >= 1).only_enforce_if(lit)
            for ti, oi in asm.ops:
                m.add(end[ti][oi] >= asm.value).only_enforce_if([lit, x[ti][oi]])
                m.add(end[ti][oi] <= asm.upper).only_enforce_if([lit, x[ti][oi]])
        elif asm.kind in ("end_ge", "end_le", "start_le"):
            for ti, oi in asm.ops:
                var = s[ti][oi] if asm.kind == "start_le" else end[ti][oi]
                ct = var >= asm.value if asm.kind == "end_ge" else var <= asm.value
                m.add(ct).only_enforce_if([lit, x[ti][oi]])
        elif asm.kind == "before":
            for (ti, oi), (tj, oj) in itertools.product(asm.ops, asm.other):
                m.add(end[ti][oi] < end[tj][oj]).only_enforce_if([lit, x[ti][oi], x[tj][oj]])
        else:
            raise ValueError(f"unknown assumption kind {asm.kind!r}")
        m.add_assumption(lit)
    per_s, drop = stability
    penalties = []
    for k, (ti, oi, t) in enumerate(preferred):
        dev = m.new_int_var(0, 2 * horizon, f"dev{k}")
        m.add(dev >= end[ti][oi] - t).only_enforce_if(x[ti][oi])
        m.add(dev >= t - end[ti][oi]).only_enforce_if(x[ti][oi])
        penalties.append(per_s * dev + drop * (1 - x[ti][oi]))
    m.minimize(sum(terms) + sum(penalties))
    if hint is not None:
        for ti, path in paths_from_solution(problem, hint).items():
            on = {oi for oi, _ in path}
            for oi in range(len(trains[ti])):
                m.add_hint(x[ti][oi], oi in on)
            for oi, t in path:
                m.add_hint(s[ti][oi], t)
            chosen = {(a, b) for (a, _), (b, _) in itertools.pairwise(path)}
            for key, e in edges[ti].items():
                m.add_hint(e, key in chosen)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_s
    solver.parameters.num_search_workers = workers
    solver.parameters.random_seed = seed
    if deterministic_time is not None:
        solver.parameters.max_deterministic_time = deterministic_time
        if workers > 1:  # parallel workers are deterministic only interleaved
            solver.parameters.interleave_search = True
    t0 = time.perf_counter()
    progress = _Progress(t0)
    status = solver.solve(m, progress)
    wall = round(time.perf_counter() - t0, 3)
    name = solver.status_name(status)
    dtime = float(solver.deterministic_time)
    result = SolveResult(
        status=name,
        wall_s=wall,
        build_s=round(t0 - called, 3),
        deterministic_time=round(dtime, 3),
        wall_capped=deterministic_time is not None
        and status not in (cp_model.OPTIMAL, cp_model.INFEASIBLE)
        and dtime < deterministic_time
        and wall >= time_limit_s,
        trajectory=progress.points,
        first_feasible_s=progress.points[0][0] if progress.points else None,
        size={
            "trains": len(trains),
            "operations": sum(len(o) for o in trains),
            "resources": len(by_resource),
            "booleans": sum(len(xs) for xs in x) + sum(len(e) for e in edges),
        },
    )
    if status == cp_model.INFEASIBLE and literals:
        result.core = sorted(literals[i] for i in solver.sufficient_assumptions_for_infeasibility())
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        paths: dict[int, Path] = {}
        for ti in range(len(trains)):
            path, oi = [], 0
            while True:
                path.append((oi, solver.value(s[ti][oi])))
                nxt = [nj for (a, nj), e in edges[ti].items() if a == oi and solver.value(e)]
                if not nxt:
                    break
                oi = nxt[0]
            paths[ti] = path
        value = objective_of(problem, paths)
        result.objective = value
        result.stability = stability_of(paths, preferred, per_s, drop)
        result.bound = solver.best_objective_bound
        result.solution = {"objective_value": value, "events": order_events(problem, paths)}
    return result
