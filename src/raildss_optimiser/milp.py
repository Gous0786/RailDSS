"""A MILP formulation of the DISPLIB rescheduling model, to cross-check CP-SAT (spec §13 M3; issue #237).

The same problem as :mod:`raildss_optimiser.cpsat` (a DISPLIB 2025 document with the RailDSS extensions),
written as a mixed-integer linear program with big-M constraints and solved by a MILP solver through
OR-Tools' linear solver wrapper (SCIP by default, HiGHS on request):

* **Paths.** A binary per operation and per successor edge, with the same flow constraints: the entry and the
  exit are used, a used operation with successors takes one outgoing edge, every used operation but the
  entry has one incoming edge.
* **Times.** A start (within ``[start_lb, start_ub]``) and an end per operation. Along a chosen edge the next
  operation starts at least ``min_duration`` later and the operation ends when it starts.
* **Resources.** Two used operations on one resource do not overlap (end plus release time before the other's
  start): an order binary per pair. Unavailable windows, closed exits and the direction gates of reversible
  lines are disjunctions of the same kind.
* **Objective.** ``op_delay``: ``coeff * max(0, start - threshold) + increment * [start > threshold]``.

The plan is warm-started from a known schedule (the greedy hint) where the solver takes hints. The result
is a :class:`~raildss_optimiser.cpsat.SolveResult` with the objective, the solver's bound and a DISPLIB
solution, which G1 checks like any other.
"""

from __future__ import annotations

import itertools
import time
from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from ortools.linear_solver import pywraplp

from .cpsat import Problem, SolveResult, _gate_runs, _horizon, objective_of, order_events, paths_from_solution

BIG_M_HORIZONS = 3  # big-M as a multiple of the horizon: larger than any time difference in the model
MS_PER_S = 1000
PAIR = 2  # operations compared two at a time
CHOSEN = 0.5  # a binary's value above which it is taken as 1
STATUS = {
    pywraplp.Solver.OPTIMAL: "OPTIMAL",
    pywraplp.Solver.FEASIBLE: "FEASIBLE",
    pywraplp.Solver.INFEASIBLE: "INFEASIBLE",
    pywraplp.Solver.UNBOUNDED: "UNBOUNDED",
    pywraplp.Solver.ABNORMAL: "ABNORMAL",
    pywraplp.Solver.NOT_SOLVED: "UNKNOWN",
}


