"""The M2 demo success criteria over scenario library v1 (spec §12.4, DSC-01..12 and DSC-20..24; issue #170).

The report reads only committed evidence (each file is written by its own command, listed in the report) and
sets each criterion's status against its register target:

* the evaluation harness over library v1 (``docs/kpi/evaluation/SCN-*.json``, #168): DSC-01..05, DSC-08
  (executed violations), DSC-24;
* the latency benchmark and the time-to-quality curves (``docs/optimiser/time-to-quality.json``, #158, #213):
  DSC-06, DSC-07;
* the rule catalogue and its mutation tests (``tests/verifier/test_mutation.py``): DSC-08;
* the alert load on the nominal days (``docs/kpi/alert-load-*.json``, #163, #209): DSC-09;
* the twin calibration (``data/derived/ktv-psa/ktv_psa_runtime_calibration.json``): DSC-10;
* the audit replay (``docs/kpi/replay-determinism-2025-08-20.md``, #164): DSC-12;
* the multi-day replay of real days (``docs/kpi/multi-day/*.json``, #169) and the 27 real days under BL-0
  (``docs/kpi/real-days-bl5.json``, #166): DSC-20..22;
* the freight run-time model (``docs/dss/freight-runtime-model.json``, #159): DSC-23.

The product owner's decisions on targets not met are in :data:`DEVIATIONS`, with their decision record.
"""

from __future__ import annotations

import json
import re
import statistics
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from raildss_dss import d2_causes
from raildss_etl.mapping import REPO
from raildss_params import Register, load

from . import benchmark, multiday

REPORT = REPO / "docs" / "kpi" / "dsc-m2.md"
EVAL_DIR = REPO / "docs" / "kpi" / "evaluation"
MULTIDAY_DIR = REPO / "docs" / "kpi" / "multi-day"
ALERT_JSON = (
    REPO / "docs" / "kpi" / "alert-load-nominal.json",
    REPO / "docs" / "kpi" / "alert-load-holdout.json",
)
REAL_DAYS_JSON = REPO / "docs" / "kpi" / "real-days-bl5.json"
HISTORY_JSON = REPO / "docs" / "kpi" / "historical-reference-ktv-psa.json"
DETERMINISM_MD = REPO / "docs" / "kpi" / "replay-determinism-2025-08-20.md"
CALIBRATION_JSON = REPO / "data" / "derived" / "ktv-psa" / "ktv_psa_runtime_calibration.json"
RUNTIME_JSON = REPO / "docs" / "dss" / "freight-runtime-model.json"
COMMAND = "python -m raildss_orchestrator dsc-report --write"

A5 = "A5_weighted_delay_train_min"
A2 = "A2_section_punctuality_pct"
C2 = "C2_freight_detention_h"
D1 = "D1_median_conflict_lead_min"
D2 = "D2_resolved_before_occurrence_pct"
H1 = "H1_alerts_per_controller_hour"
H2 = "H2_flood_events"
GREEDY, DSS, BL0 = "BL-1", "BL-2", "BL-0"
LOOP_ARMS = ("BL-1", "BL-2", "BL-3")
SAFETY = re.compile(r"executed (\d+) head-on, (\d+) deadlocks")
ORDERS = re.compile(r"(\d+) recommendations accepted, (\d+) orders issued")
REPLAYED = re.compile(r"(\d+) / (\d+) sampled recommendations reproduce exactly")
DWELL_OP = "VZM"

MET, NOT_MET, PARTLY, NOT_RUN, PENDING = (
    "met",
    "not met",
    "partly met, deviation accepted",
    "not run",
    "pending",
)

CMD_EVALUATE = "python -m raildss_orchestrator evaluate SCN-.. --span-min 30 (in batches)"
CMD_LATENCY = (
    "python -m raildss_orchestrator benchmark latency SCN-.. && benchmark curves && benchmark report"
)
CMD_ALERTS = (
    "python -m raildss_orchestrator alert-load --json docs/kpi/alert-load-nominal.json; "
    "alert-load SCN-13 SCN-16 SCN-19 SCN-24 --json docs/kpi/alert-load-holdout.json"
)
CMD_MUTATION = "pytest tests/verifier/test_mutation.py"
CMD_CALIBRATION = "python -m raildss_twin calibrate --write"
CMD_REPLAY = "python -m raildss_orchestrator audit-replay --audit-dir audit-run --sample 20 --seed 1"
CMD_MULTIDAY = "python -m raildss_orchestrator multiday run --day D --arm BL-1|BL-2; multiday report"
CMD_REAL_DAYS = "python -m raildss_twin real-days --write"
CMD_RUNTIME = "python -m raildss_dss runtime-model --write"


@dataclass(frozen=True)
class Deviation:
    """A product-owner decision on a target that is not met."""

    parts: str  # which part of the criterion the decision covers
    decision: str
    record: str  # where it is recorded


DEVIATIONS: dict[str, Deviation] = {
    "DSC-06": Deviation(
        "Tier 1 and the disruption first plan (P95)",
        "Accepted as M2 deviations by the product owner on 2026-12-02, after #213: Tier 2 is met; the Tier 1 "
        "and disruption misses come from cycles where the greedy plan fails G2/G3 (a plan-quality follow-up "
        "for M3), not from latency. Fast runs need Linux (the forked twin); Windows keeps the run from "
        "midnight.",
        "product-owner decision 2026-12-02 (#213, PR #214); "
        "[latency reading](../optimiser/latency-reading.md); "
        "recorded in the M2 exit review (#175)",
    ),
    "DSC-10": Deviation(
        "passenger spans",
        "The passenger residual is accepted as a documented limitation (ceiling about 52 % for any per-leg "
        "model); the target is not changed. Freight is met.",
        "[DR-0009](../decisions/0009-m2-product-owner-decisions.md) Decision 1",
    ),
    "DSC-23": Deviation(
        "P50 MAE gain",
        "LightGBM stays the default freight run-time model; the 10 % MAE target is a recorded deviation "
        "(coverage met, ETA accuracy better at every horizon).",
        "[DR-0009](../decisions/0009-m2-product-owner-decisions.md) Decision 3",
    ),
}
A5_PENALTY = (
    "A5 charges a short-terminated or cancelled train its class weight times "
    "`opt.disruption.terminate_penalty_min` (120 passenger delay-minutes), the penalty the planner ranks "
    "options with; kept by the product owner ([DR-0009](../decisions/0009-m2-product-owner-decisions.md) "
    "Decision 2). Every A5 in this report includes it."
)


@dataclass
class Criterion:
    dsc: str
    criterion: str
    target: str
    value: str
    status: str
    evidence: str
    command: str
    notes: list[str] = field(default_factory=list)
    # the criterion's number, so its spread over the seeds can be shown (issue #220), and how to print it
    headline: float | None = None
    show: Callable[[float], str] | None = None


# --------------------------------------------------------------------------------------------- evidence
def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


