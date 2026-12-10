"""Passenger quantile models with conformal intervals (issue #231, FR-PRED-06, DSC-13), on synthetic logs."""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import pytest

from raildss_dss import passenger_model as pm
from raildss_params import load

MIN = 60.0


@dataclass
class Directory:
    """The two things the model reads of the published network: blocks and kilometres."""

    km: dict[str, float] = field(default_factory=lambda: {"A": 0.0, "B": 10.0, "C": 20.0, "D": 30.0})

    @property
    def blocks(self) -> dict[tuple[str, str], str]:
        return {(a, b): f"{a}-{b}" for a, b in itertools.pairwise(self.km)}


def _log(days: int, seeds: int = 2, trains: int = 6, noise: float = 60.0) -> pd.DataFrame:
    """Trains A-B-C-D (B and C stops, a halt H between B and C), booked 10 min a block and 2 min a stop;
    actual runs late by a noise that grows with the delay at the start, dwells shrink when late."""
    rows = []
    rng = np.random.default_rng(3)
    for d in range(days):
        day = f"2025-08-{d + 1:02d}"
        for seed in range(seeds):
            for k in range(trains):
                start = 6 * 3600.0 + k * 1800.0
                delay = float(rng.uniform(0, 10 * MIN))
                t = start + delay
                booked = start
                calls = []
                for i, st in enumerate(["A", "B", "H", "C", "D"]):
                    halt = st == "H"
                    stop = st in ("B", "C")
                    arr_b, dep_b = booked, booked + (2 * MIN if stop else 0.0)
                    arr = t
                    dep = max(dep_b, arr + (MIN if stop else 0.0)) if i < 4 else arr
                    calls.append((st, halt, stop, arr_b, dep_b, None if halt else arr, None if halt else dep))
                    if not halt:
                        run = 10 * MIN + 0.1 * (dep - dep_b) + float(rng.normal(0, noise))
                        t = dep + max(run, 5 * MIN)
                        booked = dep_b + 10 * MIN
                for st, halt, stop, arr_b, dep_b, arr, dep in calls:
                    rows.append(
                        {
                            "day": day,
                            "seed": seed,
                            "run_id": f"T{k}",
                            "category": "mail_express" if k % 2 else "passenger",
                            "traction": "electric",
                            "trailing_t": 800.0,
                            "length_m": 450.0,
                            "station": st,
                            "halt": halt,
                            "stop": stop,
                            "booked_arr_s": arr_b,
                            "booked_dep_s": dep_b,
                            "arr_s": arr,
                            "dep_s": dep,
                        }
                    )
    return pd.DataFrame(rows)


def test_trajectories_keep_block_stations_with_both_times_and_samples_are_residuals() -> None:
    trs = pm.trajectories(_log(1, 1, 2), Directory())  # type: ignore[arg-type]
    assert len(trs) == 2 and trs[0].stations == ["A", "B", "C", "D"]  # the halt is left out
    s = pm.samples(trs, Directory())  # type: ignore[arg-type]
    assert len(s["run"]) == 6 and len(s["dwell"]) == 4  # 3 blocks, stops at B and C, per train
    tr = trs[0]
    actual = tr.arr[1] - tr.dep[0]
    assert s["run"]["y"].iloc[0] == pytest.approx(actual - (tr.booked_arr[1] - tr.booked_dep[0]))
    assert set(s["run"].columns) >= set(pm.FEATURES["run"]) | {"y", "day"}


def test_split_conformal_level_is_the_finite_sample_one() -> None:
    assert pm.conformal_level(9, 0.9) == 1.0  # ceil(10 * 0.9) / 9
    assert pm.conformal_level(99, 0.9) == pytest.approx(90 / 99)
    assert pm.conformal_level(0, 0.9) == 1.0


def test_split_days_into_fit_calibration_and_held_out() -> None:
    days = [f"2025-08-{d:02d}" for d in range(1, 11)]
    fit, cal, test = pm.split(days[::-1], 7, 2)
    assert fit == days[:5] and cal == days[5:7] and test == days[7:]


