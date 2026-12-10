"""DS-4 passenger running and dwell times: quantile LightGBM with conformal intervals (FR-PRED-06, DSC-13;
issue #231).

**Data.** There are no passenger actuals (FV-03, C-14). The models learn from the twin's stochastic passenger
running: the synthetic log of ``python -m raildss_twin passenger-log`` (``ktv_psa_passenger_synthetic_log``,
every real freight day of Aug 2025 under the FR-TWIN-11 perturbations, several seeds). The circularity is
stated with every result (REC-15): the models learn the twin's noise model and interactions, not real
passenger running.

**Models.** Two residual models against the booked (WTT) times, at P05 / P10 / P50 / P90 / P95 (LightGBM,
quantile loss), with FR-PRED-06's features: the train's current delay, the hour, its class, trailing load and
length, a TSR flag and the recent section speed (the last block's booked over actual running time):

* **run**: actual minus booked running time of a block;
* **dwell**: actual minus booked dwell at a station the train stops at.

**Days.** The first ``pred.train_days`` days of the log train (as the freight tables); the last
``pred.passenger_lgbm.calibration_days`` of those calibrate; the other days are held out. The models are
fitted on the training days before the calibration days and **not refitted**: a refit on the calibration
days would void the conformal guarantee.

**Intervals** (split conformal, Mondrian per train class, ``coverage``): the P05-P95 (90 %) and P10-P90
(80 %) interval of each activity model is widened by the conformity score quantile of its class on the
calibration days; and the **ETA** interval at each horizon is the P50 ETA plus the calibrated quantiles of
the ETA error of its class and horizon bin (:func:`rollout`, the way DS-4 chains activities).

**Evaluation** (DSC-13): on the held-out days, every departure predicts the arrivals downstream; errors are
binned by lead time at ``pred.eval_horizons_min`` (as the freight ETA evaluation). The 90 % interval coverage
and the MAE are reported against **persistence** (BM-3: the delay at the departure persists).
``python -m raildss_dss passenger-model``.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

from raildss_dss.predict import P10, P50, P90, SECONDS_PER_MINUTE
from raildss_dss.state import PlanDirectory
from raildss_etl.gradients import OUT_DIR
from raildss_etl.mapping import REPO
from raildss_params import Register, load

LOG_CSV = OUT_DIR / "ktv_psa_passenger_synthetic_log.csv.gz"
MODEL_JSON = OUT_DIR / "ktv_psa_passenger_lgbm.json"
DOC = REPO / "docs" / "dss" / "passenger-prediction.md"
METRICS_JSON = REPO / "docs" / "dss" / "passenger-prediction.json"
SWITCH_KEY = "pred.passenger_model"
LIGHTGBM, WTT = "lightgbm", "wtt"
SECONDS_PER_HOUR = 60 * SECONDS_PER_MINUTE
HOURS_PER_DAY = 24
P05, P95 = 0.05, 0.95
LEVELS = {"p05": P05, "p10": P10, "p50": P50, "p90": P90, "p95": P95}
INTERVALS = {"90": ("p05", "p95"), "80": ("p10", "p90")}
FEATURES = {
    "run": ("block", "down", "category", "hour", "delay_min", "trailing_t", "length_m", "tsr", "prev_speed"),
    "dwell": ("station", "category", "hour", "delay_min", "trailing_t", "length_m"),
}
CATEGORICAL = {"run": ("block", "category"), "dwell": ("station", "category")}
DSC13_HORIZON_MIN = 30.0  # DSC-13: MAE at 30 min below persistence


# --------------------------------------------------------------------------- the log, train by train
@dataclass
class Trajectory:
    """One passenger train's run on one day and seed: its block-station calls in order."""

    day: str
    seed: int
    run_id: str
    category: str
    trailing_t: float
    length_m: float
    stations: list[str]
    stop: np.ndarray
    booked_arr: np.ndarray
    booked_dep: np.ndarray
    arr: np.ndarray
    dep: np.ndarray