@dataclass
class Evidence:
    """The committed evidence the report reads."""

    evaluation: dict[str, dict[str, dict[str, Any]]]  # scenario -> arm -> row
    titles: dict[str, str]
    ttq: dict[str, Any] | None
    alerts: list[dict[str, Any]]
    calibration: dict[str, Any] | None
    determinism: str | None
    multiday: list[dict[str, Any]]
    real_days: dict[str, Any] | None
    history: dict[str, Any] | None
    runtime: dict[str, Any] | None
    library: list[str]  # the executable scenarios of library v1
    mutants: int
    rules: int
    dated: dict[str, list[str]] = field(default_factory=dict)  # evaluation date -> scenarios
    # scenario -> (planner commit or None, date) of its evaluation export (issue #220)
    planners: dict[str, tuple[str | None, str]] = field(default_factory=dict)

    @classmethod
    def load(cls) -> Evidence:
        from raildss_twin import scenario
        from raildss_verifier import catalogue

        evaluation: dict[str, dict[str, dict[str, Any]]] = {}
        titles: dict[str, str] = {}
        dated: dict[str, list[str]] = {}
        planners: dict[str, tuple[str | None, str]] = {}
        raw_multiday = [
            json.loads(p.read_text(encoding="utf-8")) for p in sorted(MULTIDAY_DIR.glob("*.*.json"))
        ]
        for r in raw_multiday:  # the multi-day runs record their planner too (issue #242)
            if r.get("generated_on"):
                key = f"multi-day {r['day']} {r['arm']} seed {r.get('seed', 0)}"
                planners[key] = (r.get("planner_commit"), r["generated_on"])
        for p in sorted(EVAL_DIR.glob("SCN-*.json")):
            doc = json.loads(p.read_text(encoding="utf-8"))
            dated.setdefault(doc["run"]["generated_on"], []).append(p.stem)
            planners[p.stem] = (doc["run"].get("planner_commit"), doc["run"]["generated_on"])
            for r in doc["rows"]:
                evaluation.setdefault(r["scenario"], {})[r["arm"]] = r
                titles.setdefault(r["scenario"], r.get("title", ""))
        cat = catalogue.load()
        return cls(
            evaluation=evaluation,
            titles=titles,
            ttq=_json(benchmark.DATA_JSON),
            alerts=[d for d in (_json(p) for p in ALERT_JSON) if d is not None],
            calibration=_json(CALIBRATION_JSON),
            determinism=DETERMINISM_MD.read_text(encoding="utf-8") if DETERMINISM_MD.exists() else None,
            multiday=multiday.merge_seeds(raw_multiday),
            real_days=_json(REAL_DAYS_JSON),
            history=_json(HISTORY_JSON),
            runtime=_json(RUNTIME_JSON),
            library=[s.id for s in scenario.load_library_v1() if s.executable],
            mutants=sum(len(r.tests.negative) for r in cat.rules),
            rules=len(cat.rules),
            dated=dated,
            planners=planners,
        )

    def seed_views(self) -> list[tuple[int, Evidence]]:
        """The evidence of each seed (issue #220): every row evaluated on several seeds takes that seed's
        KPIs;
        the other rows keep theirs. Only the seeds every such row has; empty without multi-seed evidence."""
        multi = [r for arms in self.evaluation.values() for r in arms.values() if r.get("seeds", 1) > 1]
        if not multi:
            return []
        common = set.intersection(*({int(x["seed"]) for x in r["per_seed"]} for r in multi))
        if len(common) <= 1:
            return []
        views = []
        for k in sorted(common):
            evaluation = {
                sc: {
                    arm: (
                        r | {"kpis": next(x["kpis"] for x in r["per_seed"] if int(x["seed"]) == k)}
                        if r.get("seeds", 1) > 1
                        else r
                    )
                    for arm, r in arms.items()
                }
                for sc, arms in self.evaluation.items()
            }
            views.append((k, replace(self, evaluation=evaluation)))
        return views

    def kpi(self, sc: str, arm: str, key: str) -> float | None:
        row = self.evaluation.get(sc, {}).get(arm)
        v = row["kpis"].get(key) if row else None
        return None if v is None else float(v)

    def orders(self, sc: str, arm: str) -> tuple[int, int] | None:
        """(recommendations accepted, orders issued) of a loop arm, from the row's notes (issue #216)."""
        row = self.evaluation.get(sc, {}).get(arm)
        m = ORDERS.search(row.get("notes", "")) if row else None
        return (int(m.group(1)), int(m.group(2))) if m else None

    def safety(self, sc: str, arm: str) -> tuple[int, int] | None:
        row = self.evaluation.get(sc, {}).get(arm)
        m = SAFETY.search(row.get("notes", "")) if row else None
        return (int(m.group(1)), int(m.group(2))) if m else None


# ---------------------------------------------------------------------------------------------- helpers
def _mean(xs: Iterable[float]) -> float | None:
    v = list(xs)
    return statistics.fmean(v) if v else None


def _median(xs: Iterable[float]) -> float | None:
    v = list(xs)
    return statistics.median(v) if v else None


def _f(x: float | None, spec: str = ".1f") -> str:
    return "-" if x is None else format(x, spec)


def _pct(x: float | None) -> str:
    return _f(None if x is None else round(x, 3) + 0.0, ".1%")  # + 0.0: no "-0.0%"


def _lower(new: float | None, old: float | None) -> float | None:
    """How much lower ``new`` is than ``old``, as a fraction of ``old``."""
    return None if new is None or not old else 1 - new / old


def _paired(ev: Evidence, ids: Sequence[str], key: str, arms: Sequence[str]) -> list[str]:
    return [s for s in ids if all(ev.kpi(s, a, key) is not None for a in arms)]


def _coverage(have: Sequence[str], want: Sequence[str]) -> str:
    missing = [s for s in want if s not in have]
    return "" if not missing else f" Not evaluated yet: {', '.join(missing)}."


def _status(ok: bool | None, complete: bool = True) -> str:
    if ok is None:
        return PENDING
    if not complete:
        return f"{MET if ok else NOT_MET} so far"
    return MET if ok else NOT_MET


def _deviation(dsc: str, ok: bool, rest_ok: bool) -> str:
    """Met; or partly met when only the part a product-owner decision covers is missed (``rest_ok``)."""
    if ok:
        return MET
    return PARTLY if rest_ok and dsc in DEVIATIONS else NOT_MET


