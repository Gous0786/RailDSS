"""Gate G4: a Z3 SMT re-check of the hard safety rules (spec REC-04, §9.3; issue #235).

G4 is a diverse second check beside the Python rule checker G2 (:mod:`raildss_verifier.engine`). It reads the
same plan IR (:mod:`raildss_verifier.model`) and the same network, but none of G2's predicates: each rule is
written here again, from its catalogue text, as constraints over the plan's times.

**Encoding.** Every time of the plan (a call's arrival and departure, a run's entry and clearance, a
sub-block's) is an exact Z3 real constant. Every rule is a set of named (tracked) constraints over those
times (one per train pair, call or frozen decision it applies to), written in Z3's logic: disjunctions of
orders, gaps with the tolerance, membership of a move in the station line's Connections edges. A rule holds
when Z3 finds its constraints satisfiable; when it does not, the unsat core names the constraints, hence the
trains, that break it. Each rule is solved on its own, so every violated rule is reported, not only the
first.

**Rules encoded** (``G4_RULES``): absolute block and sub-blocks (VER-BLK-01, VER-HDW-01), adequate distance
(VER-BLK-02), opposing trains on a single line (VER-BLK-04), CSR (VER-XNG-02), Connections (VER-CON-01),
frozen decisions (VER-FRZ-01), single-line working (VER-SLW-01, VER-SLW-02). They read the same register
parameters as G2 (``ver.time_tolerance_s`` and so on).

:func:`compare` sets G4's verdict beside G2's report; a disagreement is a verifier defect (logged by
:func:`recheck`, never silently resolved). The import-linter contract keeps this module off G2's code.
"""

from __future__ import annotations

import json
import logging
import os
import statistics
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import z3
from pydantic import BaseModel, Field

from raildss_params import Register, load
from raildss_verifier.model import CandidatePlan, Report, Status, TrainPlan
from raildss_verifier.network import BOTH, Network

LOG = logging.getLogger(__name__)
LOG_ENV = "RAILDSS_G4_LOG"  # a file to append every re-check to, one JSON line each (evidence runs)
KMH_PER_MPS = 3.6

BLK01, BLK02, BLK04, HDW01 = "VER-BLK-01", "VER-BLK-02", "VER-BLK-04", "VER-HDW-01"
XNG02, CON01, FRZ01, SLW01, SLW02 = "VER-XNG-02", "VER-CON-01", "VER-FRZ-01", "VER-SLW-01", "VER-SLW-02"
G4_RULES = (BLK01, BLK02, HDW01, BLK04, XNG02, CON01, FRZ01, SLW01, SLW02)
CONTEXT_RULES = {FRZ01: "frozen", SLW01: "single_line", SLW02: "single_line"}  # not applicable without it


class G4Rule(BaseModel):
    rule_id: str
    applicable: bool
    violated: bool
    trains: list[list[str]] = Field(default_factory=list)  # the trains of each constraint in the unsat core
    constraints: int = 0


class G4Result(BaseModel):
    """G4's verdict on one plan: per rule, and the wall time of the re-check."""

    plan_id: str
    rules: list[G4Rule]
    wall_s: float
    disagreements: list[str] = Field(default_factory=list)  # with G2 (:func:`compare`), when compared

    @property
    def passed(self) -> bool:
        return not any(r.violated for r in self.rules)

    def violated(self) -> list[str]:
        return [r.rule_id for r in self.rules if r.violated]


@dataclass
class _Model:
    """The plan's times as Z3 terms. The plan is fixed, so each time is a constant (a real, exact): every
    rule's constraints are ground formulas Z3 decides, with no variable or fact to carry (issue #235: one
    solver per rule over thousands of facts took seconds per plan)."""

    consts: dict[str, z3.ArithRef] = field(default_factory=dict)

    def time(self, name: str, value: float) -> z3.ArithRef:
        v = self.consts.get(name)
        if v is None:
            v = self.consts[name] = z3.RealVal(repr(float(value)))
        return v


@dataclass(frozen=True)
class _Occ:
    """A train on a resource over [enter, clear]: a block line or an automatic sub-block."""

    resource: str
    automatic: bool
    run_id: str
    length_m: float
    direction: str
    line_id: str
    block_id: str
    enter: z3.ArithRef
    clear: z3.ArithRef
    enter_s: float
    clear_s: float


