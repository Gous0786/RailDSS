"""Comparison modes of a scenario: BL-0, BL-1, BL-2, BL-3 and BL-5 (spec §12.2, FR-SCN-05/08; issue #168).

One harness runs a scenario under every arm, with the same day, demand, seed and disruptions:

* **BL-0**: the twin, first come first served, no decision support (the loop's own BL-0 run of the day);
* **BL-1**: the decision loop with the greedy planner (controller practice);
* **BL-2**: the DSS with auto-accept, the CP-SAT rolling horizon;
* **BL-3**: BL-2 with the degraded predictor (noisy ETAs, ``pred.degraded``);
* **BL-5**: the historical reference of the scenario's freight day (the Aug 2025 freight log, FR-KPI-11),
  where it exists: freight detention only, the log has no passenger actuals.

The loop arms plan in the scenario's window (:func:`raildss_orchestrator.scenarios.with_loop`); their KPIs are
the day's (FR-KPI-05) plus the conflict (D1, D2) and alert (H1, H2) KPIs of the window. The result is an
evaluation export (``docs/kpi/evaluation-export.md``, schema ``docs/kpi/evaluation.schema.json``) and a
Markdown report with the KPI deltas.

**Seeds and determinism** (issue #220, spec §12.5 M3-SC-4). An evaluation runs each scenario on N seeds
(``eval.seeds``): seed k plays the scenario with its seed + k and the twin with ``twin.sim.default_seed`` + k
(:func:`seeded`); seed 0 is the scenario as written. CP-SAT stops after a deterministic time
(``eval.cpsat``), so the same scenario and seed reproduce every arm's KPIs. Each seed's rows are kept under
``seeds/<scenario>/seed-<k>.json``; the scenario's export holds their mean, the spread (min, max) and the
per-seed KPIs (:func:`aggregate`), and records the planner commit it was run with (:func:`planner_commit`).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import functools
import json
import os
import re
import statistics
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from raildss_dss import d2_causes
from raildss_params import load
from raildss_twin import run, scenario
from raildss_twin.scenario import Scenario

from .scenarios import LOOP_ARMS, SECONDS_PER_HOUR, SECONDS_PER_MIN, SPAN_S, loopable, with_loop

ARMS = ("BL-0", "BL-1", "BL-2", "BL-3", "BL-5")
LOOPS = ("BL-1", "BL-2", "BL-3")
KPI_NAME = re.compile(r"^[A-Z][0-9]+_[A-Za-z0-9_]+$")  # the export's KPI names
REPO = Path(__file__).resolve().parents[2]
REFERENCE = REPO / "docs" / "kpi" / "historical-reference-ktv-psa.json"
PLANNER_PATHS = ("src", "config")  # what a planner commit covers: the code and the register
PLANNER_ENV = "RAILDSS_PLANNER_COMMIT"  # where git is not available (a WSL copy of the tree)
SAFETY = re.compile(r"executed (\d+) head-on, (\d+) deadlocks")
ORDERS = re.compile(r"(\d+) recommendations accepted, (\d+) orders issued")
SCHEMA_VERSION = 1
GREEDY_PLAN = "greedy"  # the loop's greedy candidate (M3-SC-3)
PLAN_COUNTS = ("verified", "built", "greedy_verified", "greedy_cycles")  # plans_verified, summed over seeds
SHOWN = (
    "A5_weighted_delay_train_min",
    "A2_section_punctuality_pct",
    "A4_mean_arrival_delay_min",
    "A6_mean_exit_delay_min",
    "A6_p90_exit_delay_min",
    "B1_trains_exited",
    "C2_freight_detention_h",
    "F1_unplanned_stops",
    "D1_median_conflict_lead_min",
    "D2_resolved_before_occurrence_pct",
    "D16_precision_pct",
    "D16_recall_pct",
    "H1_alerts_per_controller_hour",
    "H2_flood_events",
)
WINDOW_KPIS = (  # measured in the loop window, not by BL-0
    "D1_median_conflict_lead_min",
    "D2_resolved_before_occurrence_pct",
    "D16_alerted",
    "D16_precision_pct",
    "D16_recall_pct",
    "H1_alerts_per_controller_hour",
    "H2_flood_events",
)
NL = "\n"
MEANING = {
    "BL-0": "no decision support",
    "BL-1": "loop, greedy planner",
    "BL-2": "DSS, CP-SAT",
    "BL-3": "DSS, degraded predictor",
    "BL-5": "historical reference",
}
NOTES = {
    "BL-0": "The twin with the scripted disruptions, first come first served, no decision support.",
    "BL-1": "The decision loop with the greedy planner (controller practice).",
    "BL-2": "The DSS with auto-accept: the CP-SAT rolling horizon.",
    "BL-3": "The DSS with the degraded predictor (pred.degraded noise on every ETA).",
    "BL-5": "The historical reference (K1): the freight log of the day; it has freight only, no passenger "
    "actuals.",
}


def _kpis(values: dict[str, Any]) -> dict[str, float | None]:
    return {k: (None if v is None else float(v)) for k, v in values.items() if KPI_NAME.match(k)}


def _freight_day(sc: Scenario) -> str | None:
    """The calendar day of the scenario's freight day instance (``aug25-day-07`` -> ``2025-08-07``)."""
    m = re.fullmatch(r"aug25-day-(\d{2})", sc.freight_day or "")
    return f"2025-08-{m.group(1)}" if m else None