def solve(
    problem: Problem,
    *,
    time_limit_s: float,
    backend: str = "SCIP",
    hint: Mapping[str, Any] | None = None,
) -> SolveResult:
    """Build and solve the MILP; the result carries a DISPLIB solution when one is found."""
    called = time.perf_counter()
    trains = problem["trains"]
    horizon = _horizon(problem)
    big = float(BIG_M_HORIZONS * horizon)
    solver = pywraplp.Solver.CreateSolver(backend)
    if solver is None:
        raise RuntimeError(f"the MILP backend {backend!r} is not available in this OR-Tools build")
    inf = solver.infinity()
    x: list[list[Any]] = []
    s: list[list[Any]] = []
    end: list[list[Any]] = []
    edges: list[dict[tuple[int, int], Any]] = []
    uses: dict[str, list[tuple[int, int, int]]] = defaultdict(list)  # resource -> [(train, op, release)]
    gated: dict[str, list[tuple[int, str, int, int, int]]] = defaultdict(list)
    for ti, ops in enumerate(trains):
        xs, ss, es = [], [], []
        for oi, op in enumerate(ops):
            lb = float(op.get("start_lb", 0))
            ub = float(min(int(op["start_ub"]), horizon)) if "start_ub" in op else float(horizon)
            xs.append(solver.BoolVar(f"x{ti}_{oi}"))
            ss.append(solver.IntVar(lb, max(lb, ub), f"s{ti}_{oi}"))  # DISPLIB times are integers
            es.append(solver.NumVar(0.0, big, f"e{ti}_{oi}"))
        solver.Add(xs[0] == 1)
        solver.Add(xs[-1] == 1)
        inc: dict[int, list[Any]] = defaultdict(list)
        ed: dict[tuple[int, int], Any] = {}
        for oi, op in enumerate(ops):
            d = float(op["min_duration"])
            succ = [int(n) for n in op.get("successors", [])]
            if not succ:
                solver.Add(es[oi] == ss[oi] + d)
                continue
            out = []
            for nj in succ:
                y = solver.BoolVar(f"y{ti}_{oi}_{nj}")
                ed[(oi, nj)] = y
                out.append(y)
                inc[nj].append(y)
                solver.Add(ss[nj] >= ss[oi] + d - big * (1 - y))
                solver.Add(es[oi] >= ss[nj] - big * (1 - y))
                solver.Add(es[oi] <= ss[nj] + big * (1 - y))
            solver.Add(sum(out) == xs[oi])
        for oi in range(1, len(ops)):
            solver.Add(sum(inc[oi]) == xs[oi])
        for oi, op in enumerate(ops):
            for use in op.get("resources", []):
                uses[str(use["resource"])].append((ti, oi, int(use.get("release_time", 0))))
            for k, (a, z) in enumerate(op.get("closed", [])):
                before = solver.BoolVar(f"c{ti}_{oi}_{k}")
                off = big * (1 - xs[oi])
                solver.Add(es[oi] <= float(a) + big * (1 - before) + off)
                solver.Add(ss[oi] >= float(z) - big * before - off)
        for gate, direction, first, last in _gate_runs(ops):
            rel = max((int(u.get("release_time", 0)) for u in ops[last].get("resources", [])), default=0)
            gated[gate].append((ti, direction, first, last, rel))
        x.append(xs)
        s.append(ss)
        end.append(es)
        edges.append(ed)

    def apart(i: tuple[int, int, int], j: tuple[int, int, int], name: str) -> None:
        """Two used operations on one resource do not overlap: an order binary picks which goes first."""
        (ti, oi, ri), (tj, oj, rj) = i, j
        order = solver.BoolVar(name)
        off = big * (1 - x[ti][oi]) + big * (1 - x[tj][oj])
        solver.Add(end[ti][oi] + ri <= s[tj][oj] + big * (1 - order) + off)
        solver.Add(end[tj][oj] + rj <= s[ti][oi] + big * order + off)

    for res, us in uses.items():
        for k, (i, j) in enumerate(itertools.combinations(us, PAIR)):
            apart(i, j, f"o{res}_{k}")
    for k, u in enumerate(problem.get("unavailable", [])):
        a, z = float(u["start"]), float(u["end"])
        for ti, oi, rel in uses.get(str(u["resource"]), []):
            before = solver.BoolVar(f"u{k}_{ti}_{oi}")
            off = big * (1 - x[ti][oi])
            solver.Add(end[ti][oi] + rel <= a + big * (1 - before) + off)
            solver.Add(s[ti][oi] >= z - big * before - off)
    for gate, runs in gated.items():
        for k, ((ta, da, fa, la, ra), (tb, db, fb, lb_, rb)) in enumerate(itertools.combinations(runs, PAIR)):
            if ta == tb or da == db:
                continue
            order = solver.BoolVar(f"g{gate}_{k}")
            off = big * (1 - x[ta][fa]) + big * (1 - x[tb][fb])
            solver.Add(end[ta][la] + ra <= s[tb][fb] + big * (1 - order) + off)
            solver.Add(end[tb][lb_] + rb <= s[ta][fa] + big * order + off)
    terms = []
    for k, c in enumerate(problem.get("objective", [])):
        ti, oi = int(c["train"]), int(c["operation"])
        thr = float(c.get("threshold", 0))
        coeff, incr = float(c.get("coeff", 0)), float(c.get("increment", 0))
        d = solver.NumVar(0.0, inf, f"d{k}")
        solver.Add(d >= s[ti][oi] - thr - big * (1 - x[ti][oi]))
        terms.append(coeff * d)
        if incr:
            late = solver.BoolVar(f"l{k}")
            solver.Add(s[ti][oi] <= thr + big * late + big * (1 - x[ti][oi]))
            terms.append(incr * late)
    solver.Minimize(sum(terms))
    if hint is not None:
        hv, vals = [], []
        for ti, path in paths_from_solution(problem, hint).items():
            on = {oi: t for oi, t in path}
            for oi in range(len(trains[ti])):
                hv.append(x[ti][oi])
                vals.append(float(oi in on))
                if oi in on:
                    hv.append(s[ti][oi])
                    vals.append(float(on[oi]))
            for (a, _), (b, t) in itertools.pairwise(path):
                hv += [end[ti][a], edges[ti][(a, b)]]
                vals += [float(t), 1.0]
        solver.SetHint(hv, vals)
    solver.SetTimeLimit(int(time_limit_s * MS_PER_S))
    t0 = time.perf_counter()
    status = solver.Solve()
    wall = round(time.perf_counter() - t0, 3)
    result = SolveResult(
        status=STATUS.get(status, "UNKNOWN"),
        wall_s=wall,
        build_s=round(t0 - called, 3),
        size={
            "trains": len(trains),
            "operations": sum(len(o) for o in trains),
            "variables": solver.NumVariables(),
            "constraints": solver.NumConstraints(),
        },
    )
    if status in (pywraplp.Solver.OPTIMAL, pywraplp.Solver.FEASIBLE):
        paths: dict[int, list[tuple[int, int]]] = {}
        for ti in range(len(trains)):
            path, oi = [], 0
            while True:
                path.append((oi, round(s[ti][oi].solution_value())))
                nxt = [nj for (a, nj), e in edges[ti].items() if a == oi and e.solution_value() > CHOSEN]
                if not nxt:
                    break
                oi = nxt[0]
            paths[ti] = path
        value = objective_of(problem, paths)
        result.objective = value
        result.bound = solver.Objective().BestBound()
        result.solution = {"objective_value": value, "events": order_events(problem, paths)}
    return result
