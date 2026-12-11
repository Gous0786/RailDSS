"""Latency on the full KTV-PSA section and time-to-quality curves (#158; DSC-06, DSC-07, NFR-PERF-01..03).

**Latency (DSC-06).** The decision loop with CP-SAT as the primary planner (the DSS arm, #152) runs on each
executable scenario of library v1, in the scenario's window (``scenarios.loop_for``: around its first
disruption, or from its busiest hour) and ``span_min`` long. Every cycle that builds options is timed:

* **Tier 1** (NFR-PERF-01, first verified option: greedy, G0-G2 and the deterministic G3): the cycle's
  ``first_plan_s``, on routine cycles;
* **Tier 2** (NFR-PERF-02, the optimised verified options): the cycle's wall time, on routine cycles;
* **Disruption first plan** (NFR-PERF-03): ``first_plan_s`` on the cycles a disruption triggers.

Each is held to its budget (``opt.latency_budget_s``) at P95. Missing one on the full section is the REC-02
fallback condition (the VZM-PSA extent); the report says which budget, if any, is missed.

**Time-to-quality (DSC-07).** The CP-SAT instances the loop solved (seed 0) are captured with the greedy
schedule it was warm-started with, and re-solved for ``opt.time_to_quality.curve_s``. The re-solve is
warm-started the same way, minimises the delay objective only (no frozen decisions, stability term or delay
cap: CP-SAT's own progress on the instance) and counts time from the call, the model build included. Its
curve is the best objective at each time; greedy is one point, its objective, available within Tier 1. At
``dsc07_at_s`` (15 s) CP-SAT must be no worse than greedy on every instance and better on
``dsc07_better_share`` (80 %) of them.

``python -m raildss_orchestrator benchmark latency [SCN ...] | curves | report``; results are kept in
``docs/optimiser/time-to-quality.json`` so the scenarios can be run in batches (each run inside 2 h).
"""

from __future__ import annotations

import json
import math
import platform
import statistics
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from raildss_etl.mapping import REPO
from raildss_optimiser import cpsat
from raildss_params import Register, load
from raildss_twin import run, scenario

OUT_DIR = REPO / "docs" / "optimiser"
DATA_JSON = OUT_DIR / "time-to-quality.json"
REPORT_MD = OUT_DIR / "time-to-quality.md"
ARM = "DSS"  # the loop with CP-SAT as the primary planner (#152)
P10 = 0.1  # quantiles of the time-to-quality ratios and of the latencies
P90 = 0.9
P95 = 0.95
PERCENT = 100
MS = 3  # decimals of a time in seconds


# --------------------------------------------------------------------------- the results file
def load_data(path: Path = DATA_JSON) -> dict[str, Any]:
    if not path.exists():
        return {"latency": {}, "curves": {}}
    doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return doc


def save_data(doc: Mapping[str, Any], path: Path = DATA_JSON) -> None:
    out = {
        "latency": {k: doc["latency"][k] for k in sorted(doc["latency"])},
        "curves": {k: doc["curves"][k] for k in sorted(doc["curves"])},
        "machine": doc.get("machine", {}),
    }
    path.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8", newline="\n")


def machine(register: Register | None = None) -> dict[str, Any]:
    import os
    from importlib.metadata import version

    par = (register or load()).value("opt.parallel")
    return {
        "platform": platform.platform(),
        "processor": platform.machine(),
        "cpus": os.cpu_count(),
        "ortools": version("ortools"),
        # issue #213: the twin runs of a cycle forked from templates at its state, this many at once
        "forked": bool(par["fork"]) and hasattr(os, "fork"),
        "fork_workers": int(par["workers"]),
    }


# --------------------------------------------------------------------------- latency (DSC-06)
def cycle_rows(summary: Any) -> list[dict[str, Any]]:
    """The cycles of a run that built options, with what the tiers time."""
    rows = []
    for c in summary.cycles:
        if not c.candidates:  # nothing to release: only the rolling plan ran
            continue
        primary = next((x for x in c.candidates if x.name == "cpsat"), None)
        rows.append(
            {
                "now_s": c.now_s,
                "triggers": list(c.triggers),
                "disruption": "disruption" in c.triggers,
                "candidates": len(c.candidates),
                "first_plan_s": c.first_released_s,
                "mc_s": c.mc_s,
                "wall_s": c.wall_s,
                "planner": c.planner,
                "cpsat": dict(primary.solver) if primary is not None else None,
            }
        )
    return rows


