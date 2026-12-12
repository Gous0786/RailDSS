"""The M3 success criteria over scenario library v1 (spec §12.5; issue #245): ``docs/kpi/dsc-m3.md``.

The successor of the M2 report (:mod:`raildss_orchestrator.dsc`), from the same committed evidence plus M3's:

* **carried from M2** (the DSS-against-greedy benefit): DSC-01, 02, 04, 21, 22, 24, from the evaluation of
  library v1 under ``eval.dsc_m3.seeds`` seeds (mean over seeds, with its range) and the multi-day replay;
* **deviations to close**: DSC-06 (latency; M2's accepted deviation does not carry) and DSC-11 (an SME
  panel, or the product owner's decision in DR-0011);
* **brought into M3**: DSC-13 (passenger prediction, #231), DSC-16 (P(conflict) precision, #232, pooled over
  the evaluation's conflicts), DSC-19 (Monte Carlo G3, #233/#244);
* **M3 floor and mechanism criteria** M3-SC-1..5: no worse than doing nothing, the plan reaches the ground
  truth, greedy plans verify, evaluation robustness, no regression.

Targets are in the register (``eval.dsc``, ``eval.dsc_m3`` and the keys each criterion names).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from raildss_etl.mapping import REPO
from raildss_params import Register, load

from . import benchmark, dsc
from .attribution import spearman
from .dsc import (
    A5,
    BL0,
    DSS,
    GREEDY,
    MET,
    NOT_MET,
    NOT_RUN,
    PENDING,
    Criterion,
    Evidence,
    _f,
    _pct,
    _status,
)

REPORT = REPO / "docs" / "kpi" / "dsc-m3.md"
PASSENGER_JSON = REPO / "docs" / "dss" / "passenger-prediction.json"
MC_DIR = REPO / "docs" / "kpi" / "mc-g3"
ATTRIBUTION_DIR = dsc.EVAL_DIR / "attribution"
DEMO_MD = REPO / "docs" / "kpi" / "replay-ktv-psa-2025-08-20.md"
DETERMINISM_JSON = REPO / "docs" / "kpi" / "evaluation-determinism.json"
DR_0011 = REPO / "docs" / "decisions" / "0011-dsc11-sme-face-validity.md"
COMMAND = "python -m raildss_orchestrator dsc-report --m3 --write"
CMD_EVALUATE = (
    "python -m raildss_orchestrator evaluate SCN-.. --seeds 1 --attribution --arm BL-0 --arm BL-1 --arm BL-2 "
    "--arm BL-5; the decisive ones also --first-seed 1 --seeds 1 (the M3 budget)"
)
CMD_MC = "MC_TIER=all: the DSS loop on each disruption family (docs/verifier/mc-g3.md)"
CMD_PASSENGER = "python -m raildss_dss passenger-model --write"
CMD_DEMO = "python -m raildss_orchestrator replay --date 2025-08-20 --from-h 8 --to-h 10"
CMD_DETERMINISM = (
    "python -m raildss_orchestrator evaluate SCN-07 --seeds 1 --out-dir RERUN; "
    "python -m raildss_orchestrator eval-determinism RERUN --write"
)
DEMO_A5 = re.compile(r"\| A5_weighted_delay_train_min \| (?P<dss>[\d.]+) \| (?P<bl0>[\d.]+) \|")
ACCEPTED = re.compile(r"\| Status \| \*\*Accepted")
LOOP_ARMS = (GREEDY, DSS)
ALL_ARMS = ("BL-0", "BL-1", "BL-2", "BL-3", "BL-5")
SEED_DEVIATION = (
    "Seeds: the spec asks for at least 5 per scenario and every arm. M3 is a prototype, and the user cut the "
    "evaluation budget (2026-12-11, issue #245): 2 seeds where the M3 criteria are decided (the 11 "
    "disruption families, the single-line-working scenarios, SCN-11), 1 seed elsewhere, BL-3 (the degraded "
    "predictor) not evaluated, and the gain attribution (M3-SC-2) on seed 0 of the decisive scenarios only "
    "(`eval.dsc_m3`). The ranges over seeds are therefore over 2 seeds at most. This is a recorded deviation "
    "from §12.5, not the target."
)
SHOW_IDS = 5  # scenarios named in a cell before "and N more"
SPECIAL = "SCN-11"  # the inserted special train: evaluated under every arm (M3-SC-4)


@dataclass
class M3Evidence:
    """The M2 report's evidence and M3's own."""

    base: Evidence
    passenger: dict[str, Any] | None = None
    mc: list[dict[str, Any]] = field(default_factory=list)  # Monte Carlo G3 runs, one per scenario
    attribution: dict[str, dict[str, Any]] = field(default_factory=dict)  # scenario -> seed -> arm -> record
    demo: str | None = None
    determinism: dict[str, Any] | None = None
    dr0011: str | None = None

    @classmethod
    def load(cls) -> M3Evidence:
        def doc(path: Path) -> Any:
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

        return cls(
            base=Evidence.load(),
            passenger=doc(PASSENGER_JSON),
            mc=[json.loads(p.read_text(encoding="utf-8")) for p in sorted(MC_DIR.glob("SCN-*.json"))],
            attribution={p.stem: doc(p) for p in sorted(ATTRIBUTION_DIR.glob("SCN-*.json"))},
            demo=DEMO_MD.read_text(encoding="utf-8") if DEMO_MD.exists() else None,
            determinism=doc(DETERMINISM_JSON),
            dr0011=DR_0011.read_text(encoding="utf-8") if DR_0011.exists() else None,
        )


def _by(rows: Sequence[Criterion]) -> dict[str, Criterion]:
    return {c.dsc: c for c in rows}


# ----------------------------------------------------------------------------- carried and deviations
def carried(ev: M3Evidence, reg: Register) -> list[Criterion]:
    """DSC-01, 02, 04, 21, 22, 24: the M2 criteria with their spread over seeds."""
    rows = _by(dsc.criteria(ev.base, reg))
    return [rows[k] for k in ("DSC-01", "DSC-02", "DSC-04", "DSC-21", "DSC-22", "DSC-24")]


def dsc06(ev: M3Evidence, reg: Register) -> Criterion:
    """Latency: M2's accepted deviation (Tier 1, disruption first plan) does not carry into M3."""
    c = _by(dsc.dsc06_07(ev.base, reg))["DSC-06"]
    if c.status == dsc.PARTLY:
        c.status = NOT_MET
        c.notes = [
            *c.notes,
            "M2 accepted the Tier 1 and disruption misses as a deviation; M3 has to close it.",
        ]
    return c