def test_eta_bands_are_the_equal_tailed_error_quantiles_per_class_and_horizon() -> None:
    rows = [pm.EtaRow("x", 20.0, float(e), 0.0) for e in range(-50, 50)] + [pm.EtaRow("y", 50.0, 5.0, 0.0)]
    table = pm.eta_table(rows, [15.0, 30.0, 60.0], 0.9)
    lo, hi = table["x"]["30"]  # errors actual minus P50: -49..50
    assert lo <= -44 and hi >= 45 and lo < 0 < hi
    assert "15" not in table["x"] and table["y"]["60"] == (-5.0, -5.0)
    assert set(table["*"]) == {"30", "60"}


def test_training_on_a_synthetic_log_is_calibrated_and_deterministic() -> None:
    reg = load()
    params = dict(reg.parameters)
    params["pred.train_days"] = params["pred.train_days"].model_copy(update={"value": 8})
    small = {"rounds": 30, "min_data_in_leaf": 5, "calibration_days": 3}
    cfg = dict(reg.value("pred.passenger_lgbm")) | small
    params["pred.passenger_lgbm"] = params["pred.passenger_lgbm"].model_copy(update={"value": cfg})
    reg = reg.model_copy(update={"parameters": params})
    trs = pm.trajectories(_log(11, seeds=3, trains=8), Directory())  # type: ignore[arg-type]
    model, test = pm.train(trs, Directory(), reg)  # type: ignore[arg-type]
    assert model.meta["fit_days"] == [f"2025-08-{d:02d}" for d in range(1, 6)]
    assert model.meta["test_days"] == [f"2025-08-{d:02d}" for d in range(9, 12)] and test
    metrics = pm.evaluate(model, test, Directory(), reg)  # type: ignore[arg-type]
    assert metrics["horizons"] and all(0.0 <= h["coverage_90"] <= 1.0 for h in metrics["horizons"])
    assert 0.7 <= metrics["activities"]["run"]["90"] <= 1.0  # the conformal widening holds roughly
    again, _ = pm.train(trs, Directory(), reg)  # type: ignore[arg-type]
    assert again.to_json() == model.to_json()  # deterministic per seed
    assert pm.PassengerModel.from_json(model.to_json()).to_json() == model.to_json()


def test_the_register_selects_the_booked_times_by_default() -> None:
    assert pm.load_model(load()) is None  # pred.passenger_model: wtt


def test_ds4_uses_the_committed_model_when_the_switch_selects_it() -> None:
    """Issue #231: with pred.passenger_model = lightgbm, DS-4's passenger runs and dwells are the booked
    times plus the model's residual quantiles for the train's context; else the booked times."""
    import datetime as dt

    from raildss_dss.predict import PaxContext, ProcessTimes
    from raildss_dss.state import PlanDirectory

    reg = load()
    directory = PlanDirectory.from_published(register=reg)

    def first_block(train_no: str) -> tuple[str, str, str] | None:
        run_id = f"{train_no}@2025-08-20"
        path = directory.path(run_id) or []
        ok = len(path) > 1 and (run_id, path[0], "DEP") in directory.booked
        return (run_id, path[0], path[1]) if ok and (run_id, path[1], "ARR") in directory.booked else None

    run_id, a, b = next(x for t in sorted(directory._train_id) if (x := first_block(t)) is not None)
    booked = ProcessTimes.from_log([], directory, reg).passenger_run(run_id, a, b)
    assert booked.source == "wtt"
    params = dict(reg.parameters)
    params["pred.passenger_model"] = params["pred.passenger_model"].model_copy(update={"value": "lightgbm"})
    on = reg.model_copy(update={"parameters": params})
    process = ProcessTimes.from_log([], directory, on)
    assert process.passenger is not None
    start = directory.booked[(run_id, a, "DEP")] + dt.timedelta(minutes=20)
    learnt = process.passenger_run(run_id, a, b, PaxContext(start, 20 * MIN))
    assert learnt.source == "lightgbm" and learnt.p10 <= learnt.p50 <= learnt.p90
    assert process.passenger_run(run_id, a, b).source == "wtt"  # without a context: the booked time
