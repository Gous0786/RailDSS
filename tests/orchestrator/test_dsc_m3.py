"""The M3 success criteria report (spec §12.5; issue #245): each criterion from its evidence, against its
target."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from raildss_orchestrator import dsc, dsc_m3, evaluate
from raildss_params import Register, load

from .test_dsc import _evidence, _row


@pytest.fixture(scope="module")
def reg() -> Register:
    return load()


def _m3(rows: list[dict[str, Any]], **kw: Any) -> dsc_m3.M3Evidence:
    return dsc_m3.M3Evidence(base=_evidence(rows), **kw)


DEMO = "| KPI | DSS | BL-0 |\n|---|---|---|\n| A5_weighted_delay_train_min | {dss} | {bl0} |\n"


def test_sc1_wants_the_dss_no_worse_than_doing_nothing_on_every_family_and_the_demo(reg: Register) -> None:
    fam = list(reg.value("eval.dsc")["disruption_families"])
    rows = [r for s in fam for r in (_row(s, "BL-0", a5=100.0), _row(s, "BL-2", a5=99.0))]
    ok = dsc_m3.sc1(_m3(rows, demo=DEMO.format(dss=90, bl0=100)), reg.value("eval.dsc"))
    assert ok.status == dsc.MET and "above BL-0 on 0 of" in ok.value
    rows[1] = _row(fam[0], "BL-2", a5=101.0)
    bad = dsc_m3.sc1(_m3(rows, demo=DEMO.format(dss=90, bl0=100)), reg.value("eval.dsc"))
    assert bad.status == dsc.NOT_MET and fam[0] in bad.value
    none = dsc_m3.sc1(_m3(rows), reg.value("eval.dsc"))
    assert none.status == dsc.PENDING and "demo replay not run" in none.value


def test_sc3_is_the_share_of_cycles_whose_greedy_plan_verifies(reg: Register) -> None:
    pv = {"verified": 9, "built": 10, "greedy_verified": 19, "greedy_cycles": 20}
    rows = [_row("SCN-02", "BL-1", a5=1.0) | {"plans_verified": pv}, _row("SCN-02", "BL-2", a5=1.0)]
    c = dsc_m3.sc3(_m3(rows), reg.value("eval.dsc_m3"))
    assert c.status == dsc.MET and "19 of 20" in c.value
    old = [_row("SCN-02", "BL-1", a5=1.0) | {"plans_verified": {"verified": 1, "built": 1}}]
    assert dsc_m3.sc3(_m3(old), reg.value("eval.dsc_m3")).status == dsc.PENDING


def test_dsc16_pools_every_dss_conflict_at_the_alert_threshold(reg: Register) -> None:
    t = float(reg.value("cd.p_conflict_threshold"))
    tracks = [[t, 1.0]] * 8 + [[t + 0.1, 0.0]] * 2 + [[t - 0.1, 1.0]] * 5  # 8 of 10 alerted occurred
    rows = [_row("SCN-02", "BL-2", a5=1.0) | {"d16_tracks": tracks}]
    c = dsc_m3.dsc16(_m3(rows), reg, reg.value("eval.dsc_m3"))
    assert c.status == dsc.MET and c.value.startswith("80.0%") and "10 alerted of 15" in c.value


def _mc(first: float, p_hard: float) -> dict[str, Any]:
    option = {"name": "cpsat", "verified": True, "fail": [], "mc": {"p_hard": p_hard, "p_deadlock": 0.0}}
    cycle = {"disruption": True, "first_released_s": first, "candidates": [option], "released": ["cpsat"]}
    return {"scenario": "SCN-10", "cycles": [cycle]}


def test_dsc19_wants_the_first_plan_in_budget_and_no_hard_violation_on_a_released_plan(reg: Register) -> None:
    ok = dsc_m3.dsc19(_m3([], mc=[_mc(26.3, 0.0), _mc(9.2, 0.0)]), reg)
    assert ok.status == dsc.MET and "max P(hard) 0.00" in ok.value
    assert dsc_m3.dsc19(_m3([], mc=[_mc(26.3, 0.02)]), reg).status == dsc.NOT_MET
    assert dsc_m3.dsc19(_m3([], mc=[_mc(75.0, 0.0)]), reg).status == dsc.NOT_MET
    assert dsc_m3.dsc19(_m3([]), reg).status == dsc.PENDING


def test_sc4_wants_the_seeds_one_planner_every_arm_of_scn11_and_a_reproduced_rerun(reg: Register) -> None:
    cfg, m3 = reg.value("eval.dsc"), reg.value("eval.dsc_m3")
    same = {"scenario": "SCN-07", "seed": 0, "arms": {"SCN-07 seed 0 BL-2": {"equal": True}}}

    def ev(
        seeds: int, other: int, arms: tuple[str, ...] = dsc_m3.ALL_ARMS, det: dict[str, Any] = same
    ) -> dsc_m3.M3Evidence:
        rows = [_row("SCN-11", a, a5=1.0) | {"seeds": seeds} for a in arms]
        rows += [_row("SCN-12", a, a5=1.0) | {"seeds": other} for a in ("BL-0", "BL-1", "BL-2")]
        out = _m3(rows, determinism=det)
        out.base.planners = {"SCN-11": ("abc1234", "2026-12-12"), "SCN-12": ("abc1234", "2026-12-12")}
        return out

    cut = ("BL-0", "BL-1", "BL-2", "BL-5")  # the M3 budget: no BL-3
    assert dsc_m3.sc4(ev(5, 5), cfg, m3).status == dsc.MET
    budget = dsc_m3.sc4(ev(2, 1, cut), cfg, m3)  # the M3 budget: a recorded deviation
    assert budget.status == dsc.PARTLY and "M3 budget met" in budget.value and budget.notes
    low = dsc_m3.sc4(ev(1, 1, cut), cfg, m3)  # SCN-11 is where the criteria are decided
    assert low.status == dsc.NOT_MET and "under the M3 budget: SCN-11" in low.value
    differs = {**same, "arms": {"SCN-07 seed 0 BL-2": {"equal": False}}}
    assert dsc_m3.sc4(ev(5, 5, det=differs), cfg, m3).status == dsc.NOT_MET


def test_m2s_latency_deviation_does_not_carry_into_m3(reg: Register) -> None:
    ev = _m3([])
    ev.base.ttq = {"latency": {}, "curves": {}}
    c = dsc_m3.dsc06(ev, reg)
    assert c.status != dsc.PARTLY


def _seed(out: Path, sc: str, k: int, a5: float) -> None:
    p = evaluate.seed_path(out, sc, k)
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"arm": "BL-2", "kpis": {dsc.A5: a5, dsc.D2: None}}, {"arm": "BL-0", "kpis": {dsc.A5: 9.0}}]
    p.write_text(json.dumps({"run": {"seed": k}, "rows": rows}), encoding="utf-8")


def test_the_determinism_check_compares_a_rerun_arm_by_arm(tmp_path: Path) -> None:
    _seed(tmp_path / "ref", "SCN-07", 0, 17990.0)
    _seed(tmp_path / "same", "SCN-07", 0, 17990.0)
    _seed(tmp_path / "other", "SCN-07", 0, 18038.0)
    same = evaluate.compare_seeds(tmp_path / "same", tmp_path / "ref")
    assert same["scenario"] == "SCN-07" and all(a["equal"] for a in same["arms"].values())
    other = evaluate.compare_seeds(tmp_path / "other", tmp_path / "ref")
    assert not other["arms"]["SCN-07 seed 0 BL-2"]["equal"]
    assert other["arms"]["SCN-07 seed 0 BL-2"]["max_abs_diff"] == 48.0
    assert other["arms"]["SCN-07 seed 0 BL-0"]["equal"]


def test_the_greedy_counts_are_summed_over_the_seeds() -> None:
    pv = {"verified": 3, "built": 4, "greedy_verified": 2, "greedy_cycles": 2}
    row = {"scenario": "SCN-02", "arm": "BL-2", "kpis": {dsc.A5: 1.0}, "plans_verified": pv, "notes": ""}
    agg = evaluate.aggregate({0: [row], 1: [row]})
    assert agg[0]["plans_verified"] == {k: 2 * v for k, v in pv.items()}


def test_the_committed_report_is_the_render_of_the_committed_evidence() -> None:
    assert dsc_m3.REPORT.read_text(encoding="utf-8") == dsc_m3.render(dsc_m3.M3Evidence.load())
