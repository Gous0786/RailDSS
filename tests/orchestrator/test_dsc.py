"""The M2 demo success criteria report (issue #170): each criterion from its evidence, against its target."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from raildss_orchestrator import dsc, evaluate
from raildss_orchestrator.alert_load import HOLD_OUT, NOMINAL
from raildss_params import Register, load
from raildss_twin import run, scenario


@pytest.fixture(scope="module")
def reg() -> Register:
    return load()


def _row(sc: str, arm: str, notes: str = "", **kpis: float) -> dict[str, Any]:
    names = {
        "a5": dsc.A5,
        "a2": dsc.A2,
        "c2": dsc.C2,
        "d1": dsc.D1,
        "d2": dsc.D2,
    }
    return {"scenario": sc, "arm": arm, "kpis": {names[k]: v for k, v in kpis.items()}, "notes": notes}


def _evidence(rows: list[dict[str, Any]], **kw: Any) -> dsc.Evidence:
    evaluation: dict[str, dict[str, dict[str, Any]]] = {}
    for r in rows:
        evaluation.setdefault(r["scenario"], {})[r["arm"]] = r
    base: dict[str, Any] = {
        "evaluation": evaluation,
        "titles": {},
        "ttq": None,
        "alerts": [],
        "calibration": None,
        "determinism": None,
        "multiday": [],
        "real_days": None,
        "history": None,
        "runtime": None,
        "library": sorted(evaluation),
        "mutants": 1,
        "rules": 1,
    }
    return dsc.Evidence(**(base | kw))


def _by(rows: list[dsc.Criterion]) -> dict[str, dsc.Criterion]:
    return {c.dsc: c for c in rows}


def test_dsc01_compares_the_mean_a5_of_each_arm_over_the_families(reg: Register) -> None:
    cfg = reg.value("eval.dsc")
    rows = []
    for sc in cfg["disruption_families"]:
        rows += [_row(sc, "BL-0", a5=1000.0), _row(sc, "BL-1", a5=800.0), _row(sc, "BL-2", a5=600.0)]
    got = _by(dsc.dsc01_03(_evidence(rows), cfg))["DSC-01"]
    assert got.status == dsc.MET  # 25 % below greedy, 40 % below BL-0
    assert "25.0% lower than BL-1" in got.value and "40.0% lower than BL-0" in got.value
    rows[-1] = _row(cfg["disruption_families"][-1], "BL-2", a5=1600.0)  # one family much worse
    assert _by(dsc.dsc01_03(_evidence(rows), cfg))["DSC-01"].status == dsc.NOT_MET


def test_a_criterion_over_part_of_the_families_says_so(reg: Register) -> None:
    cfg = reg.value("eval.dsc")
    sc = cfg["disruption_families"][0]
    rows = [
        _row(sc, "BL-0", a5=10.0, a2=70.0),
        _row(sc, "BL-1", a5=10.0, a2=70.0),
        _row(sc, "BL-2", a5=5.0, a2=80.0),
    ]
    got = _by(dsc.dsc01_03(_evidence(rows), cfg))
    assert got["DSC-01"].status == "met so far" and "Not evaluated yet" in got["DSC-01"].notes[0]
    assert got["DSC-02"].status == "met so far" and "+10.00 pp" in got["DSC-02"].value


def test_dsc24_needs_no_executed_violation_and_the_dss_no_worse_everywhere(reg: Register) -> None:
    cfg = reg.value("eval.dsc")
    clean = "executed 0 head-on, 0 deadlocks."
    rows = []
    for sc in cfg["slw_scenarios"]:
        rows += [_row(sc, "BL-1", clean, a5=100.0), _row(sc, "BL-2", clean, a5=70.0)]
    assert dsc.dsc24(_evidence(rows), cfg).status == dsc.MET
    sc = cfg["slw_scenarios"][0]
    head_on = [*rows[:1], _row(sc, "BL-2", "executed 1 head-on, 0 deadlocks.", a5=70.0), *rows[2:]]
    assert dsc.dsc24(_evidence(head_on), cfg).status == dsc.NOT_MET
    worse = [*rows[:1], _row(sc, "BL-2", clean, a5=101.0), *rows[2:]]
    assert dsc.dsc24(_evidence(worse), cfg).status == dsc.NOT_MET


def test_dsc09_reports_the_tuned_and_the_other_nominal_days_apart(reg: Register) -> None:
    def k(h1: float, floods: int = 0) -> dict[str, Any]:
        return {dsc.H1: h1, dsc.H2: floods}

    alerts: list[dict[str, Any]] = [
        {"tuned_on": ["SCN-01", "SCN-22"], "scenarios": {"SCN-01": k(5.0), "SCN-22": k(4.0)}},
        {"tuned_on": ["SCN-01", "SCN-22"], "scenarios": {"SCN-13": k(5.5)}},
    ]
    got = dsc.dsc09(_evidence([], alerts=alerts), reg)
    assert got.status == dsc.MET
    assert (
        "tuned on: max 5.00" in got.value
        and "not tuned on: max 5.50" in got.value
        and "(SCN-13)" in got.value
    )
    alerts[1]["scenarios"]["SCN-13"] = k(6.5)
    assert dsc.dsc09(_evidence([], alerts=alerts), reg).status == dsc.NOT_MET
    alerts[1]["scenarios"]["SCN-13"] = k(3.0, floods=1)
    assert dsc.dsc09(_evidence([], alerts=alerts), reg).status == dsc.NOT_MET


def test_a_missed_target_with_a_product_owner_decision_is_a_deviation(reg: Register) -> None:
    runtime: dict[str, Any] = {
        "test_days": 7,
        "runs": 10,
        "metrics": {
            "gain_empirical": 0.064,
            "coverage_model": 0.80,
            "mae_model_min": 7.8,
            "mae_empirical_min": 8.3,
        },
    }
    assert dsc.dsc23(_evidence([], runtime=runtime), reg).status == dsc.PARTLY
    runtime["metrics"]["coverage_model"] = 0.9  # coverage missed too: the decision covers only the MAE
    assert dsc.dsc23(_evidence([], runtime=runtime), reg).status == dsc.NOT_MET
    runtime["metrics"] |= {"gain_empirical": 0.12, "coverage_model": 0.8}
    assert dsc.dsc23(_evidence([], runtime=runtime), reg).status == dsc.MET
    assert set(dsc.DEVIATIONS) == {"DSC-06", "DSC-10", "DSC-23"}


def test_dsc20_to_22_read_the_freight_of_the_real_days() -> None:
    cfg = load().value("eval.dsc")
    history = {"through_transit_h": {"month": {"median": 10.0}}, "dwell_min": {"month": {"VZM": {"p90": 95}}}}

    def run_(arm: str, transit: float, p90: float, a2: float) -> dict[str, Any]:
        m = {"transit_median_h": transit, "vzm_p90_min": p90}
        return {"day": "2025-08-05", "arm": arm, "kpis": {dsc.A2: a2}, "freight": {arm: m, "BL-0": m}}

    multiday = [run_("BL-1", 9.0, 100.0, 70.0), run_("BL-2", 8.0, 80.0, 69.5)]
    got = _by(dsc.dsc20_22(_evidence([], multiday=multiday, history=history), cfg))
    assert got["DSC-20"].status == dsc.MET  # 9.0 h is within 25 % of 10.0 h
    assert got["DSC-21"].status == dsc.MET and "11.1% lower" in got["DSC-21"].value  # A2 -0.5 pp is allowed
    assert got["DSC-22"].status == dsc.MET and "20.0% lower" in got["DSC-22"].value


def test_merge_joins_the_scenarios_into_one_export(tmp_path: Path) -> None:
    world = run.load_world()
    for sid in ("SCN-01", "SCN-02"):
        doc = evaluate.export(
            [{"scenario": sid, "arm": "BL-0", "kpis": {}, "plans_verified": None, "notes": ""}],
            world,
            scenario_set=sid,
            generated_by="test",
            span_s=1800.0,
        )
        (tmp_path / f"{sid}.json").write_text(json.dumps(doc), encoding="utf-8")
    out = evaluate.merge(tmp_path, world, generated_by="test")
    assert [r["scenario"] for r in out["rows"]] == ["SCN-01", "SCN-02"]
    assert out["run"]["scenario_set"] == "library-v1" and "Loop window 30 min" in out["run"]["notes"]


def test_the_hold_out_days_are_nominal_and_not_the_tuned_ones() -> None:
    library = {s.id: s for s in scenario.load_library_v1()}
    for sid in HOLD_OUT:
        assert library[sid].disruptions == [] and library[sid].degradation_profile == "D1"
    assert not set(HOLD_OUT) & set(NOMINAL)


def test_the_committed_report_is_the_render_of_the_committed_evidence() -> None:
    assert dsc.REPORT.read_text(encoding="utf-8") == dsc.render(dsc.Evidence.load())


def test_dsc04_names_the_largest_cause_of_unaddressed_conflicts_when_the_evidence_has_it() -> None:
    """Issue #224: the D2 note sums the breakdown of the DSS rows and names the largest cause."""
    from raildss_orchestrator.dsc import DSS, _d2_note

    rows = {
        "SCN-02": {DSS: {"d2_unaddressed": {"occurred": 4, "not_targeted": 3, "other": 1}}},
        "SCN-03": {DSS: {"d2_unaddressed": {"occurred": 6, "not_targeted": 1, "other": 5}}},
        "SCN-04": {DSS: {}},
    }
    ev = SimpleNamespace(library=["SCN-02", "SCN-03", "SCN-04"], evaluation=rows)
    (note,) = _d2_note(ev)  # type: ignore[arg-type]
    assert "10 conflicts occurred over 2 scenarios" in note and "**other**: 6 (60 %)" in note
    ev.evaluation = {}
    assert "not in the evidence yet" in _d2_note(ev)[0]  # type: ignore[arg-type]