def dsc11(ev: M3Evidence) -> Criterion:
    c = dsc.dsc11()
    if ev.dr0011 is not None and ACCEPTED.search(ev.dr0011):
        c.value = "no SME panel; recorded as an MVP deviation by the product owner (DR-0011 accepted)"
        c.status = dsc.PARTLY
    return c


# --------------------------------------------------------------------------------- brought into M3
def dsc13(ev: M3Evidence) -> Criterion:
    p = ev.passenger
    if p is None:
        return Criterion("DSC-13", "Passenger prediction", "-", "-", PENDING, "-", CMD_PASSENGER)
    d = p["dsc13"]
    h: dict[str, Any] = next((x for x in p["horizons"] if x["horizon_min"] == d["horizon_min"]), {})
    return Criterion(
        "DSC-13",
        "Passenger prediction on the twin's stochastic running, held-out days (synthetic: REC-15)",
        "90 % interval coverage in [88 %, 92 %]; MAE at 30 min below persistence",
        f"coverage {_pct(h.get('coverage_90'))}; MAE {_f(h.get('mae_model_min'), '.2f')} against "
        f"persistence {_f(h.get('mae_persistence_min'), '.2f')} min at {d['horizon_min']:g} min "
        f"({p['test_trajectories']} test trajectories)",
        _status(bool(d["met"])),
        "[passenger prediction](../dss/passenger-prediction.md)",
        CMD_PASSENGER,
        [
            "There are no passenger actuals (FV-03, C-14): measured on the twin's stochastic passenger "
            "running, so the result is synthetic and partly circular (REC-15)."
        ],
    )