def _occupancies(m: _Model, net: Network, trains: Sequence[TrainPlan]) -> Iterator[_Occ]:
    for t in trains:
        for i, r in enumerate(t.runs):
            line = net.lines.get((r.block_id, r.line_id))
            if line is None or r.block_id not in net.blocks:
                continue
            d = net.blocks[r.block_id].direction
            base = f"{t.run_id}|run{i}"
            if r.sub_blocks:
                for sb in r.sub_blocks:
                    res = net.sub_block_key(r.block_id, r.line_id, sb.seq)
                    enter = m.time(f"{base}|sb{sb.seq}|in", sb.enter_s)
                    clear = m.time(f"{base}|sb{sb.seq}|out", sb.clear_s)
                    yield _Occ(
                        res, True, t.run_id, t.length_m, d, r.line_id, r.block_id, enter, clear, sb.enter_s,
                        sb.clear_s,
                    )  # fmt: skip
            else:
                yield _Occ(
                    net.segment(r.block_id, r.line_id), line.system == "AUTO", t.run_id, t.length_m, d,
                    r.line_id, r.block_id, m.time(f"{base}|in", r.enter_s), m.time(f"{base}|out", r.clear_s),
                    r.enter_s, r.clear_s,
                )  # fmt: skip


def _runs(m: _Model, net: Network, trains: Sequence[TrainPlan]) -> Iterator[_Occ]:
    """A train on a whole block-section line (sub-blocks or not): what the single-line rules are about."""
    for t in trains:
        for i, r in enumerate(t.runs):
            line = net.lines.get((r.block_id, r.line_id))
            if line is None or r.block_id not in net.blocks:
                continue
            yield _Occ(
                net.segment(r.block_id, r.line_id), line.system == "AUTO", t.run_id, t.length_m,
                net.blocks[r.block_id].direction, r.line_id, r.block_id,
                m.time(f"{t.run_id}|run{i}|in", r.enter_s), m.time(f"{t.run_id}|run{i}|out", r.clear_s),
                r.enter_s, r.clear_s,
            )  # fmt: skip


def _pairs(xs: Sequence[_Occ]) -> Iterator[tuple[_Occ, _Occ]]:
    for i, a in enumerate(xs):
        for b in xs[i + 1 :]:
            yield a, b


def _near(occs: Iterable[_Occ], reach_s: float) -> Iterator[tuple[_Occ, _Occ]]:
    """Pairs of different trains on one resource whose times come within ``reach_s`` of each other (a pair
    further apart cannot break a rule whose gaps are all shorter: a sound pruning, not a verdict)."""
    by: dict[str, list[_Occ]] = {}
    for o in occs:
        by.setdefault(o.resource, []).append(o)
    for us in by.values():
        us.sort(key=lambda o: o.enter_s)
        for i, a in enumerate(us):
            for b in us[i + 1 :]:
                if b.enter_s > max(a.clear_s, a.enter_s) + reach_s:
                    break
                if a.run_id != b.run_id:
                    yield a, b


def _apart(
    a: _Occ, b: _Occ, gap_a: float | z3.ArithRef, gap_b: float | z3.ArithRef, tol: float
) -> z3.BoolRef:
    """``a`` and ``b`` never share their resource: one enters after the other has cleared it plus its gap."""
    return z3.Or(b.enter >= a.clear + gap_a - tol, a.enter >= b.clear + gap_b - tol)


def _gap_s(length_m: float, p: Mapping[str, float]) -> float:
    return (length_m + p["adequate_m"]) / (p["clearing_kmh"] / KMH_PER_MPS)


def _pair(net: Network, block_id: str) -> tuple[str, ...]:
    b = net.blocks[block_id]
    return tuple(sorted((b.from_op, b.to_op)))