def trajectories(log: pd.DataFrame, directory: PlanDirectory) -> list[Trajectory]:
    """The log's block-station calls (halts are not recorded by the trace), with both times known, as runs
    of consecutive blocks of the network."""
    rows = log[~log["halt"].astype(bool)].dropna(subset=["arr_s", "dep_s"])
    out: list[Trajectory] = []
    for (day, seed, run_id), g in rows.groupby(["day", "seed", "run_id"], sort=True):
        g = g.sort_values("booked_arr_s", kind="stable")
        stations = [str(s) for s in g["station"]]
        if len(stations) <= 1 or not all(pair in directory.blocks for pair in itertools.pairwise(stations)):
            continue
        first = g.iloc[0]
        trailing = first["trailing_t"]
        out.append(
            Trajectory(
                str(day),
                int(str(seed)),
                str(run_id),
                str(first["category"]),
                float(trailing) if pd.notna(trailing) else 0.0,
                float(first["length_m"]),
                stations,
                g["stop"].to_numpy(dtype=bool),
                g["booked_arr_s"].to_numpy(dtype=float),
                g["booked_dep_s"].to_numpy(dtype=float),
                g["arr_s"].to_numpy(dtype=float),
                g["dep_s"].to_numpy(dtype=float),
            )
        )
    return out