def dsc16(ev: M3Evidence, reg: Register, cfg: Mapping[str, Any]) -> Criterion:
    """Precision of the P(conflict) alerts, pooled over every evaluated DSS row's conflicts (#232)."""
    threshold = float(reg.value("cd.p_conflict_threshold"))
    pairs = [
        (float(p), bool(o))
        for s in ev.base.library
        for p, o in (ev.base.evaluation.get(s, {}).get(DSS, {}).get("d16_tracks") or [])
    ]
    alerted = [o for p, o in pairs if p >= threshold]
    occurred = [p for p, o in pairs if o]
    precision = sum(alerted) / len(alerted) if alerted else None
    recall = sum(p >= threshold for p in occurred) / len(occurred) if occurred else None
    want = float(cfg["dsc16_precision"])
    return Criterion(
        "DSC-16",
        "Probabilistic conflict alerts: precision against the conflicts that occur (DSS)",
        f"precision ≥ {want:.0%} at the alert threshold (cd.p_conflict_threshold {threshold:g})",
        f"{_pct(precision)} ({len(alerted)} alerted of {len(pairs)} conflicts resolved or occurred); "
        f"recall {_pct(recall)}",
        _status(None if precision is None else precision >= want),
        "[evaluation](evaluation/), [P(conflict)](../dss/p-conflict.md)",
        CMD_EVALUATE,
        ["Pooled over every scenario and seed of the evaluation (each conflict's highest P(conflict))."],
    )


def dsc19(ev: M3Evidence, reg: Register) -> Criterion:
    """Monte Carlo G3 on the disruption plans (#233): first plan with it P95 within the disruption budget,
    and P(hard violation) 0 on every released option."""
    budget = float(reg.value("opt.latency_budget_s")["disruption"])
    if not ev.mc:
        return Criterion("DSC-19", "Monte Carlo G3", "-", "-", PENDING, "-", CMD_MC)
    first = [
        float(c["first_released_s"])
        for d in ev.mc
        for c in d["cycles"]
        if c["disruption"] and c["first_released_s"] is not None
    ]
    released = [
        x["mc"]
        for d in ev.mc
        for c in d["cycles"]
        for x in c["candidates"]
        if x["mc"] and x["name"] in c["released"]
    ]
    hard = max((float(m["p_hard"]) for m in released), default=None)
    p95 = benchmark.p95(first)
    ok = None if p95 is None or hard is None else p95 <= budget and hard == 0.0
    return Criterion(
        "DSC-19",
        "Disruption plans verified with Monte Carlo G3 (N replays per option)",
        f"first plan ≤ {budget:g} s P95; P(hard violation) = 0 on every released plan",
        f"first plan P95 {_f(p95)} s over {len(first)} disruption cycles; {len(released)} options released "
        f"with Monte Carlo, max P(hard) {_f(hard, '.2f')}",
        _status(ok),
        "[Monte Carlo G3](../verifier/mc-g3.md), [runs](mc-g3/)",
        CMD_MC,
        ["N = 50 replays of a 2 h horizon in 6.4 s on 6 cores (WSL 2), against ≤ 10 s on 8 (FR-TWIN-16)."],
    )


# ------------------------------------------------------------------------------- M3 floor criteria
def sc1(ev: M3Evidence, cfg: Mapping[str, Any]) -> Criterion:
    fam = list(cfg["disruption_families"])
    have = dsc._paired(ev.base, fam, A5, (BL0, DSS))
    worse = [s for s in have if (ev.base.kpi(s, DSS, A5) or 0.0) > (ev.base.kpi(s, BL0, A5) or 0.0)]
    m = DEMO_A5.search(ev.demo or "")
    demo = (float(m["dss"]), float(m["bl0"])) if m else None
    ok = None if not have or demo is None else not worse and demo[0] <= demo[1]
    return Criterion(
        "M3-SC-1",
        "No worse than doing nothing: A5 of BL-2 against BL-0",
        "≤ BL-0 on every disruption family (mean over seeds) and on the 2025-08-20 demo replay (08-10 h)",
        f"above BL-0 on {len(worse)} of {len(have)} families"
        + (f" ({', '.join(worse)})" if worse else "")
        + (f"; demo replay {demo[0]:,.0f} against {demo[1]:,.0f}" if demo else "; demo replay not run"),
        _status(ok, len(have) == len(fam)),
        "[evaluation](evaluation/), [demo replay](replay-ktv-psa-2025-08-20.md)",
        f"{CMD_EVALUATE}; {CMD_DEMO}",
        [dsc._coverage(have, fam).strip()] if len(have) < len(fam) else [],
    )