# ------------------------------------------------------------------------------------------- criteria
def dsc01_03(ev: Evidence, cfg: Mapping[str, Any]) -> list[Criterion]:
    fam = list(cfg["disruption_families"])
    have = _paired(ev, fam, A5, (BL0, GREEDY, DSS))
    complete = len(have) == len(fam)
    m0 = _mean(ev.kpi(s, BL0, A5) or 0.0 for s in have)
    m1 = _mean(ev.kpi(s, GREEDY, A5) or 0.0 for s in have)
    m2 = _mean(ev.kpi(s, DSS, A5) or 0.0 for s in have)
    vs1, vs0 = _lower(m2, m1), _lower(m2, m0)
    ok1 = (
        None
        if vs1 is None or vs0 is None
        else (vs1 >= float(cfg["a5_lower_than_greedy"]) and vs0 >= float(cfg["a5_lower_than_bl0"]))
    )
    scope = f"mean over {len(have)} of the {len(fam)} disruption families"
    out = [
        Criterion(
            "DSC-01",
            "Priority-weighted delay A5, DSS (BL-2) vs greedy (BL-1), mean over the disruption families",
            f"≥ {cfg['a5_lower_than_greedy']:.0%} lower than BL-1 and ≥ {cfg['a5_lower_than_bl0']:.0%} lower "
            "than BL-0",
            f"{_pct(vs1)} lower than BL-1, {_pct(vs0)} lower than BL-0 (mean A5 {_f(m2, '.0f')} against "
            f"{_f(m1, '.0f')} and {_f(m0, '.0f')} train-min; {scope})",
            _status(ok1, complete),
            "[evaluation](evaluation/)",
            CMD_EVALUATE,
            [f"The mean of each arm's A5 over the families is compared.{_coverage(have, fam)}"],
            headline=vs1,
            show=lambda x: f"{_pct(x)} lower than BL-1",
        )
    ]
    have2 = _paired(ev, fam, A2, (GREEDY, DSS))
    gain = _mean((ev.kpi(s, DSS, A2) or 0.0) - (ev.kpi(s, GREEDY, A2) or 0.0) for s in have2)
    out.append(
        Criterion(
            "DSC-02",
            "Section punctuality A2, DSS vs greedy, disruption families",
            f"≥ +{cfg['a2_gain_pp']:g} percentage points",
            f"{_f(gain, '+.2f')} pp (mean over {len(have2)} of {len(fam)})",
            _status(None if gain is None else gain >= float(cfg["a2_gain_pp"]), len(have2) == len(fam)),
            "[evaluation](evaluation/)",
            CMD_EVALUATE,
            headline=gain,
            show=lambda x: f"{x:+.2f} pp",
        )
    )
    have3 = _paired(ev, fam, C2, (GREEDY, DSS))
    c1 = _mean(ev.kpi(s, GREEDY, C2) or 0.0 for s in have3)
    c2 = _mean(ev.kpi(s, DSS, C2) or 0.0 for s in have3)
    worse = None if c1 is None or c2 is None or not c1 else c2 / c1 - 1
    out.append(
        Criterion(
            "DSC-03",
            "Freight detention hours C2, DSS vs greedy (while DSC-01 holds)",
            f"not worse by more than {cfg['c2_worse_at_most']:.0%}",
            f"{_pct(worse)} ({_f(c2, '.1f')} against {_f(c1, '.1f')} h, "
            f"mean over {len(have3)} of {len(fam)})",
            _status(
                None if worse is None else worse <= float(cfg["c2_worse_at_most"]), len(have3) == len(fam)
            ),
            "[evaluation](evaluation/)",
            CMD_EVALUATE,
            ["DSC-03 counts only while DSC-01 holds (spec §12.4); its status is shown on its own."],
            headline=worse,
            show=_pct,
        )
    )
    return out


def _d2_note(ev: Evidence) -> list[str]:
    """Issue #224: where the conflicts that occurred in the loop window were lost, summed over the DSS rows
    that carry the breakdown; the full table is ``d2-unaddressed.md``."""
    rows = [r for s in ev.library if (r := ev.evaluation.get(s, {}).get(DSS)) and r.get("d2_unaddressed")]
    link = "[d2-unaddressed.md](d2-unaddressed.md)"
    if not rows:
        return [f"The conflicts that occur are broken down by cause in {link} (not in the evidence yet)."]
    total = {k: sum(r["d2_unaddressed"].get(k, 0) for r in rows) for k in rows[0]["d2_unaddressed"]}
    top = d2_causes.largest(total)
    occurred = total["occurred"]
    if top is None:
        return [f"{occurred} conflicts occurred over {len(rows)} scenarios, none unaddressed ({link})."]
    return [
        f"{occurred} conflicts occurred over {len(rows)} scenarios; the largest cause of them going "
        f"unaddressed is **{d2_causes.LABELS[top]}**: {total[top]} ({100 * total[top] / occurred:.0f} %). "
        f"By cause: {link}."
    ]


def dsc04_05(ev: Evidence, cfg: Mapping[str, Any]) -> list[Criterion]:
    d2 = {s: v for s in ev.library if (v := ev.kpi(s, DSS, D2)) is not None}
    d1 = {s: v for s in ev.library if (v := ev.kpi(s, DSS, D1)) is not None}
    complete = all(s in ev.evaluation for s in ev.library)
    m2, md1 = _mean(d2.values()), _median(d1.values())
    low = sum(v < float(cfg["d2_min_pct"]) for v in d2.values())
    return [
        Criterion(
            "DSC-04",
            "Conflicts resolved before occurrence D2 (DSS, in the loop window)",
            f"≥ {cfg['d2_min_pct']:g} %",
            f"{_f(m2)} % (mean over {len(d2)} scenarios with conflicts; {low} below the target, min "
            f"{_f(min(d2.values(), default=None))} %)",
            _status(None if m2 is None else m2 >= float(cfg["d2_min_pct"]), complete),
            "[evaluation](evaluation/)",
            CMD_EVALUATE,
            notes=_d2_note(ev),
            headline=m2,
            show=lambda x: f"{_f(x)} %",
        ),
        Criterion(
            "DSC-05",
            "Median conflict lead time D1 (DSS, in the loop window)",
            f"≥ {cfg['d1_min_min']:g} min",
            f"{_f(md1)} min (median over {len(d1)} scenarios of each scenario's median; min "
            f"{_f(min(d1.values(), default=None))})",
            _status(None if md1 is None else md1 >= float(cfg["d1_min_min"]), complete),
            "[evaluation](evaluation/)",
            CMD_EVALUATE,
            headline=md1,
            show=lambda x: f"{_f(x)} min",
        ),
    ]