def pick(items: Sequence[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    """Up to ``n`` instances spread over the run, a disruption one first when there is one."""
    if n <= 0 or not items:
        return []
    first = [i for i in items if i["disruption"]][:1]
    rest = [i for i in items if i not in first]
    k = n - len(first)
    step = len(rest) / k if k > 0 and rest else 0
    spread = [rest[min(len(rest) - 1, int(j * step))] for j in range(k)] if step else []
    out: list[dict[str, Any]] = []
    for i in first + spread:
        if all(i is not o for o in out):
            out.append(i)
    return out


def run_latency(
    world: run.World,
    ids: Iterable[str],
    *,
    span_s: float,
    per_scenario: int,
    instances_dir: Path,
    doc: dict[str, Any],
    save: Path | None = None,
) -> dict[str, Any]:
    """Run the loop on each scenario of ``ids``; keep its option cycles and save ``per_scenario`` of the
    CP-SAT instances it solved to ``instances_dir`` (for :func:`run_curves`). With ``save``, the results are
    written after each scenario, so a stopped batch keeps the scenarios it finished."""
    from raildss_orchestrator.scenarios import TICK_S, loop_for

    library = {s.id: s for s in scenario.load_library_v1()}
    instances_dir.mkdir(parents=True, exist_ok=True)
    for sid in ids:
        sc = library[sid]
        loop, from_s, to_s, known = loop_for(world, sc, ARM, span_s)
        planner = known["planner"]
        planner.captured = []
        t0 = time.perf_counter()
        summary = loop.run(from_s, to_s, TICK_S)
        wall = round(time.perf_counter() - t0, 1)
        saved = []
        for k, item in enumerate(pick(planner.captured, per_scenario)):
            name = f"{sid}-{k}"
            (instances_dir / f"{name}.json").write_text(
                json.dumps({"scenario": sid, **item}), encoding="utf-8", newline="\n"
            )
            saved.append(name)
        doc["latency"][sid] = {
            "day": sc.wtt_date.isoformat(),
            "from_s": from_s,
            "to_s": to_s,
            "run_wall_s": wall,
            "cycles": cycle_rows(summary),
            "instances": saved,
        }
        print(f"{sid}: {len(doc['latency'][sid]['cycles'])} option cycles, {len(saved)} instances, {wall} s")
        doc["machine"] = machine(world.register)
        if save is not None:
            save_data(doc, save)
    return doc


# --------------------------------------------------------------------------- time-to-quality (DSC-07)
def curve(item: Mapping[str, Any], *, limit_s: float, workers: int) -> dict[str, Any]:
    """Re-solve one captured instance, warm-started with greedy's schedule, delay objective only."""
    doc, hint = item["doc"], item.get("hint")
    result = cpsat.solve(doc, time_limit_s=limit_s, workers=workers, hint=hint)
    build = result.build_s or 0.0
    trains = doc["trains"]
    return {
        "scenario": item["scenario"],
        "now_s": item["now_s"],
        "disruption": item["disruption"],
        "trains": len(trains),
        "operations": sum(len(t) for t in trains),
        "greedy": float(hint["objective_value"]) if hint else None,
        "build_s": build,
        "status": result.status,
        "points": [[round(build + t, MS), float(v)] for t, v in result.trajectory],
        "limit_s": limit_s,
    }


def run_curves(
    names: Iterable[str], *, instances_dir: Path, limit_s: float, workers: int, doc: dict[str, Any]
) -> dict[str, Any]:
    for name in names:
        path = instances_dir / f"{name}.json"
        if not path.exists():  # captured on another machine or cleaned up: run the scenario again
            print(f"{name}: no captured instance in {instances_dir}")
            continue
        item = json.loads(path.read_text(encoding="utf-8"))
        doc["curves"][name] = curve(item, limit_s=limit_s, workers=workers)
        c = doc["curves"][name]
        print(f"{name}: greedy {c['greedy']}, CP-SAT best {best_at(c['points'], limit_s)} ({c['status']})")
    return doc


def best_at(points: Sequence[Sequence[float]], t: float) -> float | None:
    """The best objective CP-SAT had found by time ``t`` (None before its first solution)."""
    found = [v for at, v in points if at <= t]
    return min(found) if found else None


# --------------------------------------------------------------------------- summary
def p95(values: Sequence[float]) -> float | None:
    """Nearest-rank P95."""
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(P95 * len(s)) - 1)]