def _gain_pairs(ev: M3Evidence, key: str) -> list[tuple[float, float]]:
    """(predicted, realised) of every attributed cycle that accepted an option, every scenario, seed and
    loop arm; ``key`` is the window's (``predicted_min``) or the settle horizon's prediction."""
    out = []
    for seeds in ev.attribution.values():
        for arms in (seeds or {}).values():
            for rec in arms.values():
                for r in rec["rows"]:
                    if r["candidate"] and r.get(key) is not None:
                        out.append((float(r[key]), float(r["realised_min"])))
    return out


def sc2(ev: M3Evidence, m3: Mapping[str, Any]) -> Criterion:
    loop = [
        s for s in sorted(ev.base.evaluation) if all(ev.base.kpi(s, a, A5) is not None for a in LOOP_ARMS)
    ]
    differ = [
        s for s in loop if abs((ev.base.kpi(s, DSS, A5) or 0.0) - (ev.base.kpi(s, GREEDY, A5) or 0.0)) > 0
    ]
    settled, window = _gain_pairs(ev, "predicted_settled_min"), _gain_pairs(ev, "predicted_min")
    rho = spearman([p for p, _ in settled], [r for _, r in settled]) if settled else None
    rho_w = spearman([p for p, _ in window], [r for _, r in window]) if window else None
    want_n, want_rho = int(m3["sc2_differ"]), float(m3["sc2_spearman"])
    ok = None if rho is None else len(differ) >= want_n and rho >= want_rho and (rho_w is None or rho > rho_w)
    return Criterion(
        "M3-SC-2",
        "The plan reaches the ground truth: BL-2 and BL-1 differ; realised gain tracks the predicted",
        f"A5 of BL-2 ≠ BL-1 on ≥ {want_n} of the loop scenarios; Spearman (G3-predicted, realised) ≥ "
        f"{want_rho:g} and above the 2 h window judgement's",
        f"differ on {len(differ)} of {len(loop)}; Spearman {_f(rho, '.2f')} on the settle horizon "
        f"({len(settled)} cycles), {_f(rho_w, '.2f')} on the 2 h window",
        _status(ok),
        "[evaluation](evaluation/), [attribution](evaluation/attribution/)",
        CMD_EVALUATE,
        ["Pooled over every attributed cycle that accepted an option (scenarios, seeds, loop arms)."],
    )


def sc3(ev: M3Evidence, m3: Mapping[str, Any]) -> Criterion:
    pvs = [
        pv
        for arms in ev.base.evaluation.values()
        for a in LOOP_ARMS
        if (pv := (arms.get(a) or {}).get("plans_verified")) and "greedy_cycles" in pv
    ]
    cycles = sum(int(p["greedy_cycles"]) for p in pvs)
    ok_n = sum(int(p["greedy_verified"]) for p in pvs)
    share = ok_n / cycles if cycles else None
    want = float(m3["sc3_greedy_verified"])
    return Criterion(
        "M3-SC-3",
        "Greedy plans verify: share of cycles whose greedy plan passes G0-G3 (BL-1 and BL-2)",
        f"≥ {want:.0%}",
        f"{_pct(share)} ({ok_n} of {cycles} cycles)",
        _status(None if share is None else share >= want),
        "[evaluation](evaluation/)",
        CMD_EVALUATE,
    )