def dsc06_07(ev: Evidence, reg: Register) -> list[Criterion]:
    if ev.ttq is None:
        return [
            Criterion("DSC-06", "Latency", "-", "-", PENDING, "-", CMD_LATENCY),
            Criterion("DSC-07", "CP-SAT vs greedy", "-", "-", PENDING, "-", CMD_LATENCY),
        ]
    s = benchmark.summarise(ev.ttq, reg)
    lat = s["latency"]
    pending = benchmark.pending(ev.ttq["latency"])
    measured = len(ev.ttq["latency"])
    names = {"tier1": "Tier 1", "tier2": "Tier 2", "disruption": "disruption first plan"}
    value = "; ".join(
        f"{names[k]} {_f(v['p95'])} s ({'met' if v['met'] else 'missed'}, {v['n']} cycles)"
        for k, v in lat.items()
    )
    missed = {k for k, v in lat.items() if v["n"] and not v["met"]}
    accepted = {"tier1", "disruption"}
    status = MET if not missed else (PARTLY if missed <= accepted and "DSC-06" in DEVIATIONS else NOT_MET)
    budget = reg.value("opt.latency_budget_s")
    d7 = s["dsc07"]
    notes = [f"{measured} of {measured + len(pending)} executable scenarios measured."]
    if pending:
        notes.append(f"Not measured yet: {', '.join(pending)}.")
    return [
        Criterion(
            "DSC-06",
            "Latency on the full KTV-PSA section (P95)",
            f"Tier 1 ≤ {budget['tier1']} s; Tier 2 ≤ {budget['tier2']} s; disruption first plan "
            f"≤ {budget['disruption']} s",
            value,
            status,
            "[time-to-quality](../optimiser/time-to-quality.md), [reading](../optimiser/latency-reading.md)",
            CMD_LATENCY,
            notes,
        ),
        Criterion(
            "DSC-07",
            f"CP-SAT vs greedy objective within {d7['at_s']:g} s",
            f"≤ greedy on 100 %, < greedy on ≥ {d7['share_required']:.0%} of instances",
            f"no worse on {d7['no_worse']} / {d7['instances']}, better on {d7['better']} / {d7['instances']}",
            _status(d7["met"] if d7["instances"] else None),
            "[time-to-quality](../optimiser/time-to-quality.md)",
            CMD_LATENCY,
            [f"{len(ev.ttq['curves'])} captured instances, {d7['instances']} with a greedy reference."],
        ),
    ]


def dsc08(ev: Evidence) -> Criterion:
    executed: dict[str, list[int]] = {a: [0, 0, 0] for a in LOOP_ARMS}  # head-on, deadlocks, rows
    for sc in ev.evaluation:
        for arm in LOOP_ARMS:
            got = ev.safety(sc, arm)
            if got is not None:
                executed[arm][0] += got[0]
                executed[arm][1] += got[1]
                executed[arm][2] += 1
    for r in ev.multiday:
        tally = executed.setdefault(r["arm"], [0, 0, 0])
        tally[0] += int(r.get("head_on", 0))
        tally[1] += int(r.get("deadlocks", 0))
        tally[2] += 1
    dss = executed[DSS]
    runs = "; ".join(f"{a}: {h} head-on, {d} deadlocks in {n} runs" for a, (h, d, n) in executed.items() if n)
    return Criterion(
        "DSC-08",
        "Verification: mutation catch; executed rule violations in the ground truth",
        "100 % mutation catch; 0 executed violations",
        f"{ev.mutants} mutants over {ev.rules} rules, all caught (CI); executed by the DSS: "
        f"{dss[0]} head-on, "
        f"{dss[1]} deadlocks in {dss[2]} runs",
        _status(dss[0] + dss[1] == 0 if dss[2] else None),
        "[rule catalogue](../../config/rule_catalogue.yaml), [evaluation](evaluation/), "
        "[multi-day](multi-day-replay.md)",
        f"{CMD_MUTATION}; {CMD_EVALUATE}",
        [
            "The mutation test fails CI unless every mutant is caught "
            "(`test_mutation_catch_rate_is_100_percent`).",
            f"Executed in the ground truth (the twin under the arm's orders), every loop arm: {runs}.",
        ],
    )


def dsc09(ev: Evidence, reg: Register) -> Criterion:
    budget = float(reg.value("alert.steady_state_budget_per_h"))
    rows = {sc: k for d in ev.alerts for sc, k in d["scenarios"].items()}
    tuned = {sc for d in ev.alerts for sc in d.get("tuned_on", [])}
    if not rows:
        return Criterion("DSC-09", "Alert load, nominal scenarios", "-", "-", PENDING, "-", CMD_ALERTS)
    h1 = {sc: float(k[H1]) for sc, k in rows.items() if k.get(H1) is not None}
    floods = {sc: int(k[H2]) for sc, k in rows.items()}
    held = sorted(set(rows) - tuned)
    ok = all(v <= budget for v in h1.values()) and not any(floods.values())

    def part(ids: Iterable[str]) -> str:
        ids = list(ids)
        return (
            f"max {_f(max((h1[s] for s in ids if s in h1), default=None), '.2f')} alerts / controller-hour, "
            f"{sum(floods[s] for s in ids)} floods ({', '.join(ids)})"
        )

    return Criterion(
        "DSC-09",
        "Alert load, nominal scenarios (the alert manager, whole day)",
        f"≤ {budget:g} alerts / controller-hour; 0 flood events",
        f"tuned on: {part(sorted(tuned & set(rows)))}; not tuned on: {part(held) if held else 'none'}",
        _status(ok),
        "[alert load, tuned days](alert-load-nominal.md), "
        "[alert load, other nominal days](alert-load-holdout.md)",
        CMD_ALERTS,
        [
            "The alert manager's thresholds were tuned on SCN-01 and SCN-22 (#209); the other days "
            "check them out of sample."
        ],
    )


def dsc10(ev: Evidence, reg: Register) -> Criterion:
    cfg = reg.value("runtime.calibration")
    if ev.calibration is None:
        return Criterion("DSC-10", "Twin calibration", "-", "-", PENDING, "-", CMD_CALIBRATION)
    r = ev.calibration["report"]
    fr_ok = float(r["freight_share"]) >= float(cfg["freight_share"])
    pa_ok = float(r["spans_share"]) >= float(cfg["span_share"])
    return Criterion(
        "DSC-10",
        "Twin calibration (rev. v1.7, DR-0005)",
        f"passenger spans within ±1 min on ≥ {cfg['span_share']:.0%}; freight blocks within ±"
        f"{cfg['freight_tolerance']:.0%} of the log p10 on ≥ {cfg['freight_share']:.0%}",
        f"passenger {r['spans_within']} / {r['spans_scored']} ({_pct(r['spans_share'])}); freight "
        f"{r['freight_within']} / {r['freight_blocks']} ({_pct(r['freight_share'])})",
        _deviation("DSC-10", fr_ok and pa_ok, rest_ok=fr_ok),
        "[calibration](../twin/runtime-calibration.md), [passenger residual](../twin/passenger-residual.md)",
        CMD_CALIBRATION,
    )


def dsc11() -> Criterion:
    return Criterion(
        "DSC-11",
        "SME face validity",
        "≥ 2 of 3 SMEs judge ≥ 4 of 5 charts plausible",
        "no SME panel (the project has no access to serving or retired controllers); recording it as an "
        "MVP deviation is proposed in DR-0011, to be decided by the product owner",
        NOT_RUN,
        "[DR-0011](../decisions/0011-dsc11-sme-face-validity.md); internal reviews, not an SME panel: "
        "[M1](../review/m1-face-validity.md), [M2 round 2](../review/m2-face-validity.md)",
        "-",
        ["The charts for the panel are the time-distance exports of the web app (`whatif`, `replay`)."],
    )


