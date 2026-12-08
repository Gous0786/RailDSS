"""DISPLIB benchmark (BM-1; spec §13 M3; issue #238): RailDSS's CP-SAT model and checker on public instances.

DISPLIB 2025 (https://displib.github.io, SINTEF) publishes train-dispatching problems from four railways and
the best known solution of each. RailDSS's solver-facing IR exports to the same format
(``Instance.to_displib()``, #74), and the CP-SAT model (:func:`raildss_optimiser.cpsat.solve`) and G1
(:func:`raildss_verifier.gates.g1`, RailDSS's own implementation of the DISPLIB solution rules) read it. This
module brings an external DISPLIB document into that form (:func:`load_problem`: validated, defaults made
explicit), solves it, checks the solution with G1, checks the published best known solution with G1 too (a
test of the checker on solutions RailDSS did not make), and compares the objectives.

The instances used are committed under ``data/external/displib/`` (``PROVENANCE.md`` records the source).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from raildss_etl.mapping import REPO
from raildss_optimiser import cpsat
from raildss_verifier.gates import g1

DATA = REPO / "data" / "external" / "displib"
OUT_DIR = REPO / "docs" / "optimiser" / "displib"
REPORT_MD = REPO / "docs" / "optimiser" / "displib-benchmark.md"
COMMAND = "python -m raildss_orchestrator benchmark displib [--instances NAME ...]; benchmark displib-report"
OP_KEYS = {"start_lb", "start_ub", "min_duration", "resources", "successors"}


class DisplibError(ValueError):
    pass


def validate(doc: Mapping[str, Any]) -> list[str]:
    """Problems with a DISPLIB 2025 problem document (empty when it is one)."""
    out = []
    trains = doc.get("trains")
    if not isinstance(trains, list) or not trains:
        return ["no trains"]
    for ti, ops in enumerate(trains):
        if not isinstance(ops, list) or not ops:
            out.append(f"train {ti}: no operations")
            continue
        for oi, op in enumerate(ops):
            unknown = set(op) - OP_KEYS
            if unknown:
                out.append(f"train {ti} op {oi}: unknown fields {sorted(unknown)}")
            if not isinstance(op.get("min_duration"), int) or op["min_duration"] < 0:
                out.append(f"train {ti} op {oi}: min_duration is not a non-negative integer")
            for n in op.get("successors", []):
                if not isinstance(n, int) or not 0 <= n < len(ops) or n == oi:
                    out.append(f"train {ti} op {oi}: successor {n} is not another operation of the train")
            for r in op.get("resources", []):
                if "resource" not in r:
                    out.append(f"train {ti} op {oi}: a resource use without a resource")
        if any(op.get("successors") for op in ops[-1:]):
            out.append(f"train {ti}: the last operation has successors")
    for k, c in enumerate(doc.get("objective", [])):
        if c.get("type") != "op_delay":
            out.append(f"objective {k}: type {c.get('type')!r} is not op_delay")
        ti, oi = c.get("train", -1), c.get("operation", -1)
        if not (0 <= ti < len(trains) and 0 <= oi < len(trains[ti])):
            out.append(f"objective {k}: no operation {ti}/{oi}")
    return out


def load_problem(path: Path) -> dict[str, Any]:
    """A DISPLIB problem in the form the CP-SAT model and G1 read: validated, with ``start_lb``,
    ``resources``, ``successors`` and ``release_time`` explicit (``start_ub`` stays absent when unbounded)."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    problems = validate(doc)
    if problems:
        raise DisplibError(f"{path.name}: " + "; ".join(problems))
    trains = []
    for ops in doc["trains"]:
        out = []
        for op in ops:
            o: dict[str, Any] = {
                "start_lb": int(op.get("start_lb", 0)),
                "min_duration": int(op["min_duration"]),
                "resources": [
                    {"resource": str(r["resource"]), "release_time": int(r.get("release_time", 0))}
                    for r in op.get("resources", [])
                ],
                "successors": [int(n) for n in op.get("successors", [])],
            }
            if "start_ub" in op:
                o["start_ub"] = int(op["start_ub"])
            out.append(o)
        trains.append(out)
    return {"trains": trains, "objective": list(doc.get("objective", []))}


def instances(data: Path = DATA) -> dict[str, Path]:
    """name -> problem file: the test instances and the problems (not their solutions)."""
    files = [*(data / "testing").glob("displib_testinstances_*.json"), *(data / "problems").glob("*.json")]
    return {f.stem: f for f in sorted(files) if not f.stem.endswith(".best")}


def best_known(name: str, data: Path = DATA) -> tuple[float | None, Path | None]:
    """The published best known objective and solution file of a problem (test instances: the solution the
    DISPLIB test set gives, when there is one)."""
    sol = data / "problems" / f"{name}.best.json"
    if not sol.exists():
        sol = data / "testing" / name.replace("displib_testinstances_", "displib_solution_testinstances_")
        sol = sol.with_suffix(".json")
    if not sol.exists():
        return None, None
    return float(json.loads(sol.read_text(encoding="utf-8"))["objective_value"]), sol


def run_one(name: str, path: Path, *, limit_s: float, workers: int) -> dict[str, Any]:
    """Solve one instance with CP-SAT, check its solution and the best known one with G1."""
    doc = load_problem(path)
    r = cpsat.solve(doc, time_limit_s=limit_s, workers=workers, strict_order=True)
    ours = g1(doc, r.solution) if r.solution is not None else None
    best, best_path = best_known(name)
    theirs = g1(doc, json.loads(best_path.read_text(encoding="utf-8"))) if best_path is not None else None
    return {
        "name": name,
        "trains": len(doc["trains"]),
        "operations": sum(len(t) for t in doc["trains"]),
        "limit_s": limit_s,
        "workers": workers,
        "status": r.status,
        "objective": r.objective,
        "bound": r.bound,
        "first_feasible_s": r.first_feasible_s,
        "wall_s": r.wall_s,
        "g1": None if ours is None else ours.passed,
        "g1_findings": [] if ours is None else [f.detail for f in ours.findings],
        "best_known": best,
        "best_known_g1": None if theirs is None else theirs.passed,
        "best_known_findings": [] if theirs is None else [f.detail for f in theirs.findings],
    }