def planned_seeds(sc: str, arm: str, cfg: Mapping[str, Any], m3: Mapping[str, Any]) -> int:
    """The seeds the M3 evaluation budget gives a scenario's arm (the user's decision on #245,
    :data:`SEED_DEVIATION`): ``seeds_decided`` where the M3 criteria are decided (the disruption families,
    the single-line-working scenarios and SCN-11), ``seeds_other`` elsewhere, BL-3 ``seeds_bl3`` (0: not
    evaluated)."""
    if arm == "BL-3":
        return int(m3["seeds_bl3"])
    decided = {*cfg["disruption_families"], *cfg["slw_scenarios"], SPECIAL}
    return int(m3["seeds_decided"]) if sc in decided else int(m3["seeds_other"])


def sc4(ev: M3Evidence, cfg: Mapping[str, Any], m3: Mapping[str, Any]) -> Criterion:
    want = int(m3["seeds"])
    rows = [
        (s, r)
        for s, arms in ev.base.evaluation.items()
        if s in ev.base.library
        for r in arms.values()
        if r["arm"] != "BL-5"  # the freight log: no seeds
    ]
    seeds = [int(r.get("seeds", 1)) for _, r in rows]
    short = sorted({s for s, r in rows if int(r.get("seeds", 1)) < want})
    under = sorted({s for s, r in rows if int(r.get("seeds", 1)) < planned_seeds(s, r["arm"], cfg, m3)})
    commits = sorted({str(c) for c, _ in ev.base.planners.values()})
    special = sorted(ev.base.evaluation.get(SPECIAL, {}))
    det = ev.determinism
    same = det is not None and all(a["equal"] for a in det["arms"].values())
    parts = [
        f"{min(seeds, default=0)}-{max(seeds, default=0)} seeds per row"
        + (f"; under the M3 budget: {_some(under)}" if under else "; the M3 budget met"),
        f"planner {', '.join(commits) or '-'}",
        f"{SPECIAL} under {', '.join(special) or 'no arm'}",
        "determinism "
        + (
            f"{det['scenario']} seed {det['seed']}: {'reproduced' if same else 'differs'}"
            if det
            else "not checked"
        ),
    ]
    budget_arms = {a for a in ALL_ARMS if planned_seeds(SPECIAL, a, cfg, m3) > 0 or a == "BL-5"}
    every_arm = set(ALL_ARMS) <= set(special)
    rest = len(commits) == 1 and budget_arms <= set(special) and same
    if not seeds or det is None:
        status = PENDING
    elif not short and rest and every_arm:
        status = MET
    elif not under and rest:
        status = dsc.PARTLY  # the seeds of the M3 budget, a recorded deviation from the spec's
    else:
        status = NOT_MET
    return Criterion(
        "M3-SC-4",
        "Evaluation robustness: seeds, determinism, freshness",
        f"≥ {want} seeds per scenario; a scenario and seed reproduce every arm's KPIs; one planner for "
        f"every scenario; {SPECIAL} under every arm",
        "; ".join(parts),
        status,
        "[evaluation](evaluation/), [determinism](evaluation-determinism.json)",
        f"{CMD_EVALUATE}; {CMD_DETERMINISM}",
        [SEED_DEVIATION] if short else [],
    )


def sc5(ev: M3Evidence, reg: Register) -> Criterion:
    rows = _by(dsc.criteria(ev.base, reg))
    keep = ("DSC-03", "DSC-05", "DSC-07", "DSC-08", "DSC-09", "DSC-12", "DSC-20")
    status = {k: rows[k].status for k in keep}
    missed = [k for k, s in status.items() if not s.startswith(MET)]
    pending = [k for k, s in status.items() if s in (PENDING, NOT_RUN)]
    return Criterion(
        "M3-SC-5",
        "No regression: DSC-03, 05, 07, 08, 09, 12, 20 stay met",
        "every one met",
        "; ".join(f"{k} {s}" for k, s in status.items()),
        PENDING if pending else _status(not missed),
        "[the M2 criteria](#the-m2-criteria-m3-sc-5)",
        dsc.COMMAND,
    )