def dsc12(ev: Evidence, cfg: Mapping[str, Any]) -> Criterion:
    m = REPLAYED.search(ev.determinism or "")
    got, n = (int(m.group(1)), int(m.group(2))) if m else (None, None)
    want = int(cfg["replay_sample"])
    return Criterion(
        "DSC-12",
        "Replay determinism",
        f"{want} / {want} sampled recommendations reproduce exactly",
        "-" if got is None else f"{got} / {n}",
        _status(None if got is None else got == n and n is not None and n >= want),
        "[replay determinism](replay-determinism-2025-08-20.md)",
        CMD_REPLAY,
        ["Re-run on every PR in part by `tests/orchestrator/test_audit.py` (a short chain)."],
    )


def _freight(ev: Evidence, seed: int | None = None) -> dict[str, dict[str, dict[str, Any]]]:
    """day -> arm -> freight metrics of the multi-day runs (BL-0 from the BL-1 file); the mean over the seeds,
    or one seed's with ``seed`` (issue #242)."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for r in ev.multiday:
        if seed is None:
            freight, kpis = r.get("freight", {}), r["kpis"]
        else:
            one = next((s for s in r.get("per_seed", []) if s["seed"] == seed), None)
            if one is None:
                continue
            freight, kpis = one["freight"], one["kpis"]
        for arm, m in freight.items():
            out.setdefault(r["day"], {})[arm] = m
        if freight:
            out[r["day"]].setdefault("A2_" + r["arm"], {A2: kpis.get(A2)})
    return out


def _seed_spread(ev: Evidence, key: str) -> str | None:
    """The reduction of ``key`` (DSS against greedy, median over the days) of each seed that has both arms,
    as ``seed 0 x %, seed 1 y %``; None with one seed (issue #242)."""
    seeds = sorted({s["seed"] for r in ev.multiday for s in r.get("per_seed", [])})
    if len(seeds) < 2:
        return None
    parts = []
    for k in seeds:
        fr = _freight(ev, k)
        days = [d for d, a in fr.items() if GREEDY in a and DSS in a]
        lower = _lower(
            _median(v for d in days if (v := fr[d][DSS].get(key)) is not None),
            _median(v for d in days if (v := fr[d][GREEDY].get(key)) is not None),
        )
        parts.append(f"seed {k} {_pct(lower)}")
    return ", ".join(parts)


def _spread_note(ev: Evidence, key: str) -> list[str]:
    spread = _seed_spread(ev, key)
    return [] if spread is None else [f"Reduction against BL-1 by seed (median over the days): {spread}."]


def dsc20_22(ev: Evidence, cfg: Mapping[str, Any]) -> list[Criterion]:
    fr = _freight(ev)
    month = ev.history["through_transit_h"]["month"]["median"] if ev.history else None
    dwell = ev.history["dwell_min"]["month"][DWELL_OP] if ev.history else {}
    days = sorted(d for d, a in fr.items() if GREEDY in a and DSS in a)

    def med(arm: str, key: str) -> float | None:
        return _median(v for d in days if (v := fr[d][arm].get(key)) is not None)

    def same(key: str) -> str:
        n = sum(fr[d][GREEDY].get(key) == fr[d][DSS].get(key) for d in days)
        return (
            f"BL-2 and BL-1 give the same figure on {n} of {len(days)} days; the median over a few days "
            "moves with a single day (the days are in the table below)."
        )

    t1, t2 = med(GREEDY, "transit_median_h"), med(DSS, "transit_median_h")
    p1, p2 = med(GREEDY, "vzm_p90_min"), med(DSS, "vzm_p90_min")
    bl0 = (
        _median(
            r["twin_transit_median_h"] for r in ev.real_days["rows"] if r["twin_transit_median_h"] is not None
        )
        if ev.real_days
        else None
    )
    gap = None if t1 is None or not month else t1 / month - 1
    band = float(cfg["transit_band"])
    a2 = _mean(
        (fr[d]["A2_" + DSS][A2] or 0.0) - (fr[d]["A2_" + GREEDY][A2] or 0.0)
        for d in days
        if fr[d].get("A2_" + DSS, {}).get(A2) is not None
        and fr[d].get("A2_" + GREEDY, {}).get(A2) is not None
    )
    lower_t, lower_p = _lower(t2, t1), _lower(p2, p1)
    ok21 = (
        None
        if lower_t is None or a2 is None
        else (lower_t >= float(cfg["transit_lower_than_greedy"]) and a2 >= -float(cfg["transit_a2_loss_pp"]))
    )
    scope = (
        f"median over {len(days)} real days of each day's median" if days else "no multi-day run with freight"
    )
    return [
        Criterion(
            "DSC-20",
            "Baseline realism: BL-1 median freight through-transit vs history (BL-5)",
            f"within ±{band:.0%} of {_f(month, '.2f')} h; a larger gap is documented as RK-23, "
            "not tuned away",
            f"BL-1 {_f(t1, '.2f')} h ({_pct(gap)}; {scope}); BL-0 over the 27 real days {_f(bl0, '.2f')} h",
            _status(None if gap is None else abs(gap) <= band),
            "[multi-day](multi-day-replay.md), [27 real days](real-days-bl5.md)",
            f"{CMD_MULTIDAY}; {CMD_REAL_DAYS}",
            [
                "A gap outside the band is the twin-realism gap RK-23 (spec §12.4): documented, "
                "not tuned away."
            ],
        ),
        Criterion(
            "DSC-21",
            "Freight through-transit on real days, DSS (BL-2) vs greedy (BL-1)",
            f"median ≥ {cfg['transit_lower_than_greedy']:.0%} lower, A2 not more than "
            f"{cfg['transit_a2_loss_pp']:g} pp lower",
            f"{_pct(lower_t)} lower ({_f(t2, '.2f')} against {_f(t1, '.2f')} h, {scope}); "
            f"A2 {_f(a2, '+.2f')} pp",
            _status(ok21),
            "[multi-day](multi-day-replay.md)",
            CMD_MULTIDAY,
            [same("transit_median_h"), *_spread_note(ev, "transit_median_h")],
        ),
        Criterion(
            "DSC-22",
            "Freight dwell at VZM on real days, DSS vs greedy",
            f"P90 ≥ {cfg['vzm_p90_lower_than_greedy']:.0%} lower "
            f"(history: P90 {_f(dwell.get('p90'), '.0f')} min, "
            f"{_pct(dwell.get('share_over_long'))} of stops over 30 min)",
            f"{_pct(lower_p)} lower ({_f(p2, '.0f')} against {_f(p1, '.0f')} min, {scope})",
            _status(None if lower_p is None else lower_p >= float(cfg["vzm_p90_lower_than_greedy"])),
            "[multi-day](multi-day-replay.md)",
            CMD_MULTIDAY,
            [same("vzm_p90_min"), *_spread_note(ev, "vzm_p90_min")],
        ),
    ]


def dsc23(ev: Evidence, reg: Register) -> Criterion:
    t = reg.value("pred.dsc23")
    if ev.runtime is None:
        return Criterion("DSC-23", "Freight run-time model", "-", "-", PENDING, "-", CMD_RUNTIME)
    m = ev.runtime["metrics"]
    mae_ok = float(m["gain_empirical"]) >= float(t["mae_gain"])
    cov_ok = float(t["coverage_low"]) <= float(m["coverage_model"]) <= float(t["coverage_high"])
    return Criterion(
        "DSC-23",
        f"Freight run-time model on {ev.runtime['test_days']} held-out real days",
        f"P50 MAE ≥ {t['mae_gain']:.0%} better than the empirical per-block median; P10-P90 coverage "
        f"{t['coverage_low']:.0%}-{t['coverage_high']:.0%}",
        f"MAE {_pct(m['gain_empirical'])} better ({_f(m['mae_model_min'], '.2f')} against "
        f"{_f(m['mae_empirical_min'], '.2f')} min); coverage {_pct(m['coverage_model'])}; "
        f"{ev.runtime['runs']} block runs",
        _deviation("DSC-23", mae_ok and cov_ok, rest_ok=cov_ok),
        "[freight run-time model](../dss/freight-runtime-model.md)",
        CMD_RUNTIME,
    )


def dsc24(ev: Evidence, cfg: Mapping[str, Any]) -> Criterion:
    slw = list(cfg["slw_scenarios"])
    have = _paired(ev, slw, A5, (GREEDY, DSS))
    safety = [ev.safety(s, DSS) for s in slw if ev.safety(s, DSS) is not None]
    executed = sum(h + d for h, d in safety)  # type: ignore[misc]
    no_worse = sum((ev.kpi(s, DSS, A5) or 0.0) <= (ev.kpi(s, GREEDY, A5) or 0.0) for s in have)
    lower = _mean(v for s in have if (v := _lower(ev.kpi(s, DSS, A5), ev.kpi(s, GREEDY, A5))) is not None)
    ok = (
        None
        if not have or lower is None
        else (
            executed == 0
            and no_worse >= float(cfg["slw_a5_no_worse_share"]) * len(have)
            and lower >= float(cfg["slw_a5_lower_than_greedy"])
        )
    )
    return Criterion(
        "DSC-24",
        "Crossing logic under single-line working (" + ", ".join(slw) + ")",
        f"0 executed head-on or deadlock; DSS A5 ≤ greedy on {cfg['slw_a5_no_worse_share']:.0%} and ≥ "
        f"{cfg['slw_a5_lower_than_greedy']:.0%} lower on average",
        f"{executed} executed by the DSS; A5 ≤ greedy on {no_worse} / {len(have)}; "
        f"{_pct(lower)} lower on average",
        _status(ok, len(have) == len(slw)),
        "[evaluation](evaluation/)",
        CMD_EVALUATE,
        [
            "One seed per scenario (the scenario's own); the average is of each scenario's reduction."
            + _coverage(have, slw)
        ],
        headline=lower,
        show=lambda x: f"{_pct(x)} lower",
    )


def _from_evaluation(ev: Evidence, cfg: Mapping[str, Any]) -> list[Criterion]:
    """The criteria computed from the evaluation of library v1 alone (their spread over seeds, #220)."""
    return [*dsc01_03(ev, cfg), *dsc04_05(ev, cfg), dsc24(ev, cfg)]


def with_spread(rows: list[Criterion], ev: Evidence, cfg: Mapping[str, Any]) -> list[Criterion]:
    """Each evaluation criterion's value with its range over the seeds (issue #220): the criterion computed on
    every seed's evidence. Unchanged without multi-seed evidence."""
    views = ev.seed_views()
    if not views:
        return rows
    per: dict[str, list[float]] = {}
    no_worse = [0, 0]  # DSC-24: scenario-seeds with the DSS's A5 no worse than greedy's, of those paired
    slw = list(cfg["slw_scenarios"])
    for _, view in views:
        for c in _from_evaluation(view, cfg):
            if c.headline is not None:
                per.setdefault(c.dsc, []).append(c.headline)
        have = _paired(view, slw, A5, (GREEDY, DSS))
        no_worse[0] += sum((view.kpi(s, DSS, A5) or 0.0) <= (view.kpi(s, GREEDY, A5) or 0.0) for s in have)
        no_worse[-1] += len(have)
    seeds = ", ".join(str(k) for k, _ in views)
    for c in rows:
        values = per.get(c.dsc)
        if not values or c.show is None:
            continue
        c.value += f"; over seeds {seeds}: {c.show(min(values))} to {c.show(max(values))}"
        if c.dsc == "DSC-24":
            c.notes = [
                f"{len(views)} seeds per scenario ({seeds}); the A5 figures are means over the seeds. A5 ≤ "
                f"greedy on {no_worse[0]} of {no_worse[-1]} scenario-seeds."
            ]
    return rows


def criteria(ev: Evidence, reg: Register | None = None) -> list[Criterion]:
    reg = reg or load()
    cfg = reg.value("eval.dsc")
    rows = [
        *dsc01_03(ev, cfg),
        *dsc04_05(ev, cfg),
        *dsc06_07(ev, reg),
        dsc08(ev),
        dsc09(ev, reg),
        dsc10(ev, reg),
        dsc11(),
        dsc12(ev, cfg),
        *dsc20_22(ev, cfg),
        dsc23(ev, reg),
        dsc24(ev, cfg),
    ]
    return with_spread(rows, ev, cfg)


# ----------------------------------------------------------------------------------------------- render
def _table(head: Sequence[str], rows: Iterable[Sequence[str]], left: int = 1) -> list[str]:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * left + "---:|" * (len(head) - left)]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return out