def summarise(doc: Mapping[str, Any], register: Register | None = None) -> dict[str, Any]:
    reg = register or load()
    budget = reg.value("opt.latency_budget_s")
    ttq = reg.value("opt.time_to_quality")
    cycles = [c for run_ in doc["latency"].values() for c in run_["cycles"]]
    routine = [c for c in cycles if not c["disruption"]]
    tiers = {
        "tier1": [c["first_plan_s"] for c in routine if c["first_plan_s"] is not None],
        "tier2": [c["wall_s"] for c in routine],
        "disruption": [
            c["first_plan_s"] for c in cycles if c["disruption"] and c["first_plan_s"] is not None
        ],
    }
    latency = {}
    for k, v in tiers.items():
        q = p95(v)
        latency[k] = {
            "n": len(v),
            "p50": statistics.median(v) if v else None,
            "p95": q,
            "max": max(v) if v else None,
            "budget_s": float(budget[k]),
            "met": q is not None and q <= float(budget[k]),
        }
    at = float(ttq["dsc07_at_s"])
    rows = []
    for name, c in sorted(doc["curves"].items()):
        if c["greedy"] is None:
            continue
        rows.append({"name": name, "greedy": c["greedy"], "cpsat": best_at(c["points"], at)})
    no_worse = sum(1 for r in rows if r["cpsat"] is not None and r["cpsat"] <= r["greedy"])
    better = sum(1 for r in rows if r["cpsat"] is not None and r["cpsat"] < r["greedy"])
    n = len(rows)
    in_loop = [c["cpsat"] for c in cycles if c["cpsat"] and c["cpsat"].get("hint_objective") is not None]
    loop_ok = [x for x in in_loop if x.get("objective") is not None]
    return {
        "latency": latency,
        "fallback": [k for k, v in latency.items() if v["n"] and not v["met"]],
        "dsc07": {
            "at_s": at,
            "instances": n,
            "no_worse": no_worse,
            "better": better,
            "met": n > 0 and no_worse == n and better >= float(ttq["dsc07_better_share"]) * n,
            "share_required": float(ttq["dsc07_better_share"]),
        },
        "in_loop": {
            "solves": len(in_loop),
            "with_plan": len(loop_ok),
            "no_worse": sum(1 for x in loop_ok if x["objective"] <= x["hint_objective"]),
            "better": sum(1 for x in loop_ok if x["objective"] < x["hint_objective"]),
        },
    }


def ratios_at(doc: Mapping[str, Any], t: float) -> list[float]:
    """CP-SAT's best objective over greedy's at time ``t``, per instance (instances with a plan by then)."""
    out = []
    for c in doc["curves"].values():
        best = best_at(c["points"], t)
        if best is not None and c["greedy"]:
            out.append(best / c["greedy"])
    return sorted(out)


# --------------------------------------------------------------------------- report
def pending(runs: Mapping[str, Any]) -> list[str]:
    """The executable scenarios of library v1 not measured yet."""
    return [s.id for s in scenario.load_library_v1() if s.executable and s.id not in runs]


def _f(x: float | None, spec: str = ".1f") -> str:
    return "-" if x is None else format(x, spec)