def criteria(ev: M3Evidence, reg: Register | None = None) -> list[Criterion]:
    reg = reg or load()
    cfg, m3 = reg.value("eval.dsc"), reg.value("eval.dsc_m3")
    return [
        *carried(ev, reg),
        dsc06(ev, reg),
        dsc11(ev),
        dsc13(ev),
        dsc16(ev, reg, m3),
        dsc19(ev, reg),
        sc1(ev, cfg),
        sc2(ev, m3),
        sc3(ev, m3),
        sc4(ev, cfg, m3),
        sc5(ev, reg),
    ]


# --------------------------------------------------------------------------------------------- render
def _seed_range(ev: M3Evidence) -> str:
    n = [int(r.get("seeds", 1)) for arms in ev.base.evaluation.values() for r in arms.values()]
    lo, hi = min(n, default=0), max(n, default=0)
    return f"{lo}" if lo == hi else f"{lo}-{hi}"


def _arms(ev: M3Evidence) -> list[str]:
    return sorted({a for arms in ev.base.evaluation.values() for a in arms})


def _some(ids: Sequence[str]) -> str:
    shown = ", ".join(ids[:SHOW_IDS])
    return shown + (f" and {len(ids) - SHOW_IDS} more" if len(ids) > SHOW_IDS else "")


HEAD = ("ID", "Criterion", "Target", "Result", "Status", "Evidence", "Command")
M2_HEAD = HEAD[: HEAD.index("Status") + 1]
GROUPS = (
    (
        "Carried from M2: the DSS-against-greedy benefit",
        ("DSC-01", "DSC-02", "DSC-04", "DSC-21", "DSC-22", "DSC-24"),
    ),
    ("Carried from M2: deviations to close", ("DSC-06", "DSC-11")),
    ("Brought into M3", ("DSC-13", "DSC-16", "DSC-19")),
    ("M3 floor and mechanism criteria", ("M3-SC-1", "M3-SC-2", "M3-SC-3", "M3-SC-4", "M3-SC-5")),
)


def render(ev: M3Evidence, reg: Register | None = None) -> str:
    reg = reg or load()
    rows = criteria(ev, reg)
    by = _by(rows)
    counts: dict[str, int] = {}
    for c in rows:
        counts[c.status] = counts.get(c.status, 0) + 1
    m3 = reg.value("eval.dsc_m3")
    out = [
        "# M3 success criteria over scenario library v1 (spec §12.5; issue #245)",
        "",
        f"Generated by `{COMMAND}` from the committed evidence; each criterion names the command that "
        "produced its evidence. Targets come from the parameter register (`eval.dsc`, `eval.dsc_m3` and "
        "the keys each criterion names).",
        "",
        f"Section: **KTV-PSA**, the full section. Register {reg.version}. Library v1: "
        f"{len(ev.base.library)} executable scenarios, {len(ev.base.evaluation)} evaluated "
        f"({', '.join(_arms(ev))}), {_seed_range(ev)} seeds per scenario (target {m3['seeds']}) with "
        "the deterministic CP-SAT setting (#220); values are means over the seeds, with their range where "
        "there are several.",
        "",
        "Status: " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) + ".",
    ]
    for title, ids in GROUPS:
        out += ["", f"## {title}", ""]
        out += dsc._table(
            HEAD,
            (
                [x.dsc, x.criterion, x.target, x.value, f"**{x.status}**", x.evidence, f"`{x.command}`"]
                for k in ids
                if (x := by.get(k)) is not None
            ),
            left=len(HEAD),
        )
        notes = [f"- **{k}.** {n}" for k in ids if k in by for n in by[k].notes if n]
        if notes:
            out += ["", *notes]
    out += ["", "## Deviations", "", f"- **M3-SC-4.** {SEED_DEVIATION}"]
    out += ["", "## The M2 criteria (M3-SC-5)", ""]
    out += dsc._table(
        M2_HEAD,
        ([c.dsc, c.criterion, c.target, c.value, f"**{c.status}**"] for c in dsc.criteria(ev.base, reg)),
        left=len(M2_HEAD),
    )
    out += dsc.freshness(ev.base)
    return "\n".join(out) + "\n"


def write(path: Path = REPORT, register: Register | None = None) -> str:
    text = render(M3Evidence.load(), register)
    path.write_text(text, encoding="utf-8", newline="\n")
    return text