def load(out_dir: Path = OUT_DIR) -> dict[str, dict[str, Any]]:
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(out_dir.glob("*.json"))}


def _f(x: float | None) -> str:
    return "-" if x is None else f"{x:.0f}"


def render(results: Mapping[str, Mapping[str, Any]]) -> str:
    rows = []
    solved = [r for r in results.values() if r["objective"] is not None]
    with_best = [r for r in solved if r["best_known"] is not None]
    matched = [r for r in with_best if r["objective"] <= r["best_known"]]
    ours_bad = [r["name"] for r in results.values() if r["g1"] is False]
    theirs_bad = [r["name"] for r in results.values() if r["best_known_g1"] is False]
    proved = [r["name"] for r in results.values() if r["status"] in ("OPTIMAL", "INFEASIBLE")]
    for name in sorted(results):
        r = results[name]
        gap = (
            "-"
            if r["objective"] is None or r["best_known"] is None
            else "0.0%"
            if r["objective"] == r["best_known"]
            else f"{r['objective'] / r['best_known'] - 1:+.1%}"
            if r["best_known"]
            else f"+{r['objective']:.0f}"
        )
        rows.append(
            f"| {name} | {r['trains']} | {r['operations']} | {r['status']} | {_f(r['objective'])} | "
            f"{_f(r['bound'])} | {_f(r['best_known'])} | {gap} | {_ok(r['g1'])} | "
            f"{_ok(r['best_known_g1'])} | "
            f"{r['wall_s']:.1f} |"
        )
    limits = sorted({r["limit_s"] for r in results.values()})
    out = [
        "# DISPLIB benchmark (BM-1; spec §13 M3; issue #238)",
        "",
        f"Generated by `{COMMAND}`.",
        "",
        "DISPLIB 2025 (https://displib.github.io, SINTEF Digital) publishes train-dispatching problems from "
        "Norwegian, Italian (Siemens Mobility), Swiss (SBB) and North American (Wabtec) railways, with the "
        "best known solution of each. RailDSS's CP-SAT model (`raildss_optimiser.cpsat`, the model the loop "
        "plans with, with DISPLIB's event order, `strict_order`) solves each instance; G1 "
        "(`raildss_verifier.gates.g1`, RailDSS's own implementation of "
        "the DISPLIB solution rules) checks every solution, and also the published best known solution, "
        "which tests the checker on solutions RailDSS did not make. The instances are the five DISPLIB test "
        "instances and the 25 smallest problems (up to about 1,400 operations), committed under "
        "`data/external/displib/` with their source in `PROVENANCE.md`. "
        f"CP-SAT time limit {', '.join(f'{x:g}' for x in limits)} s, "
        f"{sorted({r['workers'] for r in results.values()})} workers, no warm start.",
        "",
        "## Findings",
        "",
        f"- **Solved:** {len(solved)} of {len(results)} instances have a CP-SAT solution; "
        f"{len(proved)} were proved (optimal or infeasible).",
        f"- **Against the best known:** {len(matched)} of {len(with_best)} match it or do better.",
        "- **G1 on RailDSS's solutions:** "
        + (f"{len(ours_bad)} fail: {', '.join(ours_bad)}." if ours_bad else "every one passes."),
        "- **G1 on the published best known solutions:** "
        + (f"{len(theirs_bad)} rejected: {', '.join(theirs_bad)}." if theirs_bad else "every one passes."),
        "",
        "## What the benchmark found in RailDSS's model",
        "",
        "Run on public instances, the CP-SAT model and the event export showed four gaps, all fixed in "
        "this issue (none occurs in the KTV-PSA IR, whose operations have bounds and distinct resources):",
        "",
        "- **Simultaneous swaps.** Two trains could exchange two resources at the same instant "
        "(DISPLIB's swapping test instances; `infeasible2` was solved as feasible). DISPLIB's event "
        "order forbids it and G1 rejects such a plan; `cpsat.solve(strict_order=True)` adds the event "
        "order.",
        "- **The horizon** ignored start lower bounds and release times, so an operation with only a "
        "late lower bound made feasible instances infeasible.",
        "- **A resource listed twice** in one operation, and **a resource kept through consecutive "
        "operations** (its release time counts only when the train leaves it), made feasible "
        "instances infeasible (`smi_*`, `swi_1`).",
        "- **Zero-duration operations** at one instant were exported in operation-number order instead "
        "of path order, so G1 rejected a valid plan (`nor1_critical_1`).",
        "",
        "## Per instance",
        "",
        "| Instance | Trains | Operations | Status | Objective | Bound | Best known | Gap | G1 | "
        "G1 on best known | "
        "Wall (s) |",
        "|---|---:|---:|---|---:|---:|---:|---:|---|---|---:|",
        *rows,
    ]
    findings = [
        f"- {r['name']}: " + "; ".join(r["g1_findings"] + r["best_known_findings"])
        for r in results.values()
        if r["g1_findings"] or r["best_known_findings"]
    ]
    if findings:
        out += ["", "## G1 findings", "", *findings]
    return "\n".join(out) + "\n"


def _ok(v: bool | None) -> str:
    return "-" if v is None else "pass" if v else "**fail**"


def names_of(args_instances: Sequence[str] | None) -> list[str]:
    known = instances()
    return list(args_instances) if args_instances else list(known)
