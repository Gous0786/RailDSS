"""Freight run-time model: quantile LightGBM per block (issue #159; FR-PRED-11, DSC-23).

The committed model is evaluated on the held-out days of the real freight log; DS-4 asks it for a freight
run when the register selects it and falls back to the empirical tables, then to the technical minimum.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

import numpy as np
import pytest

from raildss_dss import runtime_model as rm
from raildss_dss.predict import LogCall, LogTrace, ProcessTimes, RunContext, log_traces, split_days
from raildss_dss.state import PlanDirectory
from raildss_params import Register, load

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
T0 = dt.datetime(2025, 8, 21, 6, tzinfo=IST)
MINUTE = dt.timedelta(minutes=1)


@pytest.fixture(scope="module")
def setup() -> dict[str, Any]:
    from raildss_etl.load import run_stage1

    reg = load()
    directory = PlanDirectory.from_published(register=reg)
    traces = log_traces(run_stage1(write=False)[0], directory)
    train_days, _ = split_days(traces, int(reg.value("pred.train_days")))
    model = rm.read_model()
    samples = rm.block_samples(traces, directory, model.families)
    return {
        "reg": reg,
        "directory": directory,
        "traces": traces,
        "train_days": train_days,
        "model": model,
        "samples": samples,
        "eval": rm.evaluate(samples, model, train_days, reg),
    }


def with_value(reg: Register, key: str, value: Any) -> Register:
    changed = reg.parameters[key].model_copy(update={"value": value})
    return reg.model_copy(update={"parameters": {**reg.parameters, key: changed}})


# --------------------------------------------------------------------------- DSC-23
def test_the_committed_evaluation_is_current_with_the_committed_model(setup: dict[str, Any]) -> None:
    ev: rm.ModelEval = setup["eval"]
    assert len(ev.train_days) == setup["reg"].value("pred.train_days") and len(ev.test_days) > 0
    assert rm.DOC.read_text(encoding="utf-8") == rm.render(ev, setup["reg"])


def test_dsc23_the_interval_covers_75_to_85_percent_and_the_p50_beats_the_empirical_median(
    setup: dict[str, Any],
) -> None:
    ev: rm.ModelEval = setup["eval"]
    dsc = setup["reg"].value("pred.dsc23")
    assert dsc["coverage_low"] <= ev.metrics["coverage_model"] <= dsc["coverage_high"]
    assert ev.metrics["mae_model_min"] < ev.metrics["mae_empirical_min"]
    assert ev.metrics["mae_model_min"] < ev.metrics["mae_block_min"]
    # no per-block table fitted on the held-out days themselves does better than the model
    assert ev.metrics["mae_model_min"] < ev.metrics["mae_oracle_min"]


def test_refitting_on_the_training_days_reproduces_the_committed_model(setup: dict[str, Any]) -> None:
    samples, model = setup["samples"], setup["model"]
    train = samples[samples["day"].isin(set(setup["train_days"]))]
    again = rm.train(train, model.families, setup["reg"])
    assert again.runs == model.runs and again.categories == model.categories
    assert again.widen_s == pytest.approx(model.widen_s, abs=1.0)
    test = samples[~samples["day"].isin(set(setup["train_days"]))]
    a, b = model.predict(model.frame(test)), again.predict(again.frame(test))
    assert np.abs(a - b).mean() < 1.0  # seconds: deterministic training (cross-platform float noise only)


def test_a_single_row_is_predicted_as_in_a_frame_also_for_an_unknown_category(setup: dict[str, Any]) -> None:
    model: rm.FreightRuntimeModel = setup["model"]
    rows = setup["samples"].head(50).to_dict("records")
    rows[0]["family"] = "NO-SUCH-FAMILY"
    rows[1]["entry"] = "NOWHERE"
    by_frame = model.predict(model.frame(rows))
    by_row = np.vstack([model.predict(model.vector(r))[0] for r in rows])
    assert np.array_equal(by_frame, by_row)
    assert (by_frame[:, 0] <= by_frame[:, 1]).all() and (by_frame[:, 1] <= by_frame[:, 2]).all()
    assert (by_frame >= 0).all()


# --------------------------------------------------------------------------- DS-4
def _context(**kw: Any) -> RunContext:
    base: dict[str, Any] = {
        "start": T0,
        "wagon_type": "BOXNHL",
        "congestion": 4,
        "at_start": 0,
        "at_end": 1,
        "in_block": 0,
        "from_stop": True,
        "entry": "KTV",
        "exit": "PSA",
        "index": 0,
    }
    return RunContext(**{**base, **kw})


def test_ds4_asks_the_model_and_falls_back_to_the_empirical_table_then_the_technical_minimum(
    setup: dict[str, Any],
) -> None:
    directory: PlanDirectory = setup["directory"]
    model: rm.FreightRuntimeModel = setup["model"]
    train = [t for t in setup["traces"] if t.day in set(setup["train_days"])]
    process = ProcessTimes.from_log(train, directory, setup["reg"], model=model)
    (a, b), block = next((k, v) for k, v in directory.blocks.items() if model.covers(v))
    learnt = process.freight_run(a, b, True, _context())
    assert learnt.source == rm.LIGHTGBM and learnt.p10 <= learnt.p50 <= learnt.p90
    assert process.freight_run(a, b, True).source == "log"  # no context: the empirical table
    busy = process.freight_run(a, b, True, _context(in_block=3, at_end=4, congestion=20))
    assert busy != learnt  # the context matters
    process.model = dataclasses.replace(model, runs={k: v for k, v in model.runs.items() if k != block})
    assert process.freight_run(a, b, True, _context()).source == "log"  # too few runs of the block
    empty = ProcessTimes.from_log([], directory, setup["reg"], model=process.model)
    assert empty.freight_run(a, b, True, _context()).source == "fallback"


def test_the_register_switch_selects_the_model_or_the_empirical_tables(setup: dict[str, Any]) -> None:
    reg: Register = setup["reg"]
    assert reg.value(rm.SWITCH_KEY) == rm.LIGHTGBM
    assert isinstance(rm.load_model(reg), rm.FreightRuntimeModel)
    assert rm.load_model(with_value(reg, rm.SWITCH_KEY, rm.EMPIRICAL)) is None
    with pytest.raises(ValueError):
        rm.load_model(with_value(reg, rm.SWITCH_KEY, "xgboost"))


# --------------------------------------------------------------------------- features from the log
def test_occupancy_counts_the_other_loads_where_ds3_would_show_them(setup: dict[str, Any]) -> None:
    directory: PlanDirectory = setup["directory"]
    (a, b), block = next(iter(directory.blocks.items()))

    def trace(load_id: str, dep_a: dt.datetime, arr_b: dt.datetime) -> LogTrace:
        return LogTrace(
            load_id, True, T0.date(), [LogCall(a, dep_a - MINUTE, dep_a), LogCall(b, arr_b, None)], "BOXN"
        )

    first = trace("L1", T0, T0 + 20 * MINUTE)  # in the block at T0 + 5 min
    second = trace("L2", T0 + 5 * MINUTE, T0 + 30 * MINUTE)
    occ = rm.LogOccupancy([first, second], directory)
    at = T0 + 5 * MINUTE
    assert occ.in_block(block, at) == 2 and occ.section(at) == 2
    assert occ.at(a, at - dt.timedelta(seconds=30)) == 1  # L2 standing at a before it leaves
    ctx = rm.log_context(second, *second.calls, block, at, at, occ, directory, rm.stopped(second.calls[0]))
    assert (ctx.in_block, ctx.congestion, ctx.at_start, ctx.at_end) == (1, 1, 0, 0)  # itself left out
    assert ctx.from_stop and ctx.entry == a and ctx.exit == b