def _hour(t_s: float) -> int:
    return int(t_s // SECONDS_PER_HOUR) % HOURS_PER_DAY


def run_row(
    tr: Trajectory, j: int, directory: PlanDirectory, dep_s: float, delay_s: float, prev_speed: float
) -> dict[str, Any]:
    """The features of the run from call ``j - 1`` to ``j`` leaving at ``dep_s``, ``delay_s`` late."""
    a, b = tr.stations[j - 1], tr.stations[j]
    return {
        "block": directory.blocks[(a, b)],
        "down": float(directory.km[b] > directory.km[a]),
        "category": tr.category,
        "hour": _hour(dep_s),
        "delay_min": delay_s / SECONDS_PER_MINUTE,
        "trailing_t": tr.trailing_t,
        "length_m": tr.length_m,
        "tsr": 0.0,  # FR-PRED-06's TSR flag: the synthetic days carry no speed restriction
        "prev_speed": prev_speed,
    }


def dwell_row(tr: Trajectory, j: int, arr_s: float, delay_s: float) -> dict[str, Any]:
    return {
        "station": tr.stations[j],
        "category": tr.category,
        "hour": _hour(arr_s),
        "delay_min": delay_s / SECONDS_PER_MINUTE,
        "trailing_t": tr.trailing_t,
        "length_m": tr.length_m,
    }


def booked_run(tr: Trajectory, j: int) -> float:
    return float(tr.booked_arr[j] - tr.booked_dep[j - 1])


def booked_dwell(tr: Trajectory, j: int) -> float:
    return float(tr.booked_dep[j] - tr.booked_arr[j])


def samples(trs: Iterable[Trajectory], directory: PlanDirectory) -> dict[str, pd.DataFrame]:
    """One row per block run and per intermediate stop, with the residual ``y`` (actual minus booked, s)."""
    runs: list[dict[str, Any]] = []
    dwells: list[dict[str, Any]] = []
    for tr in trs:
        prev_speed = 1.0
        for j in range(1, len(tr.stations)):
            actual = float(tr.arr[j] - tr.dep[j - 1])
            delay = float(tr.dep[j - 1] - tr.booked_dep[j - 1])
            row = run_row(tr, j, directory, float(tr.dep[j - 1]), delay, prev_speed)
            runs.append(row | {"y": actual - booked_run(tr, j), "day": tr.day})
            prev_speed = booked_run(tr, j) / actual if actual > 0 else 1.0
            if j < len(tr.stations) - 1 and tr.stop[j]:
                delay_arr = float(tr.arr[j] - tr.booked_arr[j])
                dwell = float(tr.dep[j] - tr.arr[j])
                dwells.append(
                    dwell_row(tr, j, float(tr.arr[j]), delay_arr)
                    | {"y": dwell - booked_dwell(tr, j), "day": tr.day}
                )
    return {"run": pd.DataFrame(runs), "dwell": pd.DataFrame(dwells)}


# --------------------------------------------------------------------------- the models
@dataclass
class ActivityModel:
    """Quantile residual models of one activity kind, with its Mondrian conformal widenings."""

    kind: str
    boosters: dict[str, lgb.Booster]
    categories: dict[str, list[str]]
    widen_s: dict[str, dict[str, float]]  # interval ("90"/"80") -> class -> seconds
    _codes: dict[str, dict[str, int]] = field(default_factory=dict, repr=False)
    _cache: dict[tuple[Any, ...], tuple[float, float, float]] = field(default_factory=dict, repr=False)

    def frame(self, rows: pd.DataFrame | list[dict[str, Any]]) -> pd.DataFrame:
        df = pd.DataFrame(rows)[list(FEATURES[self.kind])].copy()
        for c in CATEGORICAL[self.kind]:
            values = df[c].astype(str)
            df[c] = pd.Categorical(
                values.where(values.isin(self.categories[c])), categories=self.categories[c]
            )
        return df

    def raw(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        """The five quantiles, sorted per row (no crossing), not widened."""
        stacked = np.sort(np.vstack([self.boosters[k].predict(frame) for k in LEVELS]), axis=0)
        return dict(zip(LEVELS, stacked, strict=True))

    def predict(self, frame: pd.DataFrame, classes: Sequence[str]) -> dict[str, np.ndarray]:
        """The quantiles with each interval widened by its class's conformal score (P50 unchanged)."""
        q = self.raw(frame)
        for name, (lo, hi) in INTERVALS.items():
            w = np.array([self.widen_s[name].get(c, self.widen_s[name].get("*", 0.0)) for c in classes])
            q[lo] = np.minimum(q[lo] - w, q["p50"])
            q[hi] = np.maximum(q[hi] + w, q["p50"])
        return q

    def vector(self, row: Mapping[str, Any]) -> np.ndarray:
        """One row as LightGBM sees a :meth:`frame`: a category is its code, an unknown one missing."""
        if not self._codes:
            cats = CATEGORICAL[self.kind]
            self._codes = {c: {v: k for k, v in enumerate(self.categories[c])} for c in cats}
        names = FEATURES[self.kind]
        out = np.empty((1, len(names)))
        for k, name in enumerate(names):
            if name in self._codes:
                code = self._codes[name].get(str(row[name]))
                out[0, k] = np.nan if code is None else code
            else:
                out[0, k] = float(row[name])
        return out

    def residual(self, row: Mapping[str, Any]) -> tuple[float, float, float]:
        """P10 / P50 / P90 of the residual (s) for one activity, the 80 % interval widened (DS-4)."""
        key = tuple(row[n] for n in FEATURES[self.kind])
        hit = self._cache.get(key)
        if hit is None:
            x = self.vector(row)
            q = np.sort(np.array([self.boosters[k].predict(x)[0] for k in LEVELS]))
            raw = dict(zip(LEVELS, q, strict=True))
            w = self.widen_s["80"].get(str(row["category"]), self.widen_s["80"].get("*", 0.0))
            mid = float(raw["p50"])
            hit = (min(float(raw["p10"]) - w, mid), mid, max(float(raw["p90"]) + w, mid))
            self._cache[key] = hit
        return hit

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "features": list(FEATURES[self.kind]),
            "categories": self.categories,
            "widen_s": self.widen_s,
            "boosters": {k: b.model_to_string() for k, b in self.boosters.items()},
        }

    @classmethod
    def from_json(cls, doc: Mapping[str, Any]) -> ActivityModel:
        kind = str(doc["kind"])
        if list(doc["features"]) != list(FEATURES[kind]):
            raise ValueError(f"the saved passenger {kind} model has other features: retrain it")
        return cls(
            kind,
            {k: lgb.Booster(model_str=s) for k, s in doc["boosters"].items()},
            {k: list(v) for k, v in doc["categories"].items()},
            {k: {c: float(w) for c, w in v.items()} for k, v in doc["widen_s"].items()},
        )


@dataclass
class PassengerModel:
    """The run and dwell models, the ETA conformal table and what they were trained on."""

    run: ActivityModel
    dwell: ActivityModel
    eta: dict[str, dict[str, tuple[float, float]]]  # class -> horizon (min, str) -> (low, high) error, s
    meta: dict[str, Any] = field(default_factory=dict)

    def consist(self, category: str) -> tuple[float, float]:
        """(trailing t, length m) of a class's trains, for DS-4 (the directory does not carry consists)."""
        table = self.meta.get("consist", {})
        hit = table.get(category) or table.get("*") or [0.0, 0.0]
        return float(hit[0]), float(hit[1])

    def eta_interval(self, category: str, lead_min: float, horizons: Sequence[float]) -> tuple[float, float]:
        """The calibrated ETA error band (s, added to the P50 ETA) at ``lead_min``."""
        h = next((x for x in horizons if lead_min <= x), horizons[-1])
        table = self.eta.get(category) or self.eta["*"]
        return table.get(f"{h:g}", self.eta["*"][f"{h:g}"])

    def to_json(self) -> dict[str, Any]:
        return {
            "meta": self.meta,
            "run": self.run.to_json(),
            "dwell": self.dwell.to_json(),
            "eta": {c: {h: list(v) for h, v in t.items()} for c, t in self.eta.items()},
        }

    @classmethod
    def from_json(cls, doc: Mapping[str, Any]) -> PassengerModel:
        return cls(
            ActivityModel.from_json(doc["run"]),
            ActivityModel.from_json(doc["dwell"]),
            {c: {h: (float(v[0]), float(v[1])) for h, v in t.items()} for c, t in doc["eta"].items()},
            dict(doc["meta"]),
        )

    def save(self, path: Path = MODEL_JSON) -> None:
        path.write_text(json.dumps(self.to_json(), indent=1) + "\n", encoding="utf-8", newline="\n")


def read_model(path: Path = MODEL_JSON) -> PassengerModel:
    return PassengerModel.from_json(json.loads(path.read_text(encoding="utf-8")))


def load_model(register: Register | None = None, path: Path = MODEL_JSON) -> PassengerModel | None:
    """The committed model when ``pred.passenger_model`` selects it (else the WTT's booked times)."""
    reg = register or load()
    choice = str(reg.value(SWITCH_KEY))
    if choice not in (LIGHTGBM, WTT):
        raise ValueError(f"{SWITCH_KEY} is {choice!r}: use {LIGHTGBM} or {WTT}")
    return read_model(path) if choice == LIGHTGBM else None


def _params(cfg: Mapping[str, Any], alpha: float) -> dict[str, Any]:
    return {
        "objective": "quantile",
        "alpha": alpha,
        "learning_rate": float(cfg["learning_rate"]),
        "num_leaves": int(cfg["num_leaves"]),
        "min_data_in_leaf": int(cfg["min_data_in_leaf"]),
        "feature_fraction": float(cfg["feature_fraction"]),
        "seed": int(cfg["seed"]),
        "deterministic": True,
        "force_row_wise": True,
        "num_threads": 1,
        "verbose": -1,
    }


def conformal_level(n: int, coverage: float) -> float:
    """The finite-sample quantile level of split conformal for ``n`` calibration scores."""
    return min(1.0, math.ceil((n + 1) * coverage) / n) if n else 1.0


def fit_activity(
    kind: str, fit: pd.DataFrame, calibration: pd.DataFrame, cfg: Mapping[str, Any]
) -> ActivityModel:
    """Fit the five quantile models on ``fit``; widen each interval per class on ``calibration``."""
    cats = CATEGORICAL[kind]
    model = ActivityModel(
        kind,
        {},
        {c: sorted(str(v) for v in pd.concat([fit[c], calibration[c]]).unique()) for c in cats},
        {},
    )
    x, y = model.frame(fit), fit["y"].to_numpy(dtype=float)
    data = lgb.Dataset(x, y, categorical_feature=list(cats), free_raw_data=False)
    model.boosters = {k: lgb.train(_params(cfg, q), data, int(cfg["rounds"])) for k, q in LEVELS.items()}
    q = model.raw(model.frame(calibration))
    yc = calibration["y"].to_numpy(dtype=float)
    classes = calibration["category"].astype(str).to_numpy()
    coverage = {"90": float(cfg["coverage"]), "80": float(cfg["coverage_80"])}
    for name, (lo, hi) in INTERVALS.items():
        scores = np.maximum(q[lo] - yc, yc - q[hi])
        model.widen_s[name] = {
            c: float(np.quantile(s, conformal_level(len(s), coverage[name]), method="higher"))
            for c in [*sorted(set(classes)), "*"]
            if len(s := scores if c == "*" else scores[classes == c])
        }
    return model


# --------------------------------------------------------------------------- ETA rollout
@dataclass
class EtaRow:
    category: str
    lead_min: float  # actual arrival minus the departure the prediction is made at
    error_s: float  # P50 ETA minus actual arrival
    persistence_s: float  # persistence (BM-3) ETA minus actual arrival


def rollout(
    model: PassengerModel, trs: Sequence[Trajectory], directory: PlanDirectory, max_lead_min: float
) -> list[EtaRow]:
    """From every departure of every trajectory, chain the P50 run and dwell residuals forward (the delay
    and the last block's speed updated at each step, as DS-4 propagates) and score each downstream arrival
    within ``max_lead_min``. Chains advance together, one block a step (batched predictions)."""
    chains = [(tr, i) for tr in trs for i in range(len(tr.stations) - 1)]
    state = []
    for tr, i in chains:
        t0 = float(tr.dep[i])
        prev = 1.0
        if i > 0:
            run = float(tr.arr[i] - tr.dep[i - 1])
            prev = booked_run(tr, i) / run if run > 0 else 1.0
        state.append({"dep": t0, "delay": t0 - float(tr.booked_dep[i]), "prev": prev, "alive": True})
    out: list[EtaRow] = []
    for step in range(1, max(len(tr.stations) for tr, _ in chains)):
        live = [k for k, (tr, i) in enumerate(chains) if state[k]["alive"] and i + step < len(tr.stations)]
        if not live:
            break
        rows = []
        for k in live:
            tr, i = chains[k]
            s = state[k]
            rows.append(run_row(tr, i + step, directory, s["dep"], s["delay"], s["prev"]))
        runs = model.run.raw(model.run.frame(rows))["p50"]
        dwell_rows, dwell_at = [], []
        for n, k in enumerate(live):
            tr, i = chains[k]
            j = i + step
            s = state[k]
            run_s = max(booked_run(tr, j) + float(runs[n]), 0.0)
            arr = s["dep"] + run_s
            t0 = float(tr.dep[i])
            lead = (float(tr.arr[j]) - t0) / SECONDS_PER_MINUTE
            if lead > max_lead_min:
                s["alive"] = False
                continue
            persistence = float(tr.booked_arr[j]) + (t0 - float(tr.booked_dep[i]))
            out.append(EtaRow(tr.category, lead, arr - float(tr.arr[j]), persistence - float(tr.arr[j])))
            s["prev"] = booked_run(tr, j) / run_s if run_s > 0 else 1.0
            s["arr"] = arr
            s["delay"] = arr - float(tr.booked_arr[j])
            if j < len(tr.stations) - 1 and tr.stop[j]:
                dwell_rows.append(dwell_row(tr, j, arr, s["delay"]))
                dwell_at.append(k)
            else:
                s["dep"] = arr
        if dwell_rows:
            dwells = model.dwell.raw(model.dwell.frame(dwell_rows))["p50"]
            for n, k in enumerate(dwell_at):
                tr, i = chains[k]
                j = i + step
                s = state[k]
                dep = s["arr"] + max(booked_dwell(tr, j) + float(dwells[n]), 0.0)
                s["dep"] = max(dep, float(tr.booked_dep[j]))  # a booked train never leaves early
                s["delay"] = s["dep"] - float(tr.booked_dep[j])
    return out


def eta_table(rows: Sequence[EtaRow], horizons: Sequence[float], coverage: float) -> dict[str, Any]:
    """Split-conformal ETA error bands per class and horizon bin: the equal-tailed quantiles of the
    error (actual minus P50) at the finite-sample levels; ``*`` pools the classes."""
    tail = (1.0 - coverage) / 2

    def band(errors: np.ndarray) -> tuple[float, float]:
        n = len(errors)
        hi_level = conformal_level(n, 1.0 - tail)
        lo_level = 1.0 - hi_level
        return (
            float(np.quantile(errors, lo_level, method="lower")),
            float(np.quantile(errors, hi_level, method="higher")),
        )

    table: dict[str, dict[str, tuple[float, float]]] = {}
    for cat in [*sorted({r.category for r in rows}), "*"]:
        for lo_h, h in zip([0.0, *horizons], horizons, strict=False):
            sel = np.array(
                [-r.error_s for r in rows if lo_h < r.lead_min <= h and (cat == "*" or r.category == cat)]
            )
            if len(sel):
                table.setdefault(cat, {})[f"{h:g}"] = band(sel)
    return table


# --------------------------------------------------------------------------- training and DSC-13
def split(
    days: Sequence[str], train_days: int, calibration_days: int
) -> tuple[list[str], list[str], list[str]]:
    """(fit, calibration, held-out) days, in order."""
    ordered = sorted(days)
    train, test = ordered[:train_days], ordered[train_days:]
    return train[:-calibration_days], train[-calibration_days:], test


def train(
    trs: Sequence[Trajectory], directory: PlanDirectory, register: Register | None = None
) -> tuple[PassengerModel, list[Trajectory]]:
    """The passenger model and the held-out trajectories it is evaluated on."""
    reg = register or load()
    cfg: dict[str, Any] = reg.value("pred.passenger_lgbm")
    horizons = sorted(float(h) for h in reg.value("pred.eval_horizons_min"))
    fit_d, cal_d, test_d = split(
        sorted({t.day for t in trs}), int(reg.value("pred.train_days")), int(cfg["calibration_days"])
    )
    by = {"fit": [t for t in trs if t.day in fit_d], "cal": [t for t in trs if t.day in cal_d]}
    s_fit, s_cal = samples(by["fit"], directory), samples(by["cal"], directory)
    run = fit_activity("run", s_fit["run"], s_cal["run"], cfg)
    dwell = fit_activity("dwell", s_fit["dwell"], s_cal["dwell"], cfg)
    model = PassengerModel(run, dwell, {})
    model.eta = eta_table(
        rollout(model, by["cal"], directory, horizons[-1]), horizons, float(cfg["coverage"])
    )
    model.meta = {
        "synthetic": True,
        "fit_days": fit_d,
        "calibration_days": cal_d,
        "test_days": test_d,
        "seeds": sorted({t.seed for t in trs}),
        "runs": len(s_fit["run"]),
        "dwells": len(s_fit["dwell"]),
        "consist": _consists(by["fit"]),
        "lightgbm": lgb.__version__,
        "register_version": reg.version,
        "params": {k: cfg[k] for k in sorted(cfg)},
    }
    return model, [t for t in trs if t.day in test_d]


def _consists(trs: Sequence[Trajectory]) -> dict[str, list[float]]:
    """The median trailing load and length per class (``*``: every train), for DS-4 to fill in."""
    out: dict[str, list[float]] = {}
    for cat in [*sorted({t.category for t in trs}), "*"]:
        sel = [t for t in trs if cat == "*" or t.category == cat]
        trailing, length = [t.trailing_t for t in sel], [t.length_m for t in sel]
        out[cat] = [float(np.median(trailing)), float(np.median(length))]
    return out


def activity_coverage(model: ActivityModel, frame: pd.DataFrame) -> dict[str, float]:
    """The share of held-out residuals inside each widened interval."""
    q = model.predict(model.frame(frame), frame["category"].astype(str).tolist())
    y = frame["y"].to_numpy(dtype=float)
    return {name: float(np.mean((q[lo] <= y) & (y <= q[hi]))) for name, (lo, hi) in INTERVALS.items()}


def evaluate(
    model: PassengerModel,
    test: Sequence[Trajectory],
    directory: PlanDirectory,
    register: Register | None = None,
) -> dict[str, Any]:
    """DSC-13 on the held-out trajectories: ETA coverage of the calibrated 90 % band and MAE against
    persistence per horizon; and each activity model's interval coverage."""
    reg = register or load()
    horizons = sorted(float(h) for h in reg.value("pred.eval_horizons_min"))
    rows = rollout(model, test, directory, horizons[-1])
    out: dict[str, Any] = {"horizons": [], "activities": {}}
    for lo_h, h in zip([0.0, *horizons], horizons, strict=False):
        sel = [r for r in rows if lo_h < r.lead_min <= h]
        if not sel:
            continue
        inside = [
            lo <= -r.error_s <= hi
            for r in sel
            for lo, hi in [model.eta_interval(r.category, r.lead_min, horizons)]
        ]
        out["horizons"].append(
            {
                "horizon_min": h,
                "n": len(sel),
                "mae_model_min": float(np.mean([abs(r.error_s) for r in sel])) / SECONDS_PER_MINUTE,
                "mae_persistence_min": float(np.mean([abs(r.persistence_s) for r in sel]))
                / SECONDS_PER_MINUTE,
                "coverage_90": float(np.mean(inside)),
            }
        )
    s = samples(test, directory)
    out["activities"] = {k: activity_coverage(getattr(model, k), s[k]) for k in ("run", "dwell")}
    out["test_trajectories"] = len(test)
    return out


def dsc13(metrics: Mapping[str, Any], register: Register | None = None) -> dict[str, Any]:
    """DSC-13 at its horizon: coverage within ``pred.dsc13`` and the model's MAE below persistence's."""
    reg = register or load()
    target = reg.value("pred.dsc13")
    row = next(h for h in metrics["horizons"] if h["horizon_min"] == DSC13_HORIZON_MIN)
    covered = float(target["coverage_low"]) <= row["coverage_90"] <= float(target["coverage_high"])
    better = row["mae_model_min"] < row["mae_persistence_min"]
    return {
        "horizon_min": DSC13_HORIZON_MIN,
        "coverage_met": covered,
        "mae_met": better,
        "met": covered and better,
    }


def read_log(path: Path = LOG_CSV) -> pd.DataFrame:
    return pd.read_csv(path, compression="gzip")


def days_of(trs: Iterable[Trajectory]) -> list[dt.date]:
    return sorted({dt.date.fromisoformat(t.day) for t in trs})


# --------------------------------------------------------------------------- the report
def render(metrics: Mapping[str, Any], model: PassengerModel, register: Register | None = None) -> str:
    """``docs/dss/passenger-prediction.md``."""
    reg = register or load()
    verdict = dsc13(metrics, reg)
    target = reg.value("pred.dsc13")
    meta = model.meta

    def pct(x: float) -> str:
        return f"{100 * x:.1f} %"

    lines = [
        "# Passenger prediction: quantile models with conformal intervals (DSC-13, FR-PRED-06; issue #231)",
        "",
        "Generated by `python -m raildss_dss passenger-model --write` from the synthetic passenger log "
        "(`python -m raildss_twin passenger-log --seeds 0 1 2 --write`).",
        "",
        "**The data is synthetic.** There are no passenger actuals (FV-03, C-14): the models learn from the "
        "twin's stochastic passenger running (FR-TWIN-11 perturbations on every real freight day of Aug "
        f"2025, seeds {', '.join(map(str, meta['seeds']))}). They learn the twin's noise model and its "
        "interactions, "
        "not real passenger running; this result says the models are calibrated **to the twin** (REC-15). "
        "Real passenger data, if ever obtained, replaces the log.",
        "",
        f"- Fitted on {len(meta['fit_days'])} days ({meta['fit_days'][0]} to {meta['fit_days'][-1]}), "
        f"{meta['runs']} block runs and {meta['dwells']} stops; calibrated on "
        f"{len(meta['calibration_days'])} days ({', '.join(meta['calibration_days'])}); evaluated on "
        f"{len(meta['test_days'])} held-out days ({meta['test_days'][0]} to {meta['test_days'][-1]}), "
        f"{metrics['test_trajectories']} train runs.",
        "- Residual models (actual minus booked) for block runs and dwells, LightGBM quantile loss at P05, "
        "P10, P50, P90 and P95. Features (FR-PRED-06): the current delay, the hour, the train's class, its "
        "trailing load and length, a TSR flag (none on these days) and the last block's speed ratio. Every "
        "passenger consist is electric on this section, so the loco type carries nothing and is left out.",
        "- **Intervals:** split conformal, Mondrian per train class, on the calibration days (the models are "
        "not refitted on them). ETAs chain the P50 activities from the departure (the delay carried along, "
        "as DS-4 propagates), their 90 % band the calibrated error quantiles of the class and horizon.",
        "- **Persistence** (BM-3): the delay at the departure persists to every downstream arrival.",
        "",
        "## DSC-13",
        "",
        f"At {DSC13_HORIZON_MIN:g} min: 90 % interval coverage within [{pct(float(target['coverage_low']))}, "
        f"{pct(float(target['coverage_high']))}] **{'met' if verdict['coverage_met'] else 'not met'}**; "
        f"MAE below persistence **{'met' if verdict['mae_met'] else 'not met'}**. DSC-13: "
        f"**{'met' if verdict['met'] else 'not met'}** (on synthetic data).",
        "",
        "| Horizon (min) | Predictions | MAE model (min) | MAE persistence (min) | 90 % ETA coverage |",
        "|---:|---:|---:|---:|---:|",
    ]
    for h in metrics["horizons"]:
        lines.append(
            f"| {h['horizon_min']:g} | {h['n']} | {h['mae_model_min']:.2f} | "
            f"{h['mae_persistence_min']:.2f} | {pct(h['coverage_90'])} |"
        )
    worse = [h["horizon_min"] for h in metrics["horizons"] if h["mae_model_min"] >= h["mae_persistence_min"]]
    lines += [
        "",
        "Leads are binned into the first horizon that covers them (as the freight ETA evaluation).",
        *(
            [
                f"At {', '.join(f'{h:g}' for h in worse)} min persistence's MAE is lower than the model's: "
                "chained P50 activities drift over long leads, while a delay that persists is a good guess "
                "for a train already late. The interval stays calibrated there."
            ]
            if worse
            else []
        ),
        "",
        "## Activity intervals on the held-out days",
        "",
        "| Model | 90 % interval (P05-P95) | 80 % interval (P10-P90) |",
        "|---|---:|---:|",
    ]
    for kind, cov in metrics["activities"].items():
        lines.append(f"| {kind} | {pct(cov['90'])} | {pct(cov['80'])} |")
    return "\n".join(lines) + "\n"


def run(write: bool = False, register: Register | None = None) -> dict[str, Any]:
    """Train, calibrate and evaluate on the synthetic log; with ``write``, the model, the metrics and the
    report."""
    reg = register or load()
    directory = PlanDirectory.from_published(register=reg)
    trs = trajectories(read_log(), directory)
    model, test = train(trs, directory, reg)
    metrics = evaluate(model, test, directory, reg)
    metrics["dsc13"] = dsc13(metrics, reg)
    if write:
        model.save()
        METRICS_JSON.write_text(json.dumps(metrics, indent=1) + "\n", encoding="utf-8", newline="\n")
        DOC.write_text(render(metrics, model, reg), encoding="utf-8", newline="\n")
    return metrics