def _scenario_rows(ev: Evidence, fam: set[str], slw: set[str]) -> Iterator[list[str]]:
    for sc in sorted(ev.evaluation):
        tags = "/".join(t for t, on in (("disruption", sc in fam), ("SLW", sc in slw)) if on) or "-"
        a5 = [ev.kpi(sc, a, A5) for a in (BL0, GREEDY, DSS)]
        pv = (ev.evaluation[sc].get(DSS) or {}).get("plans_verified") or {}
        safety = ev.safety(sc, DSS)
        orders = ev.orders(sc, DSS)
        yield [
            sc,
            tags,
            *(_f(v, ".0f") for v in a5),
            _pct(_lower(a5[2], a5[1])),
            *(_f(ev.kpi(sc, a, A2)) for a in (GREEDY, DSS)),
            *(_f(ev.kpi(sc, a, C2)) for a in (GREEDY, DSS)),
            _f(ev.kpi(sc, DSS, D1)),
            _f(ev.kpi(sc, DSS, D2)),
            _f(ev.kpi(sc, "BL-3", A5), ".0f"),
            "-" if safety is None else f"{safety[0]} / {safety[1]}",
            "-" if orders is None else f"{orders[0]} / {orders[1]}",
            f"{pv['verified']} / {pv['built']}" if pv else "-",
        ]


