"""Seeds and determinism of the evaluation (issue #220, spec §12.5 M3-SC-4): seed k of a scenario, the mean
and spread over seeds, each DSC with its range over the seeds, the planner each scenario ran with, and the
same scenario and seed reproducing every arm's KPIs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from raildss_orchestrator import dsc, evaluate
from raildss_params import Register, load
from raildss_twin import run, scenario
from tests.orchestrator.test_dsc import _evidence, _row

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "docs" / "kpi" / "evaluation.schema.json").read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=Draft202012Validator.FORMAT_CHECKER)


@pytest.fixture(scope="module")
def world() -> run.World:
    return run.load_world()


@pytest.fixture(scope="module")
def reg() -> Register:
    return load()


def _sc(sid: str) -> Any:
    return next(s for s in scenario.load_library_v1() if s.id == sid)


def test_seed_zero_is_the_scenario_as_written_and_seed_k_shifts_both_seeds(world: run.World) -> None:
    sc = _sc("SCN-07")
    assert evaluate.seeded(world, sc, 0) == (world, sc)
    w3, s3 = evaluate.seeded(world, sc, 3)
    assert s3.seed == sc.seed + 3 and s3.id == sc.id
    base = int(world.register.value("twin.sim")["default_seed"])
    assert int(w3.register.value("twin.sim")["default_seed"]) == base + 3
    assert int(world.register.value("twin.sim")["default_seed"]) == base  # the original is untouched
    assert w3.register.version == world.register.version and w3.layout is world.layout


def _seed_rows(a5: float, h: int, orders: int) -> list[dict[str, Any]]:
    loop = (
        f"Window 8.00-8.50 h; executed {h} head-on, 0 deadlocks; 3 recommendations accepted, {orders} orders "
        "issued."
    )
    return [
        {"scenario": "SCN-07", "title": "t", "arm": "BL-0", "kpis": {dsc.A5: 100.0, dsc.D2: None}},
        {
            "scenario": "SCN-07",
            "title": "t",
            "arm": "BL-2",
            "kpis": {dsc.A5: a5, dsc.D2: 50.0},
            "plans_verified": {"verified": 2, "built": 3},
            "notes": loop,
        },
    ]


def test_the_aggregate_is_the_mean_with_spread_per_seed_values_and_summed_counts(world: run.World) -> None:
    per_seed = {0: _seed_rows(80.0, 0, 4), 1: _seed_rows(90.0, 1, 6), 2: _seed_rows(100.0, 0, 5)}
    agg = evaluate.aggregate(per_seed)
    by = {r["arm"]: r for r in agg}
    dss = by["BL-2"]
    assert dss["kpis"][dsc.A5] == pytest.approx(90.0) and dss["spread"][dsc.A5] == [80.0, 100.0]
    assert dss["seeds"] == 3 and [x["seed"] for x in dss["per_seed"]] == [0, 1, 2]
    assert dss["plans_verified"] == {"verified": 6, "built": 9}
    assert "executed 1 head-on, 0 deadlocks; 9 recommendations accepted, 15 orders issued" in dss["notes"]
    assert by["BL-0"]["kpis"][dsc.D2] is None and dsc.D2 not in by["BL-0"]["spread"]
    doc = evaluate.export(
        agg,
        world,
        scenario_set="SCN-07",
        generated_by="t",
        span_s=60.0,
        seeds=[0, 1, 2],
        planner="abc1234",
        deterministic=True,
    )
    assert [e.message for e in VALIDATOR.iter_errors(doc)] == []
    text = evaluate.markdown(_sc("SCN-07"), agg, "t")
    assert "Over 3 seeds" in text and "90 (80 to 100)" in text


def _multi(sc: str, arm: str, notes: str, values: list[float]) -> dict[str, Any]:
    per = {k: [_row(sc, arm, notes, a5=v)] for k, v in enumerate(values)}
    return evaluate.aggregate(per)[0]


def test_each_dsc_from_the_evaluation_is_shown_with_its_range_over_the_seeds(reg: Register) -> None:
    cfg = reg.value("eval.dsc")
    clean = "executed 0 head-on, 0 deadlocks."
    rows = []
    for sc in cfg["disruption_families"]:
        rows += [
            _multi(sc, "BL-0", "", [1000.0, 1000.0]),
            _multi(sc, "BL-1", clean, [800.0, 800.0]),
            _multi(sc, "BL-2", clean, [600.0, 720.0]),  # 25 % and 10 % below greedy
        ]
    ev = _evidence(rows)
    assert [k for k, _ in ev.seed_views()] == [0, 1]
    got = {c.dsc: c for c in dsc.criteria(ev, reg)}
    assert "17.5% lower than BL-1" in got["DSC-01"].value  # the mean over the seeds
    assert "over seeds 0, 1: 10.0% lower than BL-1 to 25.0% lower than BL-1" in got["DSC-01"].value
    assert "over seeds 0, 1:" in got["DSC-24"].value and "scenario-seeds" in got["DSC-24"].notes[0]
    one = _evidence([_row(s, a, clean, a5=1.0) for s in cfg["slw_scenarios"] for a in ("BL-1", "BL-2")])
    assert one.seed_views() == [] and "over seeds" not in dsc.dsc24(one, cfg).value


def test_the_report_lists_the_scenarios_evaluated_with_an_older_planner() -> None:
    ev = _evidence([], planners={"SCN-02": ("aaa1111", "2026-12-05"), "SCN-03": ("bbb2222", "2026-12-07")})
    text = "\n".join(dsc.freshness(ev))
    assert "older planner than the latest evaluation's (`bbb2222`, 2026-12-07): SCN-02." in text
    assert dsc.freshness(_evidence([], planners={"SCN-02": (None, "2026-12-03")})) == []


def test_the_cli_keeps_each_seed_and_rebuilds_the_scenario_over_them(tmp_path: Path) -> None:
    from raildss_orchestrator.__main__ import main

    out = tmp_path / "eval"
    argv = ["evaluate", "SCN-07", "--arm", "BL-0", "--arm", "BL-5", "--seeds", "2", "--out-dir", str(out)]
    assert main(argv) == 0
    assert sorted(p.name for p in (out / "seeds" / "SCN-07").iterdir()) == ["seed-0.json", "seed-1.json"]
    doc = json.loads((out / "SCN-07.json").read_text(encoding="utf-8"))
    assert [e.message for e in VALIDATOR.iter_errors(doc)] == []
    assert doc["run"]["seeds"] == [0, 1] and doc["run"]["deterministic"] is True
    assert all(r["seeds"] == 2 for r in doc["rows"])
    a5 = doc["rows"][0]["spread"][dsc.A5]
    assert a5[0] < a5[-1]  # BL-0 of seed 1 is another day of noise and disruption draws
    assert main([*argv[:-4], "--seeds", "1", "--first-seed", "2", "--out-dir", str(out)]) == 0  # adds seed 2
    assert json.loads((out / "SCN-07.json").read_text(encoding="utf-8"))["run"]["seeds"] == [0, 1, 2]


def test_the_same_scenario_and_seed_reproduce_every_loop_arm(world: run.World) -> None:
    """M3-SC-4: with CP-SAT's deterministic limit, two runs of a scenario's window give the same KPIs for the
    DSS (CP-SAT; the greedy loop has no solver and was deterministic already). A small limit keeps the test
    short: it checks determinism, not quality."""
    import dataclasses

    reg = world.register
    params = dict(reg.parameters)
    quick = dict(reg.value("eval.cpsat")) | {"deterministic_time_per_s": 0.1}
    params["eval.cpsat"] = params["eval.cpsat"].model_copy(update={"value": quick})
    fast = dataclasses.replace(world, register=reg.model_copy(update={"parameters": params}))
    sc = _sc("SCN-07")
    span_s = 240.0  # two cycles of the loop
    first = evaluate.evaluate(fast, sc, arms=("BL-2",), span_s=span_s)
    again = evaluate.evaluate(fast, sc, arms=("BL-2",), span_s=span_s)
    assert [r["kpis"] for r in first] == [r["kpis"] for r in again]
    assert [r["plans_verified"] for r in first] == [r["plans_verified"] for r in again]
    assert first[-1]["plans_verified"]["built"] >= 1


def test_the_d2_breakdowns_of_the_seeds_are_summed() -> None:
    """Issue #224: the unaddressed-conflict counts add up over the seeds; an arm without a loop has none."""
    one = {"occurred": 3, "not_targeted": 2, "other": 1}
    two = {"occurred": 4, "not_targeted": 1, "other": 3}
    assert evaluate._sum_counts([one, two, None]) == {"occurred": 7, "not_targeted": 3, "other": 4}
    assert evaluate._sum_counts([None, None]) is None
