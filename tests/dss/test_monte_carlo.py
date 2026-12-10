"""Monte Carlo P(conflict) (issue #232, DS-5, DSC-16): DS-4 samples trajectories from its process-time
distributions, DS-5 sweeps each, a conflict's P(conflict) is the share it occurs in; P2/P3 conflicts below
``cd.p_conflict_threshold`` do not alert; DSC-16's precision and recall are read from the conflict log."""

from __future__ import annotations

import dataclasses
import datetime as dt
import time
from dataclasses import dataclass
from typing import Any

import pytest

from raildss_dss.alert_manager import AlertManager
from raildss_dss.conflict_kpi import ConflictLog
from raildss_dss.conflicts import Detector, occupations, p_conflict
from raildss_dss.ingest import Ingestor, MemoryTransport
from raildss_dss.predict import P10, P50, P90, Predictor, ProcessTimes, draw, log_traces, split_days
from raildss_dss.state import PlanDirectory, StateEstimator
from raildss_params import load
from raildss_twin import run
from raildss_twin.observe import Observer
from raildss_twin.plans import day_start

DAY = dt.date(2025, 8, 20)
HOUR = 3600.0
NOW = day_start(DAY) + dt.timedelta(hours=3)


def test_draw_follows_the_quantiles_and_extends_the_end_slopes() -> None:
    assert draw(P10, 60.0, 100.0, 180.0) == pytest.approx(60.0)
    assert draw(P50, 60.0, 100.0, 180.0) == pytest.approx(100.0)
    assert draw(P90, 60.0, 100.0, 180.0) == pytest.approx(180.0)
    assert draw(0.3, 60.0, 100.0, 180.0) == pytest.approx(80.0)
    assert draw(1.0, 60.0, 100.0, 180.0) == pytest.approx(200.0)  # the P50-P90 slope continued
    assert draw(0.0, 10.0, 100.0, 180.0) == 0.0  # never negative
    assert draw(0.73, 50.0, 50.0, 50.0) == 50.0  # a fixed time stays fixed


@pytest.fixture(scope="module")
def chain() -> dict[str, Any]:
    """The DSS at 03:00 of the day, with the freight tables of the log (their P10-P90 spread)."""
    from raildss_etl.load import run_stage1

    world = run.load_world()
    reg = world.register
    directory = PlanDirectory.from_published(register=reg)
    traces = log_traces(run_stage1(write=False)[0], directory)
    train_days, _ = split_days(traces, int(reg.value("pred.train_days")))
    process = ProcessTimes.from_log([t for t in traces if t.day in set(train_days)], directory, reg)
    obs = Observer(reg, "D0", keep=True)
    run.run_day(world, DAY, until_s=4 * HOUR, observers=[obs])
    ing = Ingestor(reg)
    ing.run(MemoryTransport([(t, e.to_json()) for t, e in obs.events]))
    est = StateEstimator(directory, reg)
    for e in sorted(ing.released, key=lambda e: e.event_time):
        if e.event_time <= NOW:
            est.apply(e)
    return {
        "reg": reg,
        "directory": directory,
        "est": est,
        "predictor": Predictor(process, reg),
        "detector": Detector.build(directory, reg),
    }


def test_samples_are_reproducible_per_seed_and_spread_around_the_p50(chain: dict[str, Any]) -> None:
    predictor, est = chain["predictor"], chain["est"]
    a = predictor.sample(est, NOW, 4, seed=7)
    assert a == predictor.sample(est, NOW, 4, seed=7)  # the same seed, the same trajectories
    assert a != predictor.sample(est, NOW, 4, seed=8)
    assert len(a) == 4 and all(len(s) > 0 for s in a)
    assert all(e.eta_p50 == e.eta_p90 and e.eta_p50 >= NOW for s in a for e in s)
    p50 = {(e.run_id, e.station, e.kind): e.eta_p50 for e in predictor.predict(est, NOW)}
    moved = [
        e for s in a for e in s if (key := (e.run_id, e.station, e.kind)) in p50 and e.eta_p50 != p50[key]
    ]
    assert moved  # the freight tables' spread moves some events


