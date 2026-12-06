"""Controller modifications and their infeasibility explanations (FR-OPT-16, issue #236).

A controller modifies an option in the sandbox (FR-HITL-04): holds a train, asks it to leave by a time, puts
it on another line or keeps it off one, makes one train go before another, or asks it out of the section by
a time. :func:`check` solves the window's CP-SAT model (:func:`raildss_optimiser.cpsat.solve`) with each
modification and each frozen decision as a named assumption. When they cannot all hold, CP-SAT returns a set
of assumptions sufficient for infeasibility; :func:`check` shrinks it to a minimal one (each member is
needed) and the card explains it in plain English: which of the controller's changes, and which decisions
already frozen, conflict. The running times and the occupation of the lines are always kept: a change that
breaks them alone is named on its own.
"""

from __future__ import annotations

import datetime as dt
import itertools
import time
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

from raildss_optimiser import cpsat
from raildss_twin import displib
from raildss_twin.sim import token

Kind = Literal["hold", "depart_by", "use_line", "avoid_line", "precede", "exit_by", "frozen"]


def clock(t_s: float) -> str:
    return (dt.datetime.min + dt.timedelta(seconds=max(0.0, t_s))).strftime("%H:%M")


class Modification(BaseModel):
    """One change to a plan (or a frozen decision, ``kind="frozen"``, which the controller cannot change)."""

    kind: Kind
    run_id: str
    station: str | None = None
    line_no: int | None = None
    time_s: float | None = None
    other_run_id: str | None = None  # precede: the train that goes after

    def text(self) -> str:
        at = f" at {self.station}" if self.station else ""
        t = clock(self.time_s or 0.0)
        return {
            "hold": f"hold {self.run_id}{at} until {t}",
            "depart_by": f"{self.run_id} leaves{at} by {t}",
            "use_line": f"{self.run_id} takes line {self.line_no}{at}",
            "avoid_line": f"{self.run_id} keeps off line {self.line_no}{at}",
            "precede": f"{self.run_id} leaves{at} before {self.other_run_id}",
            "exit_by": f"{self.run_id} leaves the section by {t}",
            "frozen": f"the frozen decision: {self.run_id} leaves{at} on line {self.line_no} at {t}",
        }[self.kind]


class ModificationCheck(BaseModel):
    """The verdict on a set of modifications: feasible (with the plan's delay objective), infeasible (with
    the conflicting set), or undecided in the time limit."""

    title: str = ""
    modifications: list[Modification]
    feasible: bool | None
    conflict: list[str] = Field(default_factory=list)  # the texts of a minimal conflicting set
    explanation: str
    objective: float | None = None
    wall_s: float = 0.0


def _station_ops(
    instance: displib.Instance, run_id: str, station: str, line_no: int | None = None
) -> list[cpsat.Op]:
    """The DISPLIB operations of a train's station visit (one per station line it may use)."""
    for ti, train in enumerate(instance.trains):
        if token(train.id) != token(run_id):
            continue
        preds = {e.operation for o in train.operations for e in o.successors}
        shift = int(len([o for o in train.operations if o.id not in preds]) > 1)
        return [
            (ti, o.id + shift)
            for o in train.operations
            if o.kind == "station" and o.node == station and o.resources
            and (line_no is None or int(o.resources[0].resource.rpartition("/")[-1]) == line_no)
        ]  # fmt: skip
    raise KeyError(f"{run_id} is not a train of the window")


def _exit_op(instance: displib.Instance, run_id: str) -> cpsat.Op:
    for ti, train in enumerate(instance.trains):
        if token(train.id) == token(run_id):
            preds = {e.operation for o in train.operations for e in o.successors}
            shift = int(len([o for o in train.operations if o.id not in preds]) > 1)
            return (ti, shift + len(train.operations))
    raise KeyError(f"{run_id} is not a train of the window")


def assumption(instance: displib.Instance, m: Modification, name: str, tolerance_s: int) -> cpsat.Assume:
    """The CP-SAT form of a modification."""
    t = int(m.time_s or 0)
    if m.kind == "exit_by":
        return cpsat.Assume(name, "start_le", (_exit_op(instance, m.run_id),), t)
    if m.station is None:
        raise ValueError(f"{m.kind} needs a station")
    ops = tuple(_station_ops(instance, m.run_id, m.station, m.line_no if m.kind != "avoid_line" else None))
    if not ops:
        raise KeyError(f"{m.run_id} does not call at {m.station} in the window")
    if m.kind == "hold":
        return cpsat.Assume(name, "end_ge", ops, t)
    if m.kind == "depart_by":
        return cpsat.Assume(name, "end_le", ops, t)
    if m.kind == "use_line":
        return cpsat.Assume(name, "use", ops)
    if m.kind == "avoid_line":
        line = tuple(_station_ops(instance, m.run_id, m.station, m.line_no))
        return cpsat.Assume(name, "avoid", line)
    if m.kind == "precede":
        other = tuple(_station_ops(instance, m.other_run_id or "", m.station))
        return cpsat.Assume(name, "before", ops, 0, other)
    if m.kind == "frozen":
        return cpsat.Assume(name, "fixed", ops, t - tolerance_s, upper=t + tolerance_s)
    raise ValueError(f"unknown modification {m.kind!r}")


