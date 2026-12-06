"""MILP cross-check of CP-SAT on the captured time-to-quality instances (§13 M3; issue #237).

Each instance the loop solved with CP-SAT (captured by ``benchmark latency``, #158) is solved again by
the MILP formulation of the same model (:mod:`raildss_optimiser.milp`, SCIP, warm-started from the same
greedy hint) at the loop's routine budget and at the time-to-quality budget. The MILP's objective and
bound are set beside CP-SAT's objective at the same times (from the committed curves,
``docs/optimiser/time-to-quality.json``), and every MILP plan is checked by G1, the independent DISPLIB
evaluator. One result file per instance (resumable, run in parallel); :func:`render` writes
``docs/optimiser/milp-crosscheck.md``.
"""

from __future__ import annotations

import json
import statistics
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from raildss_etl.mapping import REPO
from raildss_optimiser import milp
from raildss_params import Register
from raildss_verifier.gates import g1

from . import benchmark

OUT_DIR = REPO / "docs" / "optimiser" / "milp"
REPORT_MD = REPO / "docs" / "optimiser" / "milp-crosscheck.md"
COMMAND = "python -m raildss_orchestrator benchmark milp --instances-dir DIR; benchmark milp-report"
AGREE = 0.01  # objectives proved optimal by both agree within 1 % (issue #237)


def limits(reg: Register) -> list[float]:
    """The budgets compared: the loop's routine CP-SAT budget and the time-to-quality curves' budget."""
    routine = float(reg.value("opt.time_limit_s")["routine"])
    return [routine, float(reg.value("opt.time_to_quality")["curve_s"])]


def run_one(
    item: Mapping[str, Any], name: str, budgets: Sequence[float], backend: str = "SCIP"
) -> dict[str, Any]:
    """The MILP on one captured instance at each budget, its plans checked by G1."""
    hint = (item.get("hint") or {}).get("objective_value")
    out: dict[str, Any] = {"name": name, "backend": backend, "hint": hint}
    for limit in budgets:
        r = milp.solve(item["doc"], time_limit_s=limit, backend=backend, hint=item.get("hint"))
        gate = g1(item["doc"], r.solution) if r.solution is not None else None
        out[f"{limit:g}"] = {
            "status": r.status,
            "objective": r.objective,
            "bound": r.bound,
            "wall_s": r.wall_s,
            "build_s": r.build_s,
            "g1": None if gate is None else gate.passed,
            "g1_findings": [] if gate is None else [f.detail for f in gate.findings],
            "size": r.size,
        }
    return out


def cpsat_at(curve: Mapping[str, Any], t_s: float) -> float | None:
    """CP-SAT's best objective by ``t_s`` on the committed curve (None: no plan by then)."""
    pts = [obj for t, obj in curve.get("points", []) if t <= t_s]
    return min(pts) if pts else None


def load(out_dir: Path = OUT_DIR) -> dict[str, dict[str, Any]]:
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(out_dir.glob("*.json"))}