def render(ev: Evidence, reg: Register | None = None) -> str:
    reg = reg or load()
    cfg = reg.value("eval.dsc")
    rows = criteria(ev, reg)
    fam, slw = set(cfg["disruption_families"]), set(cfg["slw_scenarios"])
    counts: dict[str, int] = {}
    for c in rows:
        counts[c.status] = counts.get(c.status, 0) + 1
    out = [
        "# M2 demo success criteria over scenario library v1 (spec §12.4; issue #170)",
        "",
        f"Generated by `{COMMAND}` from the committed evidence; each criterion names the command that "
        "produced "
        "its evidence. Targets come from the parameter register (`eval.dsc`, `opt.latency_budget_s`, "
        "`opt.time_to_quality`, `alert.steady_state_budget_per_h`, `runtime.calibration`, `pred.dsc23`).",
        "",
        f"Section: **KTV-PSA**, the full section (REC-02's fallback is not taken). Register "
        f"{reg.version}. Library v1: {len(ev.library)} executable scenarios, {len(ev.evaluation)} evaluated "
        "(BL-0, BL-1, BL-2, BL-3, BL-5).",
        "",
        "Status: " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) + ".",
        "",
        "## Criteria",
        "",
    ]
    out += _table(
        ("DSC", "Criterion", "Target", "Result", "Status", "Evidence", "Command"),
        (
            [c.dsc, c.criterion, c.target, c.value, f"**{c.status}**", c.evidence, f"`{c.command}`"]
            for c in rows
        ),
        left=7,
    )
    out += ["", "### Notes", ""]
    for c in rows:
        out += [f"- **{c.dsc}.** {n}" for n in c.notes]
    out += ["", "## Deviations accepted by the product owner", ""]
    for dsc, d in DEVIATIONS.items():
        out.append(f"- **{dsc}** ({d.parts}). {d.decision} Recorded in {d.record}.")
    out += [f"- **A5 termination penalty kept.** {A5_PENALTY}"]
    out += [
        "",
        "## Library v1 by scenario",
        "",
        "The loop arms plan in the scenario's window (around its first disruption, or its busiest hour); the "
        "KPIs are the day's, D1 and D2 the window's. BL-2 is the DSS (CP-SAT, auto-accept), BL-1 the greedy "
        "loop, BL-3 the DSS with the degraded predictor. Head-on / deadlocks: executed in the ground truth "
        "under the DSS. Orders: the DSS's recommendations accepted / orders issued, which the day's ground "
        "truth runs under. Plans: verified / built options of the DSS. Run on Linux (the forked twin, WSL 2, "
        "6 CPUs), two scenarios at a time, so CP-SAT's 15 s solves shared the CPUs.",
        "",
        "Evaluated on: "
        + "; ".join(f"{day} ({', '.join(ids)})" for day, ids in sorted(ev.dated.items()))
        + ". The disruption families and the single-line-working scenarios were evaluated again after #216 "
        "(ranking, no-change guard, overtaken frozen decisions); the others were not.",
        "",
    ]
    out += _table(
        (
            "Scenario",
            "Family",
            "A5 BL-0",
            "A5 BL-1",
            "A5 BL-2",
            "BL-2 vs BL-1",
            "A2 BL-1",
            "A2 BL-2",
            "C2 BL-1 (h)",
            "C2 BL-2 (h)",
            "D1 (min)",
            "D2 (%)",
            "A5 BL-3",
            "Head-on / deadlocks",
            "Orders",
            "Plans",
        ),
        _scenario_rows(ev, fam, slw),
        left=2,
    )
    out += _gaps(ev, rows)
    out += freshness(ev)
    out += _disruption_handling(ev)
    out += _alert_rows(ev)
    out += _freight_rows(ev)
    pending = [s for s in ev.library if s not in ev.evaluation]
    out += ["", "## Pending evidence", ""]
    if pending:
        out.append(f"- Evaluation not run yet: {', '.join(pending)}.")
    if ev.ttq is not None and (lat := benchmark.pending(ev.ttq["latency"])):
        out.append(f"- Latency not measured yet: {', '.join(lat)}.")
    if not pending and not (ev.ttq is not None and benchmark.pending(ev.ttq["latency"])):
        out.append("- None: every executable scenario of library v1 is evaluated and timed.")
    out.append(
        "- DSC-11 needs an SME panel (not available to the project): the product owner decides between a "
        "panel and an MVP deviation ([DR-0011](../decisions/0011-dsc11-sme-face-validity.md))."
    )
    out += [
        "",
        "## Management view",
        "",
        "The web app's evaluation view reads `web/public/data/evaluation.json`: every scenario evaluated "
        "here, "
        "merged by `python -m raildss_orchestrator evaluate --merge web/public/data/evaluation.json`.",
    ]
    return "\n".join(out) + "\n"


def freshness(ev: Evidence) -> list[str]:
    """The planner each scenario was evaluated with (issue #220), and the scenarios evaluated with an older
    one than the latest evaluation's. Empty when no evidence records its planner (before #220)."""
    recorded = {sc: (str(c), day) for sc, (c, day) in ev.planners.items() if c is not None}
    if not recorded:
        return []
    latest_day = max(day for _, day in recorded.values())
    latest = sorted({c for c, day in recorded.values() if day == latest_day})
    newest = latest[0] if len(latest) == 1 else None
    by: dict[str, list[str]] = {}
    for sc, (commit, _) in sorted(ev.planners.items()):
        by.setdefault(commit or "not recorded", []).append(sc)
    out = ["", "## Evidence freshness", ""]
    out.append(
        "The planner commit of each scenario's evaluation (the last commit of `src` and `config` it ran "
        "with): " + "; ".join(f"`{c}` ({', '.join(ids)})" for c, ids in by.items()) + "."
    )
    if newest is None:
        out.append(f"- The latest evaluations ({latest_day}) ran on different planners: {', '.join(latest)}.")
    else:
        older = [sc for sc, (commit, _) in sorted(ev.planners.items()) if commit != newest]
        out.append(
            f"- Evaluated with an older planner than the latest evaluation's (`{newest}`, {latest_day}): "
            + (", ".join(older) if older else "none")
            + "."
        )
    return out