def _constraints(
    plan: CandidatePlan, net: Network, p: Mapping[str, float], m: _Model
) -> dict[str, list[tuple[z3.BoolRef, list[str]]]]:
    """Every rule's constraints, each with the trains it is about."""
    tol = p["tol"]
    out: dict[str, list[tuple[z3.BoolRef, list[str]]]] = {r: [] for r in G4_RULES}
    occs = list(_occupancies(m, net, plan.trains))
    reach = max((_gap_s(t.length_m, p) for t in plan.trains), default=0.0) + tol
    for a, b in _near(occs, reach):
        rule = HDW01 if a.automatic else BLK01
        out[rule].append((_apart(a, b, 0.0, 0.0, tol), [a.run_id, b.run_id]))
        out[BLK02].append(
            (_apart(a, b, _gap_s(a.length_m, p), _gap_s(b.length_m, p), tol), [a.run_id, b.run_id])
        )
    # opposing trains on a bidirectional line of one section (both block ids map to the same segment)
    runs = list(_runs(m, net, plan.trains))
    single = [o for o in runs if net.lines[(o.block_id, o.line_id)].direction == BOTH]
    for a, b in _pairs(single):
        if a.resource == b.resource and a.direction != b.direction and a.run_id != b.run_id:
            out[BLK04].append(
                (z3.Or(a.enter >= b.clear - tol, b.enter >= a.clear - tol), [a.run_id, b.run_id])
            )
    edges: dict[tuple[str, int], list[tuple[str, str, str]]] = {k: [] for k in net.tracks}
    for op, line_no, block_id, line_id, mode in net.connections:
        edges.setdefault((op, line_no), []).append((block_id, line_id, mode))
    edges = {k: v for k, v in edges.items() if k in net.tracks}  # a line not in use has no edge at all
    ids: dict[str, int] = {}
    for t in plan.trains:
        length = z3.RealVal(repr(float(t.length_m)))
        for i, c in enumerate(t.calls):
            track = net.tracks.get((c.op, c.line_no))
            if c.stop and track is not None and track.csr_m is not None:
                out[XNG02].append((length <= z3.RealVal(repr(float(track.csr_m))), [t.run_id]))
            out[CON01] += [(f, [t.run_id]) for f in _connections(edges, ids, t, i)]
    trains = {t.run_id: t for t in plan.trains}
    for f in plan.frozen:
        ft = trains.get(f.run_id)
        options = []
        for j, c in enumerate(ft.calls if ft is not None else []):
            if c.op == f.op:
                dep = m.time(f"{f.run_id}|call{j}|dep", c.dep_s)
                options.append(
                    z3.And(z3.BoolVal(c.line_no == f.line_no), z3.Abs(dep - f.dep_s) <= p["frozen_tol"])
                )
        out[FRZ01].append((z3.Or(options) if options else z3.BoolVal(False), [f.run_id]))
    _single_line_working(plan, net, p, runs, out)
    return out


def _connections(
    edges: Mapping[tuple[str, int], Sequence[tuple[str, str, str]]], ids: dict[str, int], t: TrainPlan, i: int
) -> list[z3.BoolRef]:
    """A call is received from its arriving run and despatched to its leaving run along an edge of the
    Connections relation: the move (block and line, as integer ids) must equal one of the station line's
    edges of its mode."""
    c = t.calls[i]
    if (c.op, c.line_no) not in edges:
        return [z3.BoolVal(False)]

    def term(name: str) -> z3.ArithRef:
        return z3.IntVal(ids.setdefault(name, len(ids)))

    moves = []
    if 0 < i <= len(t.runs):
        moves.append((t.runs[i - 1], "receive"))
    if i < len(t.runs):
        moves.append((t.runs[i], "send"))
    out = []
    for run, mode in moves:
        block, line = term(run.block_id), term(run.line_id)
        options = [
            z3.And(block == term(eb), line == term(el))
            for eb, el, em in edges[(c.op, c.line_no)]
            if em == mode
        ]
        out.append(z3.Or(options) if options else z3.BoolVal(False))
    return out


def _single_line_working(
    plan: CandidatePlan,
    net: Network,
    p: Mapping[str, float],
    runs: Sequence[_Occ],
    out: dict[str, list[tuple[z3.BoolRef, list[str]]]],
) -> None:
    tol = p["tol"]
    for w in plan.single_line:
        if w.block_id not in net.blocks:
            raise KeyError(f"single-line working on unknown block section {w.block_id}")
        pair = _pair(net, w.block_id)
        during = [
            o
            for o in runs
            if _pair(net, o.block_id) == pair and o.enter_s < w.end_s and w.start_s < o.clear_s
        ]
        for o in during:
            if o.line_id == w.blocked_line_id:  # no entry onto the blocked line while the working lasts
                out[SLW01].append((z3.Or(o.enter < w.start_s + tol, o.enter >= w.end_s - tol), [o.run_id]))
        working = [o for o in during if o.line_id != w.blocked_line_id]
        for a, b in _pairs(working):
            if a.run_id == b.run_id or a.direction == b.direction or a.line_id != b.line_id:
                continue
            out[SLW01].append(
                (z3.Or(a.enter >= b.clear - tol, b.enter >= a.clear - tol), [a.run_id, b.run_id])
            )
            out[SLW02].append(
                (_apart(a, b, _gap_s(a.length_m, p), _gap_s(b.length_m, p), tol), [a.run_id, b.run_id])
            )