def _gap(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None or not b else a / b - 1


def render(results: Mapping[str, Mapping[str, Any]], reg: Register) -> str:
    curves = benchmark.load_data()["curves"]
    budgets = limits(reg)
    lo, hi = (f"{b:g}" for b in budgets)
    rows: list[str] = []
    agree: list[str] = []
    milp_better: list[str] = []
    cp_better: list[str] = []
    disagree: list[str] = []
    g1_bad: list[str] = []
    both_opt = 0
    for name in sorted(results):
        r, c = results[name], curves.get(name, {})
        cp = {k: cpsat_at(c, float(k)) for k in (lo, hi)}
        cells = []
        for k in (lo, hi):
            m = r.get(k, {})
            cells += [m.get("status", "-"), _f(m.get("objective")), _f(m.get("bound")), _f(cp[k])]
            if m.get("g1") is False:
                g1_bad.append(f"{name} ({k} s): {'; '.join(m.get('g1_findings', []))}")
        m_hi = r.get(hi, {})
        gap = _gap(m_hi.get("objective"), cp[hi])
        if gap is not None:
            (milp_better if gap < 0 else cp_better if gap > 0 else agree).append(name)
        if m_hi.get("status") == "OPTIMAL" and c.get("status") == "OPTIMAL":
            both_opt += 1
            if gap is None or abs(gap) > AGREE:
                disagree.append(name)
        rows.append(
            f"| {name} | {c.get('operations', '-')} | {_f(r.get('hint'))} | "
            + " | ".join(cells)
            + f" | {c.get('status', '-')} | {'-' if gap is None else f'{gap:+.2%}'} |"
        )
    walls = [r[hi]["wall_s"] for r in results.values() if hi in r]
    kept_hint = sum(
        1
        for r in results.values()
        if r.get(hi, {}).get("objective") is not None and r[hi]["objective"] == r.get("hint")
    )
    no_plan = [n for n, r in results.items() if r.get(hi, {}).get("objective") is None]
    no_hint = sum(1 for n in no_plan if results[n].get("hint") is None)
    bounds_zero = sum(1 for r in results.values() if (r.get(hi, {}).get("bound") or 0.0) <= 0.0)
    g1_text = (
        f"{len(g1_bad)} MILP plans fail G1: " + "; ".join(g1_bad) if g1_bad else "every MILP plan passes."
    )
    median = statistics.median(walls) if walls else None
    if both_opt:
        opt_text = f"; their objectives agree within {AGREE:.0%}" + (
            f" except {', '.join(disagree)}." if disagree else "."
        )
    else:
        opt_text = f", so the {AGREE:.0%} agreement criterion has no case to apply to."
    out = [
        "# MILP cross-check of CP-SAT (spec §13 M3; issue #237)",
        "",
        f"Generated by `{COMMAND}`.",
        "",
        f"The {len(results)} instances are the CP-SAT problems the loop solved, captured by "
        "`benchmark latency` (#158) for the [time-to-quality curves](time-to-quality.md): the delay "
        "objective only, no stability term. The MILP (`raildss_optimiser.milp`: the same model with big-M "
        "constraints, SCIP through OR-Tools, warm-started from the same greedy hint) runs at the loop's "
        f"routine budget ({lo} s) and at the curves' budget ({hi} s). CP-SAT's objective at the same "
        "times comes from the committed curves (8 workers); SCIP runs on one thread. Every MILP plan is "
        "checked by G1, the independent DISPLIB evaluator. HiGHS (the other MILP solver in OR-Tools) is "
        "not used: in this OR-Tools build it crashes when given a hint.",
        "",
        "## Findings",
        "",
        f"- **Both prove optimality:** {both_opt} instances{opt_text}",
        f"- **Objectives at {hi} s:** CP-SAT better on {len(cp_better)}, the MILP better on "
        f"{len(milp_better)}, equal on {len(agree)}"
        + (f" (MILP better: {', '.join(milp_better)})" if milp_better else "")
        + ".",
        f"- **Warm start:** the MILP's plan at {hi} s is the greedy hint itself on {kept_hint} instances (it "
        f"improves none); it has no plan on {len(no_plan)} ({no_hint} of them have no hint; "
        f"{', '.join(n for n in no_plan if results[n].get(hi, {}).get('status') == 'INFEASIBLE') or 'none'} "
        "proved infeasible, as CP-SAT finds too).",
        f"- **Bounds:** the MILP's bound at {hi} s is 0 (no information) on {bounds_zero} of "
        f"{len(results)} instances: the big-M relaxation of the resource disjunctions is weak, so a "
        "MILP of this form proves nothing about CP-SAT's gap.",
        f"- **G1:** {g1_text} Both models let two uses of a resource touch (one ends when the other "
        "starts), as DISPLIB does; a plan where two trains swap two resources at the same instant "
        "cannot be put in DISPLIB's event order, and G1 rejects it.",
        f"- **MILP time:** median {_f(median)} s of solving at the {hi} s budget (plus building the model).",
        "",
        "## Per instance",
        "",
        "Objectives in weighted delay-seconds (the DISPLIB objective). Gap: the MILP's objective over "
        f"CP-SAT's at {hi} s.",
        "",
        f"| Instance | Operations | Greedy hint | MILP {lo} s | Objective | Bound | CP-SAT {lo} s | "
        f"MILP {hi} s | Objective | Bound | CP-SAT {hi} s | CP-SAT status | Gap |",
        "|---|---:|---:|---|---:|---:|---:|---|---:|---:|---:|---|---:|",
        *rows,
    ]
    return "\n".join(out) + "\n"


def _f(x: float | None) -> str:
    return "-" if x is None else f"{x:.0f}"