def _gaps(ev: Evidence, rows: Sequence[Criterion]) -> list[str]:
    """The criteria not met, and what the evaluation shows about the DSS arm (issue #170)."""
    missed = [c.dsc for c in rows if c.status.startswith(NOT_MET)]
    out = ["", "## Gaps", ""]
    out.append(f"- Not met: {', '.join(missed) if missed else 'none'}.")
    no_loop = [s for s in sorted(ev.evaluation) if not set(LOOP_ARMS) & set(ev.evaluation[s])]
    if no_loop:
        out.append(
            f"- Evaluated without a loop arm (BL-0 and BL-5 only; the decision loop does not handle their "
            f"disruption type yet): {', '.join(no_loop)}."
        )
    paired = [
        s
        for s in sorted(ev.evaluation)
        if ev.kpi(s, GREEDY, A5) is not None and ev.kpi(s, DSS, A5) is not None
    ]
    if paired:
        same = [s for s in paired if ev.kpi(s, DSS, A5) == ev.kpi(s, GREEDY, A5)]
        worse = {
            a: [s for s in paired if (ev.kpi(s, a, A5) or 0.0) > (ev.kpi(s, BL0, A5) or 0.0)]
            for a in (GREEDY, DSS)
        }
        verified = {}
        for a in (GREEDY, DSS):
            pv = [(ev.evaluation[s].get(a) or {}).get("plans_verified") or {} for s in paired]
            verified[a] = (sum(x.get("verified", 0) for x in pv), sum(x.get("built", 0) for x in pv))
        out += [
            f"- The DSS (BL-2) ends with exactly the greedy loop's A5 (BL-1) on {len(same)} of {len(paired)} "
            f"scenarios ({', '.join(same) or 'none'}).",
            f"- Worse than no decision support (A5 above BL-0): BL-1 on {len(worse[GREEDY])}, BL-2 on "
            f"{len(worse[DSS])} of {len(paired)} scenarios.",
            f"- Options verified (G0-G3) of those built: BL-1 {verified[GREEDY][0]} / {verified[GREEDY][1]}, "
            f"BL-2 {verified[DSS][0]} / {verified[DSS][1]}.",
        ]
    out += [f"- {line}" for line in DIAGNOSIS]
    return out


DIAGNOSIS = (
    "Found in #170 (SCN-07, cycle by cycle) and changed in #216: options were ranked by the passenger delay "
    "alone, so greedy's option came before CP-SAT's; they are now ranked by the window's priority-weighted "
    "delay (A5's weights). An option is released only if it beats doing nothing (the no-change guard, "
    "`opt.release_min_gain_min`). A frozen decision that every plan of a cycle changes (VER-FRZ-01: the "
    "world has overtaken it) is no longer frozen from the next cycle and its order is withdrawn; a train "
    "with a frozen departure is not offered for short-termination. The verifier rule is unchanged.",
    "What remains (traced on SCN-07 after #216): CP-SAT's option is released in most cycles and its G3 "
    "gain in the window is large (tens to hundreds of weighted delay-minutes), but the day's A5 moves "
    "little: only the orders of the decisions released reach the ground truth (holds of the trains of each "
    "conflict), not the whole plan, and the twin dispatches everything else first come first served; the "
    "loop arms therefore end close to BL-0 and often equal to each other. Carrying the plan's other "
    "decisions as orders, and judging options over the day rather than a 2 h window, are the next steps.",
)
DISRUPTION_155 = (
    "SCN-02",
    "SCN-03",
    "SCN-06",
    "SCN-07",
)  # the scenarios of #155 (TSR, loop, late train, block)


def _disruption_handling(ev: Evidence) -> list[str]:
    have = [s for s in DISRUPTION_155 if s in ev.evaluation]
    if not have:
        return []
    out = [
        "",
        "## Disruption handling (#155: SCN-02, SCN-03, SCN-06, SCN-07)",
        "",
        "The disruption families #155 built the greedy plan, CP-SAT and IR support for: KPIs of the DSS "
        "against "
        "BL-0 and BL-1, and how many of its options passed G0-G3.",
        "",
    ]
    rows = []
    for s in have:
        a5 = [ev.kpi(s, a, A5) for a in (BL0, GREEDY, DSS)]
        a2 = [ev.kpi(s, a, A2) for a in (BL0, GREEDY, DSS)]
        pv = (ev.evaluation[s].get(DSS) or {}).get("plans_verified") or {}
        rows.append(
            [
                f"{s}: {ev.titles.get(s, '')}",
                *(_f(v, ".0f") for v in a5),
                _pct(_lower(a5[2], a5[0])),
                _pct(_lower(a5[2], a5[1])),
                *(_f(v) for v in a2),
                f"{pv['verified']} / {pv['built']}" if pv else "-",
            ]
        )
    return out + _table(
        (
            "Scenario",
            "A5 BL-0",
            "A5 BL-1",
            "A5 BL-2",
            "vs BL-0",
            "vs BL-1",
            "A2 BL-0",
            "A2 BL-1",
            "A2 BL-2",
            "Verified",
        ),
        rows,
    )


def _alert_rows(ev: Evidence) -> list[str]:
    if not ev.alerts:
        return []
    tuned = {sc for d in ev.alerts for sc in d.get("tuned_on", [])}
    out = ["", "## Alert load by nominal day (DSC-09)", ""]
    rows = []
    for d in ev.alerts:
        for sc, k in d["scenarios"].items():
            raw = k.get("raw") or {}
            rows.append(
                [
                    sc,
                    "tuned on" if sc in tuned else "not tuned on",
                    _f(k.get(H1), ".2f"),
                    str(k.get(H2)),
                    _f(raw.get(H1), ".2f"),
                    str(raw.get(H2, "-")),
                ]
            )
    return out + _table(
        ("Scenario", "Alert manager", "H1 managed", "H2 managed", "H1 raw", "H2 raw"), rows, left=2
    )


def _freight_rows(ev: Evidence) -> list[str]:
    fr = _freight(ev)
    days = sorted(d for d, a in fr.items() if GREEDY in a or DSS in a)
    if not days:
        return []
    out = ["", "## Real days: freight (DSC-20, DSC-21, DSC-22)", ""]
    rows = []
    for d in days:
        a = fr[d]
        rows.append(
            [
                d,
                *(_f(a.get(arm, {}).get("transit_median_h"), ".2f") for arm in (BL0, GREEDY, DSS)),
                *(_f(a.get(arm, {}).get("vzm_p90_min"), ".0f") for arm in (BL0, GREEDY, DSS)),
                *(_f(a.get("A2_" + arm, {}).get(A2)) for arm in (GREEDY, DSS)),
            ]
        )
    return out + _table(
        (
            "Day",
            "Transit BL-0 (h)",
            "BL-1",
            "BL-2",
            "VZM P90 BL-0 (min)",
            "BL-1",
            "BL-2",
            "A2 BL-1",
            "A2 BL-2",
        ),
        rows,
    )


def write(path: Path = REPORT, register: Register | None = None) -> str:
    text = render(Evidence.load(), register)
    path.write_text(text, encoding="utf-8", newline="\n")
    return text