def _params(register: Register) -> dict[str, float]:
    return {
        "tol": float(register.value("ver.time_tolerance_s")),
        "frozen_tol": float(register.value("ver.frozen_tolerance_s")),
        "adequate_m": float(register.value("block.adequate_distance_m.macls")),
        "clearing_kmh": float(register.value("ver.clearing_speed_kmh")),
    }


def g4(plan: CandidatePlan, net: Network, register: Register | None = None) -> G4Result:
    """Re-check ``plan`` against the encoded rules with Z3."""
    t0 = time.perf_counter()
    register = register or load()
    m = _Model()
    rules = _constraints(plan, net, _params(register), m)
    out = []
    for rule_id in G4_RULES:
        cs = rules[rule_id]
        applicable = not (rule_id in CONTEXT_RULES and not getattr(plan, CONTEXT_RULES[rule_id]))
        s = z3.Solver()
        named = {}
        for k, (c, trains) in enumerate(cs):
            name = f"{rule_id}#{k}"
            s.assert_and_track(c, z3.Bool(name))
            named[name] = trains
        violated = s.check() == z3.unsat
        core = [named[str(f)] for f in s.unsat_core()] if violated else []
        out.append(
            G4Rule(
                rule_id=rule_id, applicable=applicable, violated=violated, trains=core, constraints=len(cs)
            )
        )
    return G4Result(plan_id=plan.plan_id, rules=out, wall_s=time.perf_counter() - t0)


def compare(report: Report, result: G4Result) -> list[str]:
    """G4 against G2 on the encoded rules: G2 flags a rule (FAIL or WARN) exactly when G4 finds it violated;
    G2's NOT_APPLICABLE is G4's no violation. Each disagreement is a verifier defect."""
    by = report.by_rule()
    out = []
    for r in result.rules:
        g2 = by.get(r.rule_id)
        if g2 is None:
            continue
        flagged = g2.status in (Status.FAIL, Status.WARN, Status.ERROR)
        if flagged != r.violated:
            out.append(
                f"{r.rule_id}: G2 {g2.status.value}, G4 {'violated' if r.violated else 'holds'}"
                + (f" ({'; '.join('/'.join(t) for t in r.trains)})" if r.trains else "")
            )
    return out


def recheck(plan: CandidatePlan, net: Network, report: Report, register: Register | None = None) -> G4Result:
    """G4 after G2 (issue #235): the result, its disagreements with G2, each logged as a verifier defect."""
    result = g4(plan, net, register)
    result.disagreements = compare(report, result)
    for d in result.disagreements:
        LOG.error("verifier defect, G2 and G4 disagree on %s: %s", plan.plan_id, d)
    if os.environ.get(LOG_ENV):  # every process of a run appends its own lines (forked twin runs too)
        line = result.model_dump_json(include={"plan_id", "wall_s", "disagreements"})
        extra = {"violated": result.violated(), "trains": len(plan.trains), "g2": report.overall.value}
        with open(os.environ[LOG_ENV], "a", encoding="utf-8") as f:
            print(json.dumps(json.loads(line) | extra), file=f)
    return result


def attach(
    plan: CandidatePlan, net: Network, report: Report, register: Register | None = None
) -> G4Result | None:
    """G4 after G2 when ``ver.g4.enabled``: the verdict goes on G2's report (``g4_violated``,
    ``g4_disagreements``); returns the result, or None when G4 is off."""
    register = register or load()
    if not bool(register.value("ver.g4.enabled")):
        return None
    result = recheck(plan, net, report, register)
    report.g4_violated = result.violated()
    report.g4_disagreements = result.disagreements
    return result


def summary(results: Sequence[G4Result]) -> dict[str, Any]:
    """Plans re-checked, disagreements and the wall time per plan (P50, max)."""
    walls = [r.wall_s for r in results]
    return {
        "plans": len(results),
        "disagreements": sum(len(r.disagreements) for r in results),
        "wall_s_p50": statistics.median(walls) if walls else None,
        "wall_s_max": max(walls, default=None),
    }