def reference_row(sc: Scenario, reference: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """BL-5 for the scenario's freight day, or None when the log has no such day."""
    ref = reference if reference is not None else json.loads(REFERENCE.read_text(encoding="utf-8"))
    day = _freight_day(sc)
    delay = ref.get("delay_indicators", {}).get("by_day", {}).get(day) if day else None
    if delay is None:
        return None
    kpis: dict[str, float | None] = dict.fromkeys(SHOWN)
    kpis["C2_freight_detention_h"] = float(delay["detention_hours"])
    return {
        "scenario": sc.id,
        "arm": "BL-5",
        "kpis": kpis,
        "plans_verified": None,
        "notes": f"{NOTES['BL-5']} Freight log of {day}.",
    }


def seeded(world: run.World, sc: Scenario, k: int) -> tuple[run.World, Scenario]:
    """The world and scenario of seed ``k``: the scenario's seed + k (its disruption draws) and the twin's
    ``twin.sim.default_seed`` + k (entry delays, run-time and dwell noise, freight halts). Seed 0 is the
    scenario as written. The register's version stamp is unchanged: the seed is recorded with the run."""
    if k == 0:
        return world, sc
    reg = world.register
    sim = dict(reg.value("twin.sim"))
    sim["default_seed"] = int(sim["default_seed"]) + k
    params = dict(reg.parameters)
    params["twin.sim"] = params["twin.sim"].model_copy(update={"value": sim})
    world_k = dataclasses.replace(world, register=reg.model_copy(update={"parameters": params}))
    return world_k, sc.model_copy(update={"seed": sc.seed + k})


def planner_commit() -> str | None:
    """The last commit that changed the code or the register (``src``, ``config``), with ``-dirty`` when they
    have uncommitted changes; ``RAILDSS_PLANNER_COMMIT`` where git is not available. Evidence run with an
    older planner than the report's is listed by the DSC report (issue #220)."""
    if os.environ.get(PLANNER_ENV):
        return os.environ[PLANNER_ENV]
    try:
        git = ["git", "-C", str(REPO)]
        head = subprocess.run(
            [*git, "log", "-1", "--format=%h", "--", *PLANNER_PATHS],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        dirty = subprocess.run(
            [*git, "status", "--porcelain", "--", *PLANNER_PATHS], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    return (f"{head}-dirty" if dirty else head) or None


def evaluate(
    world: run.World,
    sc: Scenario,
    *,
    arms: Sequence[str] = ARMS,
    span_s: float = SPAN_S,
    deterministic: bool = True,
    attribution_out: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The rows of one scenario, one per arm (FR-SCN-05). ``deterministic``: CP-SAT with a deterministic
    time limit (issue #220); off, the wall-clock budget of the loop. ``attribution_out`` receives each loop
    arm's per-cycle gain attribution (issue #221; it replays the day once per cycle that adds orders)."""
    rows: list[dict[str, Any]] = []
    base: dict[str, Any] | None = None
    looped = loopable(sc) or not sc.disruptions
    for arm in (a for a in arms if a in LOOPS and looped):
        summary, comp = with_loop(
            world, sc, arm, span_s, deterministic=deterministic, attribution=attribution_out is not None
        )
        if attribution_out is not None:
            attribution_out[arm] = comp["attribution"]
        base = base or comp["arms"]["BL-0"]  # every loop arm compares with the same BL-0 run
        kpis = _kpis(comp["arms"][arm]) | _kpis(comp.get("conflicts", {})) | _kpis(comp.get("alerts", {}))
        built = sum(len(cy.candidates) for cy in summary.cycles)
        verified = sum(c.verified for cy in summary.cycles for c in cy.candidates)
        # M3-SC-3 (issue #245): the cycles that built a greedy plan, and those whose greedy plan passed G0-G3
        greedy = [c for cy in summary.cycles for c in cy.candidates if c.name == GREEDY_PLAN]
        safety = comp.get("safety", {})
        rows.append(
            {
                "scenario": sc.id,
                "title": sc.title,
                "arm": arm,
                "kpis": kpis,
                "plans_verified": {
                    "verified": verified,
                    "built": built,
                    "greedy_verified": sum(c.verified for c in greedy),
                    "greedy_cycles": len(greedy),
                },
                "d2_unaddressed": comp.get("d2_unaddressed"),
                "d16_tracks": comp.get("d16_tracks"),
                "notes": f"{NOTES[arm]} Window {summary.from_s / SECONDS_PER_HOUR:.2f}-"
                f"{summary.to_s / SECONDS_PER_HOUR:.2f} h; "
                f"executed {safety.get('head_on', 0)} head-on, {safety.get('deadlocks', 0)} deadlocks; "
                f"{summary.accepted} recommendations accepted, {summary.orders} orders issued.",
            }
        )
    if "BL-0" in arms:
        if base is None:  # no loop arm: the day under BL-0 with the scenario's disruptions
            from .scenarios import bl0

            base = bl0(world, sc).kpis
        rows.insert(
            0,
            {
                "scenario": sc.id,
                "title": sc.title,
                "arm": "BL-0",
                "kpis": _kpis(base) | dict.fromkeys(WINDOW_KPIS),
                "plans_verified": None,
                "notes": NOTES["BL-0"],
            },
        )
    if "BL-5" in arms:
        ref = reference_row(sc)
        if ref is not None:
            rows.append(ref)
    return rows


def export(
    rows: list[dict[str, Any]],
    world: run.World,
    *,
    scenario_set: str,
    generated_by: str,
    span_s: float,
    seed: int = 0,
    seeds: Sequence[int] | None = None,
    planner: str | None = None,
    deterministic: bool | None = None,
) -> dict[str, Any]:
    """An evaluation export (``docs/kpi/evaluation.schema.json``). ``seed``: the seed offset of a one-seed
    run; ``seeds``: the seeds an aggregate holds (issue #220)."""
    out: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run": {
            "network_version": world.layout.network_version,
            "register_version": world.register.version,
            "scenario_set": scenario_set,
            "seed": seed,
            "generated_by": generated_by,
            "generated_on": dt.date.today().isoformat(),
            "sample": False,
            "notes": "Each scenario's own seed and day instance (scenario files); every arm of a scenario "
            f"runs the same day, demand and disruptions. Loop window {span_s / SECONDS_PER_MIN:g} min.",
        },
        "rows": rows,
    }
    if seeds is not None:
        out["run"]["seeds"] = list(seeds)
        out["run"]["notes"] += (
            f" Seeds {', '.join(map(str, seeds))} (seed k: the scenario's seed + k, the twin's default seed "
            "+ k); KPIs are means over the seeds, with their spread and per-seed values; counts in the notes "
            "are sums."
        )
    if planner is not None:
        out["run"]["planner_commit"] = planner
    if deterministic is not None:
        out["run"]["deterministic"] = deterministic
    return out


def _mean(values: Sequence[float | None]) -> float | None:
    v = [x for x in values if x is not None]
    return statistics.fmean(v) if v else None


def aggregate(per_seed: Mapping[int, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """One row per arm over the seeds (issue #220): the KPIs' means, their spread (min, max) and per-seed
    values; verified plans and the notes' counts (executed head-on and deadlocks, recommendations accepted,
    orders issued) summed. An arm missing from a seed (no loop arm) is aggregated over the seeds it has."""
    seeds = sorted(per_seed)
    arms: dict[str, dict[int, dict[str, Any]]] = {}
    for k in seeds:
        for r in per_seed[k]:
            arms.setdefault(r["arm"], {})[k] = r
    out = []
    for arm, by in arms.items():
        ks = sorted(by)
        first = by[ks[0]]
        names = list(dict.fromkeys(n for k in ks for n in by[k]["kpis"]))
        kpis = {n: _mean([by[k]["kpis"].get(n) for k in ks]) for n in names}
        spread = {}
        for n in names:
            v = [x for k in ks if (x := by[k]["kpis"].get(n)) is not None]
            if v:
                spread[n] = [min(v), max(v)]
        pvs = [by[k]["plans_verified"] for k in ks if by[k].get("plans_verified")]
        notes = first.get("notes", "")
        for pattern in (SAFETY, ORDERS):
            found = [m for k in ks if (m := pattern.search(by[k].get("notes", "")))]
            if found:
                sums = [sum(int(m.group(i)) for m in found) for i in range(1, pattern.groups + 1)]
                notes = pattern.sub(functools.partial(_with_counts, counts=sums), notes, count=1)
        row = {
            "scenario": first["scenario"],
            "title": first.get("title", ""),
            "arm": arm,
            "kpis": kpis,
            "plans_verified": (
                {key: sum(p[key] for p in pvs) for key in PLAN_COUNTS if all(key in p for p in pvs)}
                if pvs
                else None
            ),
            "notes": notes
            + (f" Over seeds {', '.join(map(str, ks))}: counts are sums." if len(ks) > 1 else ""),
            "d2_unaddressed": _sum_counts([by[k].get("d2_unaddressed") for k in ks]),
            "d16_tracks": [p for k in ks for p in by[k].get("d16_tracks") or []] or None,
            "seeds": len(ks),
            "spread": spread,
            "per_seed": [{"seed": k, "kpis": by[k]["kpis"]} for k in ks],
        }
        if first.get("title") is None:
            del row["title"]
        out.append(row)
    return out


def _sum_counts(counts: Sequence[Mapping[str, int] | None]) -> dict[str, int] | None:
    """The D2 breakdowns of the seeds added up (None when no seed has one: an arm without a loop)."""
    have = [c for c in counts if c]
    return {k: sum(c.get(k, 0) for c in have) for k in have[0]} if have else None


def _with_counts(m: re.Match[str], counts: Sequence[int]) -> str:
    """``m``'s text with its two counts replaced by ``counts``."""
    text, start = m.group(0), m.start()
    for i in reversed(range(1, m.re.groups + 1)):  # from the right, so the earlier spans stay valid
        a, b = m.span(i)
        text = text[: a - start] + str(counts[i - 1]) + text[b - start :]
    return text


def compare_seeds(rerun: Path, reference: Path) -> dict[str, Any]:
    """M3-SC-4 (issue #245): each scenario-seed export of ``rerun`` against ``reference``'s, arm by arm:
    whether every KPI is the same, and the largest difference. Determinism holds when every arm is equal."""
    arms: dict[str, dict[str, Any]] = {}
    which: list[tuple[str, int]] = []
    for p in sorted((rerun / "seeds").glob("SCN-*/seed-*.json")):
        doc = json.loads(p.read_text(encoding="utf-8"))
        sc, k = p.parent.name, int(doc["run"]["seed"])
        ref = reference / "seeds" / sc / p.name
        if not ref.exists():
            continue
        which.append((sc, k))
        old = {r["arm"]: r["kpis"] for r in json.loads(ref.read_text(encoding="utf-8"))["rows"]}
        for r in doc["rows"]:
            if r["arm"] not in old:
                continue
            a, b = r["kpis"], old[r["arm"]]
            diffs = [abs(float(a[n]) - float(b[n])) for n in a if a[n] is not None and b.get(n) is not None]
            same = all(a.get(n) == b.get(n) for n in set(a) | set(b))
            arms[f"{sc} seed {k} {r['arm']}"] = {"equal": same, "max_abs_diff": max(diffs, default=0.0)}
    sc, k = which[0] if which else ("-", 0)
    return {"scenario": sc, "seed": k, "compared": [f"{s} seed {n}" for s, n in which], "arms": arms}


def seed_path(out_dir: Path, scenario_id: str, k: int) -> Path:
    return out_dir / "seeds" / scenario_id / f"seed-{k}.json"


def load_seeds(out_dir: Path, scenario_id: str) -> dict[int, dict[str, Any]]:
    """The per-seed exports of a scenario kept under ``out_dir`` (seed -> export)."""
    docs = {}
    for p in (out_dir / "seeds" / scenario_id).glob("seed-*.json"):
        doc = json.loads(p.read_text(encoding="utf-8"))
        docs[int(doc["run"]["seed"])] = doc
    return dict(sorted(docs.items()))


def markdown(sc: Scenario, rows: list[dict[str, Any]], generated_by: str) -> str:
    """The report of one scenario: KPIs by arm, differences from BL-0 and BL-2 against BL-1."""
    arms = [r["arm"] for r in rows]
    by = {r["arm"]: r["kpis"] for r in rows}

    spread = {r["arm"]: r.get("spread", {}) for r in rows if r.get("seeds", 1) > 1}

    def cell(v: float | None, arm: str = "", k: str = "") -> str:
        if v is None:
            return "-"
        lo_hi = spread.get(arm, {}).get(k)
        if lo_hi is None or lo_hi[0] == lo_hi[-1]:
            return f"{v:g}"
        return f"{v:g} ({lo_hi[0]:g} to {lo_hi[-1]:g})"

    def diff(a: float | None, b: float | None) -> str:
        return "-" if a is None or b is None else f"{a - b:+.2f}"

    deltas = [a for a in arms if a not in ("BL-0", "BL-5")] if "BL-0" in by else []
    pair = ["BL-2 - BL-1"] if {"BL-1", "BL-2"} <= by.keys() else []
    head = [*arms, *(f"{a} - BL-0" for a in deltas), *pair]
    out = [
        f"# {sc.id}: {sc.title} (evaluation, issue #168)",
        "",
        f"Generated by `{generated_by}`.",
        "",
        *(
            [
                f"Over {max(r.get('seeds', 1) for r in rows)} seeds: each KPI is the mean, with the range "
                "over the seeds in brackets where it varies; the differences are of the means (issue #220).",
                "",
            ]
            if spread
            else []
        ),
        "| Arm | Meaning | Plans verified | Notes |",
        "|---|---|---:|---|",
    ]
    for r in rows:
        pv = r.get("plans_verified")
        verified = f"{pv['verified']} / {pv['built']}" if pv else "-"
        out.append(f"| {r['arm']} | {MEANING[r['arm']]} | {verified} | {r.get('notes', '')} |")
    out += ["", "| KPI | " + " | ".join(head) + " |", "|---|" + "---:|" * len(head)]
    for k in SHOWN:
        vals = [by[a].get(k) for a in arms]
        row = [cell(v, a, k) for v, a in zip(vals, arms, strict=True)]
        row += [diff(by[a].get(k), by["BL-0"].get(k)) for a in deltas]
        if {"BL-1", "BL-2"} <= by.keys():
            row.append(diff(by["BL-2"].get(k), by["BL-1"].get(k)))
        out.append(f"| {k} | " + " | ".join(row) + " |")
    out += unaddressed_section([r for r in rows if r.get("d2_unaddressed")])
    return "\n".join(out) + "\n"


def unaddressed_section(rows: list[dict[str, Any]]) -> list[str]:
    """D2: the conflicts that occurred in the window, by the cause they went unaddressed (issue #224)."""
    if not rows:
        return []
    causes = d2_causes.CAUSES
    out = [
        "",
        "## Conflicts that occurred and went unaddressed (D2, issue #224)",
        "",
        "| Arm | Occurred | " + " | ".join(d2_causes.LABELS[c] for c in causes) + " | Addressed | Largest |",
        "|---|---:|" + "---:|" * (len(causes) + 1) + "---|",
    ]
    for r in rows:
        k = r["d2_unaddressed"]
        top = d2_causes.largest(k)
        out.append(
            f"| {r['arm']} | {k['occurred']} | "
            + " | ".join(str(k[c]) for c in causes)
            + f" | {k[d2_causes.ADDRESSED]} | {d2_causes.LABELS[top] if top else '-'} |"
        )
    return out


def run_scenarios(
    world: run.World,
    ids: Sequence[str],
    *,
    arms: Sequence[str] = ARMS,
    span_s: float = SPAN_S,
    seeds: Sequence[int] = (0,),
    deterministic: bool = True,
    attribution: dict[tuple[str, int], dict[str, Any]] | None = None,
) -> Iterator[tuple[Scenario, int, list[dict[str, Any]]]]:
    """Each scenario's rows, seed by seed, as soon as they are done (a batch that stops keeps what it
    finished). The scenario returned is the one as written; the rows are of its seed ``k``
    (:func:`seeded`). ``attribution`` receives each (scenario, seed)'s gain attribution by arm (issue
    #221)."""
    library = {s.id: s for s in scenario.load_library_v1() if s.executable}
    missing = [i for i in ids if i not in library]
    if missing:
        raise ValueError(f"not executable scenarios of library v1: {', '.join(missing)}")
    unknown = [a for a in arms if a not in ARMS]
    if unknown:
        raise ValueError(f"unknown arms {unknown}; the arms are {', '.join(ARMS)}")
    assert set(LOOPS) <= set(LOOP_ARMS)

    def runs() -> Iterator[tuple[Scenario, int, list[dict[str, Any]]]]:
        for i in ids:
            for k in seeds:
                world_k, sc_k = seeded(world, library[i], k)
                out = attribution.setdefault((i, k), {}) if attribution is not None else None
                rows = evaluate(
                    world_k, sc_k, arms=arms, span_s=span_s, deterministic=deterministic, attribution_out=out
                )
                yield library[i], k, rows

    return runs()


def unaddressed_report(out_dir: Path, generated_by: str) -> str:
    """``docs/kpi/d2-unaddressed.md``: the D2 breakdown of every scenario evaluated in ``out_dir``
    (issue #224), per arm, with the largest cause of each scenario and of the arm."""
    docs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out_dir.glob("SCN-*.json"))]
    rows = [r for d in docs for r in d["rows"] if r.get("d2_unaddressed")]
    causes = d2_causes.CAUSES
    head = " | ".join(d2_causes.LABELS[c] for c in causes)
    out = [
        "# D2: the conflicts that occur and go unaddressed (issue #224)",
        "",
        "D2 (DSC-04) is the share of the conflicts the detector reports that are over before they "
        "occur. This report takes the others, the conflicts that **occurred** in the ground truth within "
        "the loop window, and says where the decision loop lost each one. Causes, in the order the loop "
        "would have had to act:",
        "",
        *(f"* **{d2_causes.LABELS[c]}**" for c in causes),
        "",
        "A conflict counts as *addressed* when an order for it was executed (seen executed as issued) "
        "before its predicted time and it occurred anyway; it is in no cause. The required lead for an "
        "order to be executed in time is the station master's acknowledgement latency "
        "(`hitl.sm_ack_latency_s`, mean 60 s). Conflicts of priority P4 are informational and are not "
        "targeted: they are in *not targeted*.",
        "",
        "A conflict **in progress at the loop's first tick** (first reported at it with less than the "
        "required lead: under way, or about to be, before the loop existed) is an artefact of a window "
        "that starts mid-day, not a loop failure. It is counted apart and left out of *Occurred*, as D1 "
        "and D2 leave it out (issue #262).",
        "",
        f"Generated by `{generated_by}`; counts are sums over the seeds kept for each scenario.",
    ]
    for arm in sorted({r["arm"] for r in rows}):
        arm_rows = [r for r in rows if r["arm"] == arm]
        total = dict.fromkeys((*causes, d2_causes.ADDRESSED, "occurred", d2_causes.AT_START), 0)
        out += [
            "",
            f"## {arm}: {MEANING[arm]}",
            "",
            f"| Scenario | Occurred | {head} | Addressed | Largest cause | {d2_causes.AT_START_LABEL} |",
            "|---|---:|" + "---:|" * (len(causes) + 1) + "---|---:|",
        ]
        for r in arm_rows:
            k = r["d2_unaddressed"]
            for key in total:
                total[key] += k.get(key, 0)
            top = d2_causes.largest(k)
            out.append(
                f"| {r['scenario']} | {k['occurred']} | "
                + " | ".join(str(k[c]) for c in causes)
                + f" | {k[d2_causes.ADDRESSED]} | {d2_causes.LABELS[top] if top else '-'} "
                + f"| {k.get(d2_causes.AT_START, '-')} |"
            )
        top = d2_causes.largest(total)
        out.append(
            f"| **All {len(arm_rows)}** | {total['occurred']} | "
            + " | ".join(str(total[c]) for c in causes)
            + f" | {total[d2_causes.ADDRESSED]} | **{d2_causes.LABELS[top] if top else '-'}** "
            + f"| {total[d2_causes.AT_START]} |"
        )
        if top:
            share = 100 * total[top] / max(1, total["occurred"])
            out += [
                "",
                f"**Largest cause ({arm}): {d2_causes.LABELS[top]}**, {total[top]} of the "
                f"{total['occurred']} conflicts that occurred ({share:.0f} %).",
            ]
        out += _too_late_table(arm_rows)
    families = list(load().value("eval.dsc")["disruption_families"])
    done = {r["scenario"] for r in rows}
    pending = [f for f in families if f not in done]
    out += [
        "",
        f"Disruption families covered: {len(families) - len(pending)} of {len(families)}."
        + (f" **Pending (not run yet):** {', '.join(pending)}." if pending else ""),
    ]
    return NL.join(out) + NL


def _too_late_table(rows: list[dict[str, Any]]) -> list[str]:
    """Why the too-late conflicts came so late (issue #225), for the rows that carry the split."""
    have = [r for r in rows if all(k in r["d2_unaddressed"] for k in d2_causes.LATE_DETAIL)]
    if not have:
        return []
    keys = d2_causes.LATE_DETAIL
    out = [
        "",
        "Too late, by why (issue #225):",
        "",
        "| Scenario | Too late | " + " | ".join(d2_causes.LATE_LABELS[k] for k in keys) + " |",
        "|---|---:|" + "---:|" * len(keys),
    ]
    total = dict.fromkeys((d2_causes.TOO_LATE, *keys), 0)
    for r in have:
        k = r["d2_unaddressed"]
        for key in total:
            total[key] += k[key]
        out.append(
            f"| {r['scenario']} | {k[d2_causes.TOO_LATE]} | " + " | ".join(str(k[x]) for x in keys) + " |"
        )
    out.append(
        f"| **All {len(have)}** | {total[d2_causes.TOO_LATE]} | "
        + " | ".join(str(total[x]) for x in keys)
        + " |"
    )
    return out


def merge(out_dir: Path, world: run.World, *, generated_by: str) -> dict[str, Any]:
    """One export of every scenario evaluated in ``out_dir`` (``SCN-*.json``, run in batches): what the
    management view reads (issue #170)."""
    docs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out_dir.glob("SCN-*.json"))]
    rows = [r for d in docs for r in d["rows"]]
    windows = sorted({d["run"]["notes"].rsplit("Loop window ", 1)[-1].rstrip(".") for d in docs})
    out = export(rows, world, scenario_set="library-v1", generated_by=generated_by, span_s=SPAN_S)
    out["run"]["notes"] = (
        f"{len(docs)} scenarios of library v1, each run on its own (its seed, day instance and "
        "disruptions; every arm of a scenario runs the same day, demand and disruptions). Loop window "
        f"{', '.join(windows)}."
    )
    return out