def explanation(feasible: bool | None, conflict: Sequence[str]) -> str:
    """The card's template explanation (FR-OPT-16; the LLM paraphrase is M4)."""
    if feasible:
        return "Feasible: every change can hold together with the decisions already frozen."
    if feasible is None:
        return "Not decided in the time limit: re-check, or simplify the change."
    if not conflict:
        return "Infeasible: the running times and line occupations allow no plan in this window."
    if len(conflict) == 1:
        return (
            f"Infeasible: {conflict[0]} cannot hold with the running times and the lines' occupation. "
            "Change it."
        )
    return (
        "Infeasible: these cannot all hold together: " + "; ".join(conflict) + ". Drop or change one of them."
    )


def check(
    instance: displib.Instance,
    modifications: Sequence[Modification],
    *,
    frozen: Sequence[Modification] = (),
    time_limit_s: float,
    workers: int = 1,
    tolerance_s: int = 0,
    minimise: bool = True,
    title: str = "",
) -> ModificationCheck:
    """Solve the window with ``modifications`` and ``frozen`` as named assumptions (FR-OPT-16)."""
    t0 = time.perf_counter()
    doc = instance.to_displib()
    items = [*modifications, *frozen]
    texts = {f"m{k}": m.text() for k, m in enumerate(items)}
    assume = [assumption(instance, m, f"m{k}", tolerance_s) for k, m in enumerate(items)]

    def solve(subset: Sequence[cpsat.Assume]) -> cpsat.SolveResult:
        return cpsat.solve(doc, time_limit_s=time_limit_s, workers=workers, assume=subset)

    result = solve(assume)
    feasible: bool | None = (
        True if result.solution is not None else False if result.status == "INFEASIBLE" else None
    )
    core = list(result.core or [])
    if feasible is False and minimise and len(core) > 1:  # deletion: keep only the members it needs
        for name in list(core):
            rest = [a for a in assume if a.name in core and a.name != name]
            if solve(rest).status == "INFEASIBLE":
                core.remove(name)
    conflict = [texts[n] for n in sorted(core, key=lambda n: int(n[1:]))]
    return ModificationCheck(
        title=title,
        modifications=list(modifications),
        feasible=feasible,
        conflict=conflict,
        explanation=explanation(feasible, conflict),
        objective=result.objective,
        wall_s=time.perf_counter() - t0,
    )


def planned(
    instance: displib.Instance, solution: dict[str, Any], run_id: str, station: str
) -> tuple[int, int]:
    """(line, departure) of a train at a station in a DISPLIB solution of the window."""
    ends = {
        (ti, a): t
        for ti, path in cpsat.paths_from_solution(instance.to_displib(), solution).items()
        for (a, _), (_, t) in itertools.pairwise(path)
    }
    for ti, oi in _station_ops(instance, run_id, station):
        if (ti, oi) in ends:
            preds = {e.operation for o in instance.trains[ti].operations for e in o.successors}
            shift = int(len([o for o in instance.trains[ti].operations if o.id not in preds]) > 1)
            op = instance.trains[ti].operations[oi - shift]
            return int(op.resources[0].resource.rpartition("/")[-1]), ends[(ti, oi)]
    raise KeyError(f"{run_id} does not call at {station} in the solution")


def seeded(
    instance: displib.Instance, station: str, hold_s: int, solution: dict[str, Any]
) -> list[tuple[str, list[Modification], list[Modification]]]:
    """Demo modifications on the window (issue #236): one of every kind on the first two trains with a line
    choice at ``station``, most of them infeasible on purpose; ``hold_s`` is how long the holds last, from
    the train's departure in ``solution`` (the window solved without changes), which is also the frozen
    decision. (title, modifications, frozen decisions) each."""
    calls: dict[str, list[tuple[int, int]]] = {}  # run id -> [(line, earliest start)], to order the trains
    for train in instance.trains:
        for o in train.operations:
            if o.kind == "station" and o.node == station and o.resources:
                line = int(o.resources[0].resource.rpartition("/")[-1])
                calls.setdefault(token(train.id), []).append((line, o.start_lb))
    choice = [r for r, c in calls.items() if len({line for line, _ in c}) > 1]
    choice.sort(key=lambda r: min(lb for _, lb in calls[r]))
    if len(choice) <= 1:
        raise ValueError(f"fewer than two trains with a line choice at {station} in the window")
    a, b = choice[0], choice[1]
    lines = sorted({line for line, _ in calls[a]})
    start = instance.window.start_s  # nothing in the window has left a station before it starts
    line0, dep = planned(instance, solution, a, station)
    late = dep + hold_s

    def mod(kind: Kind, run: str, **kw: Any) -> Modification:
        return Modification(kind=kind, run_id=run, station=kw.pop("station", station), **kw)

    return [
        ("Hold a train", [mod("hold", a, time_s=late)], []),
        ("Another line", [mod("use_line", a, line_no=lines[-1])], []),
        ("Leave before the window starts", [mod("depart_by", a, time_s=start - 1)], []),
        ("Hold, but leave earlier", [mod("hold", a, time_s=late), mod("depart_by", a, time_s=dep)], []),
        ("Each before the other", [mod("precede", a, other_run_id=b), mod("precede", b, other_run_id=a)], []),
        ("Keep off every line", [mod("avoid_line", a, line_no=n) for n in lines], []),
        (
            "Out of the section before the window starts",
            [mod("exit_by", a, station=None, time_s=start - 1)],
            [],
        ),
        (
            "Against a frozen decision",
            [mod("hold", a, time_s=late)],
            [mod("frozen", a, line_no=line0, time_s=dep)],
        ),
    ]