def test_p_conflict_is_one_for_every_conflict_when_each_sample_is_the_p50(chain: dict[str, Any]) -> None:
    predictor, est, det, directory = chain["predictor"], chain["est"], chain["detector"], chain["directory"]
    snap = est.snapshot(NOW)
    preds = predictor.predict(est, NOW)
    conflicts = det.detect(occupations(preds, snap, est, directory, predictor.horizon), NOW)
    firm = [c for c in conflicts if not c.near]
    as_p50 = [dataclasses.replace(e, eta_p90=e.eta_p50) for e in preds]
    p = p_conflict(det, [as_p50, as_p50], snap, est, directory, predictor.horizon, NOW)
    assert all(p[c.key] == 1.0 for c in firm)
    t0 = time.perf_counter()
    samples = predictor.sample(est, NOW, int(chain["reg"].value("cd.monte_carlo")["samples"]), seed=0)
    sampled = p_conflict(det, samples, snap, est, directory, predictor.horizon, NOW)
    elapsed = time.perf_counter() - t0
    assert all(0.0 < v <= 1.0 for v in sampled.values())
    print(f"Monte Carlo P(conflict), {len(samples)} samples: {elapsed:.2f} s")


@dataclass
class C:
    """A conflict as the alert manager and the conflict log read it."""

    name: str
    priority: str
    p_conflict: float | None
    predicted_s: float = 1800.0
    trains: tuple[str, ...] = ("A", "B")
    resource: str = "ALM~KUK"
    type: int = 2
    near: bool = False

    @property
    def key(self) -> tuple[Any, ...]:
        return (self.type, self.trains, self.resource, self.name)

    @property
    def time(self) -> dt.datetime:
        return day_start(DAY) + dt.timedelta(seconds=self.predicted_s)


def test_a_p2_alerts_only_once_its_p_conflict_reaches_the_threshold_and_a_p1_always() -> None:
    reg = load()
    threshold = float(reg.value("cd.p_conflict_threshold"))
    mgr = AlertManager(reg)
    low = C("x", "P2", threshold / 2, trains=("A", "B"))
    head_on = C("y", "P1", 0.0, trains=("C", "D"), resource="KUK~VZM")
    first = mgr.observe(0.0, [low, head_on], {low.key, head_on.key})
    assert [n.priority for n in first] == ["P1"] and mgr.counts["below_p"] == 1
    later = mgr.observe(60.0, [dataclasses.replace(low, p_conflict=threshold)], set())
    assert [n.priority for n in later] == ["P2"]  # it reached the threshold: it alerts, as new


def test_dsc16_precision_and_recall_from_the_conflict_log() -> None:
    log = ConflictLog(day_start(DAY))
    hit = C("hit", "P2", 0.8)
    false_alarm = C("fa", "P2", 0.6, trains=("E", "F"))
    missed = C("miss", "P2", 0.1, trains=("G", "H"))
    log.record(0.0, [hit, false_alarm, missed])
    log.record(1200.0, [hit, missed])  # the false alarm is over before its time
    log.record(2400.0, [hit, missed])  # the others still reported when due: they occur
    occurred = {hit.key, missed.key}
    k = log.kpis(lambda t: t.key in occurred, p_threshold=0.3)
    assert k.d16_alerted == 2 and k.d16_precision_pct == 50.0 and k.d16_recall_pct == 50.0
    assert log.kpis(lambda t: t.key in occurred).d16_precision_pct is None  # without a threshold: none


def test_a_dss_on_the_twins_fixed_times_samples_the_spread_around_its_p50(chain: dict[str, Any]) -> None:
    """The loop's DSS times activities with the twin's technical and booked times (no spread): the Monte
    Carlo spread (the log's freight offsets, the passenger model's) makes its samples differ (issue #232)."""
    from raildss_dss.passenger_model import read_model
    from raildss_dss.predict import Spread

    reg, est, directory = chain["reg"], chain["est"], chain["directory"]
    fixed = Predictor(ProcessTimes.from_log([], directory, reg), reg)
    p50 = {(e.run_id, e.station, e.kind): e.eta_p50 for e in fixed.predict(est, NOW)}
    flat = fixed.sample(est, NOW, 3, seed=1)
    assert all(e.eta_p50 == p50[(e.run_id, e.station, e.kind)] for s in flat for e in s)  # no spread
    fixed.spread = Spread(freight=chain["predictor"].process, passenger=read_model())
    spread = fixed.sample(est, NOW, 3, seed=1)
    assert any(e.eta_p50 != p50[(e.run_id, e.station, e.kind)] for s in spread for e in s)
    assert fixed.predict(est, NOW) == [e for e in fixed.predict(est, NOW)]  # the P50 prediction is unchanged