def render(doc: Mapping[str, Any], register: Register | None = None, command: str = "") -> str:
    reg = register or load()
    ttq = reg.value("opt.time_to_quality")
    s = summarise(doc, reg)
    lat, d7 = s["latency"], s["dsc07"]
    names = {
        "tier1": "Tier 1: first verified option (routine)",
        "tier2": "Tier 2: optimised options (routine)",
    }
    names["disruption"] = "Disruption: first verified plan"
    runs = doc["latency"]
    box = doc.get("machine", {})
    out = [
        "# Latency on the full section and time-to-quality curves (issue #158; DSC-06, DSC-07)",
        "",
        f"Generated by `{command or 'python -m raildss_orchestrator benchmark report'}` from "
        "[`time-to-quality.json`](time-to-quality.json). The loop runs with CP-SAT as the primary planner "
        "(the DSS arm) on the full KTV-PSA section; `raildss_orchestrator.benchmark` says what each figure "
        "times.",
        "",
        f"- Scenarios: {len(runs)} of library v1 ({', '.join(sorted(runs))}); option cycles: "
        f"{sum(len(r['cycles']) for r in runs.values())}.",
        f"- Pending (not yet measured): {', '.join(pending(runs)) or 'none'}.",
        f"- Machine: {box.get('platform', '-')} ({box.get('cpus', '-')} CPUs), OR-Tools "
        f"{box.get('ortools', '-')}, `opt.workers` = {reg.value('opt.workers')}.",
        "- Twin runs: "
        + (
            f"forked from templates at the cycle's state (issue #213), up to "
            f"{doc['machine']['fork_workers']} at once."
            if box.get("forked")
            else "each from midnight, one after another (no fork here, or `opt.parallel.fork` off)."
        ),
        "",
        "## Latency (DSC-06)",
        "",
        "| Measure | Cycles | P50 (s) | P95 (s) | Max (s) | Budget P95 (s) | Met |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for k, v in lat.items():
        out.append(
            f"| {names[k]} | {v['n']} | {_f(v['p50'])} | {_f(v['p95'])} | {_f(v['max'])} | "
            f"{v['budget_s']:g} | {'yes' if v['met'] else 'no' if v['n'] else '-'} |"
        )
    out += [
        "",
        (
            "**All three budgets are met on the full section: the REC-02 fallback (VZM-PSA) is not "
            "triggered.**"
            if not s["fallback"] and all(v["n"] for v in lat.values())
            else f"**Missed: {', '.join(s['fallback']) or 'none'}. The REC-02 fallback condition is "
            "recorded.**"
        ),
        "",
        "## CP-SAT against greedy (DSC-07)",
        "",
        f"Re-solved instances: {len(doc['curves'])}, {d7['instances']} with a greedy reference (CP-SAT "
        "instances the loop solved, warm-started with the greedy schedule, delay objective only, time from "
        "the call). Lower objective is better. An instance without one is solved cold: the loop could not "
        "cast the greedy schedule into it (no warm start); it counts in the curves' 'instances with a plan' "
        "only.",
        "",
        f"- At {d7['at_s']:g} s: CP-SAT no worse than greedy on {d7['no_worse']} of {d7['instances']} "
        f"(target 100 %), better on {d7['better']} of {d7['instances']} (target >= "
        f"{PERCENT * d7['share_required']:.0f} %): **{'met' if d7['met'] else 'not met'}**.",
        f"- In the loop (the primary solve, frozen decisions kept, the delay capped by greedy's, "
        f"`opt.time_limit_s`): {s['in_loop']['with_plan']} of {s['in_loop']['solves']} solves returned a "
        "plan; "
        f"no worse than greedy on {s['in_loop']['no_worse']}, better on {s['in_loop']['better']}.",
        "",
        "### Time-to-quality (CP-SAT objective / greedy objective)",
        "",
        "| Time (s) | Instances with a plan | Median | P10 | P90 | No worse than greedy | Better |",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    n = len(doc["curves"])
    for t in ttq["sample_s"]:
        r = ratios_at(doc, float(t))
        q10 = r[int(P10 * (len(r) - 1))] if r else None
        q90 = r[int(P90 * (len(r) - 1))] if r else None
        no_worse, better = sum(1 for x in r if x <= 1), sum(1 for x in r if x < 1)
        out.append(
            f"| {t:g} | {len(r)} of {n} | {_f(statistics.median(r) if r else None, '.3f')} | "
            f"{_f(q10, '.3f')} | {_f(q90, '.3f')} | {no_worse} | {better} |"
        )
    out += [
        "",
        "### Per instance",
        "",
        f"| Instance | Trains | Operations | Greedy | CP-SAT at {d7['at_s']:g} s | CP-SAT at end "
        "| First plan (s) | Build (s) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, c in sorted(doc["curves"].items()):
        first = c["points"][0][0] if c["points"] else None
        out.append(
            f"| {name}{' (disruption)' if c['disruption'] else ''} | {c['trains']} | {c['operations']} | "
            f"{_f(c['greedy'], '.0f')} | {_f(best_at(c['points'], d7['at_s']), '.0f')} | "
            f"{_f(best_at(c['points'], c['limit_s']), '.0f')} | {_f(first)} | {_f(c['build_s'])} |"
        )
    out.append("")
    return "\n".join(out)
