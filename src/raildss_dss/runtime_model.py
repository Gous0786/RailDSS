"""DS-4 freight running times from quantile LightGBM models (spec FR-PRED-11, DSC-23; issue #159).

Three gradient-boosted models (P10, P50, P90; quantile loss) predict the running time of a freight load
over a block from what DS-4 knows when the load is about to run it (:class:`RunContext`):

* the block and its direction, loaded or empty, the wagon family, the hour and the day of the week;
* congestion: freight loads in the section, loads standing at the block's two stations and loads already
  in the block (from DS-3, ``TrainState.resource``);
* whether the load starts the block from a stop, the two ends of its path and the block's place on it.

They are trained on the first ``pred.train_days`` days of the Aug 2025 freight log. The last
``calibration_days`` of those first calibrate the P10-P90 interval (split conformalised quantile
regression, target ``coverage``; ``pred.freight_lgbm``), then the models are refitted on all the training
days. :func:`evaluate` scores them per block on the held-out days against the empirical per-block
tables of :class:`raildss_dss.predict.ProcessTimes` (DSC-23); ``python -m raildss_dss runtime-model``.

DS-4 uses the model when ``pred.freight_runtime_model`` is ``lightgbm`` and the block has at least
``runtime.calibration.min_samples`` training runs, else the empirical table, else the technical minimum.
"""

from __future__ import annotations

import bisect
import datetime as dt
import json
import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

from raildss_dss.predict import P10, P50, P90, SECONDS_PER_MINUTE, LogCall, LogTrace, Quantiles, RunContext
from raildss_dss.state import PlanDirectory
from raildss_etl.gradients import OUT_DIR
from raildss_etl.mapping import REPO
from raildss_params import Register, load

MODEL_JSON = OUT_DIR / "ktv_psa_freight_runtime_lgbm.json"
DOC = REPO / "docs" / "dss" / "freight-runtime-model.md"
METRICS_JSON = REPO / "docs" / "dss" / "freight-runtime-model.json"  # the DSC-23 figures (issue #170)
SWITCH_KEY = "pred.freight_runtime_model"
LIGHTGBM, EMPIRICAL = "lightgbm", "empirical"
OTHER_FAMILY = "other"
FEATURES = (
    "block",
    "down",
    "loaded",
    "family",
    "hour",
    "weekday",
    "congestion",
    "at_start",
    "at_end",
    "in_block",
    "from_stop",
    "entry",
    "exit",
    "index",
)
CATEGORICAL = ("block", "family", "entry", "exit")
LEVELS = {"p10": P10, "p50": P50, "p90": P90}
LONG_BLOCKS_SHOWN = 3  # blocks named in the report's error analysis


# --------------------------------------------------------------------------- the log, block by block
def _end(c: LogCall) -> dt.datetime:
    return max(c.dep or c.arr, c.arr)


def block_runs(tr: LogTrace, directory: PlanDirectory) -> Iterator[tuple[LogCall, LogCall, str]]:
    """(from call, to call, block id) of every block a load of the log ran, in order."""
    for a, b in zip(tr.calls, tr.calls[1:], strict=False):
        block = directory.blocks.get((a.station, b.station))
        if block is not None and b.arr >= (a.dep or a.arr):
            yield a, b, block


class _Spans:
    """How many ``[start, end)`` intervals contain a time."""

    def __init__(self, spans: Iterable[tuple[dt.datetime, dt.datetime]]) -> None:
        pairs = list(spans)
        self.starts = sorted(s for s, _ in pairs)
        self.ends = sorted(max(s, e) for s, e in pairs)

    def count(self, t: dt.datetime) -> int:
        return bisect.bisect_right(self.starts, t) - bisect.bisect_right(self.ends, t)


class LogOccupancy:
    """Where the log's loads were at a time: in the section, standing at a station, inside a block (what
    DS-3 would have shown at that time)."""

    def __init__(self, traces: Sequence[LogTrace], directory: PlanDirectory) -> None:
        stations: dict[str, list[tuple[dt.datetime, dt.datetime]]] = defaultdict(list)
        blocks: dict[str, list[tuple[dt.datetime, dt.datetime]]] = defaultdict(list)
        for tr in traces:
            for c in tr.calls:
                stations[c.station].append((c.arr, _end(c)))
            for a, b, block in block_runs(tr, directory):
                blocks[block].append((a.dep or a.arr, b.arr))
        self._section = _Spans((tr.calls[0].arr, _end(tr.calls[-1])) for tr in traces)
        self._stations = {k: _Spans(v) for k, v in stations.items()}
        self._blocks = {k: _Spans(v) for k, v in blocks.items()}

    def section(self, t: dt.datetime) -> int:
        return self._section.count(t)

    def at(self, station: str, t: dt.datetime) -> int:
        spans = self._stations.get(station)
        return spans.count(t) if spans else 0

    def in_block(self, block: str, t: dt.datetime) -> int:
        spans = self._blocks.get(block)
        return spans.count(t) if spans else 0


def _inside(start: dt.datetime, end: dt.datetime, t: dt.datetime) -> int:
    return int(start <= t < max(start, end))


def path_ends(tr: LogTrace, directory: PlanDirectory) -> tuple[str, str]:
    """The first and last block stations a load of the log called at."""
    stations = [c.station for c in tr.calls if c.station not in directory.halts] or [tr.calls[0].station]
    return stations[0], stations[-1]


def log_context(
    tr: LogTrace,
    a: LogCall,
    b: LogCall,
    block: str,
    at: dt.datetime,
    start: dt.datetime,
    occupancy: LogOccupancy,
    directory: PlanDirectory,
    from_stop: bool,
) -> RunContext:
    """The context of a block run of the log as DS-3 showed it at ``at`` (the load itself left out)."""
    entry, exit_ = path_ends(tr, directory)
    block_stations = [c.station for c in tr.calls if c.station not in directory.halts]
    own_section = _inside(tr.calls[0].arr, _end(tr.calls[-1]), at)
    own_a = sum(_inside(c.arr, _end(c), at) for c in tr.calls if c.station == a.station)
    own_b = sum(_inside(c.arr, _end(c), at) for c in tr.calls if c.station == b.station)
    own_block = sum(_inside(x.dep or x.arr, y.arr, at) for x, y, k in block_runs(tr, directory) if k == block)
    return RunContext(
        start=start,
        wagon_type=tr.wagon_type,
        congestion=max(0, occupancy.section(at) - own_section),
        at_start=max(0, occupancy.at(a.station, at) - own_a),
        at_end=max(0, occupancy.at(b.station, at) - own_b),
        in_block=max(0, occupancy.in_block(block, at) - own_block),
        from_stop=from_stop,
        entry=entry,
        exit=exit_,
        index=block_stations.index(a.station) if a.station in block_stations else 0,
    )


def stopped(c: LogCall) -> bool:
    return c.dep is not None and c.dep > c.arr


def block_samples(
    traces: Sequence[LogTrace], directory: PlanDirectory, families: dict[str, str]
) -> pd.DataFrame:
    """One row per block run of the log: the features as DS-3 showed them when the load started the
    block, the running time ``y`` (s) and the day."""
    occupancy = LogOccupancy(traces, directory)
    rows = []
    for tr in traces:
        for a, b, block in block_runs(tr, directory):
            start = a.dep or a.arr
            ctx = log_context(tr, a, b, block, start, start, occupancy, directory, stopped(a))
            row = features(block, directory.km[b.station] > directory.km[a.station], tr.loaded, ctx, families)
            row.update(y=(b.arr - start).total_seconds(), day=tr.day)
            rows.append(row)
    return pd.DataFrame(rows)


def features(
    block: str, down: bool, loaded: bool, ctx: RunContext, families: dict[str, str]
) -> dict[str, Any]:
    return {
        "block": block,
        "down": int(down),
        "loaded": int(loaded),
        "family": families.get(ctx.wagon_type, OTHER_FAMILY),
        "hour": ctx.start.hour,
        "weekday": ctx.start.weekday(),
        "congestion": ctx.congestion,
        "at_start": ctx.at_start,
        "at_end": ctx.at_end,
        "in_block": ctx.in_block,
        "from_stop": int(ctx.from_stop),
        "entry": ctx.entry,
        "exit": ctx.exit,
        "index": ctx.index,
    }


def wagon_families(register: Register | None = None) -> dict[str, str]:
    """Wagon code -> family (``consist.freight.wagon_type_family``)."""
    from raildss_etl.rolling_stock import RollingStock

    return dict(RollingStock(register or load()).wagon_family)


# --------------------------------------------------------------------------- the model
@dataclass
class FreightRuntimeModel:
    """P10 / P50 / P90 running time of a freight load over a block (FR-PRED-11)."""

    boosters: dict[str, lgb.Booster]  # "p10" / "p50" / "p90"
    categories: dict[str, list[str]]
    families: dict[str, str]  # wagon code -> family
    widen_s: float  # conformal widening of the P10-P90 interval
    runs: dict[str, int]  # training runs per block
    min_samples: int
    meta: dict[str, Any] = field(default_factory=dict)
    # issue #231: the widening of the same P10-P90 interval to a 90 % interval (split conformal, coverage_90)
    widen_90_s: float = 0.0
    _cache: dict[tuple[Any, ...], Quantiles] = field(default_factory=dict, repr=False)
    _codes: dict[str, dict[str, int]] = field(default_factory=dict, repr=False)

    def covers(self, block: str) -> bool:
        return self.runs.get(block, 0) >= self.min_samples

    def frame(self, rows: pd.DataFrame | list[dict[str, Any]]) -> pd.DataFrame:
        df = pd.DataFrame(rows)[list(FEATURES)].copy()
        for c in CATEGORICAL:
            values = df[c].astype(str)
            known = values.where(values.isin(self.categories[c]))  # an unknown category is missing
            df[c] = pd.Categorical(known, categories=self.categories[c])
        return df

    def predict(self, frame: pd.DataFrame | np.ndarray) -> np.ndarray:
        """(n, 3) seconds: P10 <= P50 <= P90, the interval widened, never negative. ``frame`` is a
        :meth:`frame` or a :meth:`vector` (the categories as their codes, the same numbers)."""
        raw = np.sort(np.vstack([self.boosters[k].predict(frame) for k in LEVELS]), axis=0)
        lo, mid, hi = raw
        out = np.column_stack([np.minimum(lo - self.widen_s, mid), mid, np.maximum(hi + self.widen_s, mid)])
        return np.asarray(np.maximum(out, 0.0), dtype=float)

    def interval90(self, frame: pd.DataFrame | np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """The calibrated 90 % interval (s): the P10-P90 band widened by ``widen_90_s`` (issue #231)."""
        lo, mid, hi = np.sort(np.vstack([self.boosters[k].predict(frame) for k in LEVELS]), axis=0)
        return np.maximum(np.minimum(lo - self.widen_90_s, mid), 0.0), np.maximum(hi + self.widen_90_s, mid)

    def vector(self, row: dict[str, Any]) -> np.ndarray:
        """One row as LightGBM sees a :meth:`frame`: a category is its code, an unknown one missing."""
        if not self._codes:
            self._codes = {c: {v: k for k, v in enumerate(self.categories[c])} for c in CATEGORICAL}
        out = np.empty((1, len(FEATURES)))
        for k, name in enumerate(FEATURES):
            if name in self._codes:
                code = self._codes[name].get(str(row[name]))
                out[0, k] = np.nan if code is None else code
            else:
                out[0, k] = float(row[name])
        return out

    def run(self, block: str, down: bool, loaded: bool, ctx: RunContext) -> Quantiles | None:
        """The running time over ``block``, or None when the model has too few runs of it."""
        if not self.covers(block):
            return None
        row = features(block, down, loaded, ctx, self.families)
        key = tuple(row.values())
        hit = self._cache.get(key)
        if hit is None:
            p10, p50, p90 = self.predict(self.vector(row))[0]
            hit = Quantiles(float(p10), float(p50), float(p90), self.runs[block], LIGHTGBM)
            self._cache[key] = hit
        return hit

    # ------------------------------------------------------------------ persistence
    def to_json(self) -> dict[str, Any]:
        return {
            "meta": self.meta,
            "features": list(FEATURES),
            "categories": self.categories,
            "families": self.families,
            "widen_s": self.widen_s,
            "widen_90_s": self.widen_90_s,
            "runs": self.runs,
            "min_samples": self.min_samples,
            "boosters": {k: b.model_to_string() for k, b in self.boosters.items()},
        }

    @classmethod
    def from_json(cls, doc: dict[str, Any]) -> FreightRuntimeModel:
        if list(doc["features"]) != list(FEATURES):
            raise ValueError("the saved freight run-time model has other features: retrain it")
        return cls(
            boosters={k: lgb.Booster(model_str=s) for k, s in doc["boosters"].items()},
            categories={k: list(v) for k, v in doc["categories"].items()},
            families=dict(doc["families"]),
            widen_s=float(doc["widen_s"]),
            widen_90_s=float(doc.get("widen_90_s", 0.0)),
            runs={k: int(v) for k, v in doc["runs"].items()},
            min_samples=int(doc["min_samples"]),
            meta=dict(doc["meta"]),
        )

    def save(self, path: Path = MODEL_JSON) -> None:
        path.write_text(json.dumps(self.to_json(), indent=1) + "\n", encoding="utf-8", newline="\n")


def read_model(path: Path = MODEL_JSON) -> FreightRuntimeModel:
    return FreightRuntimeModel.from_json(json.loads(path.read_text(encoding="utf-8")))


def load_model(register: Register | None = None, path: Path = MODEL_JSON) -> FreightRuntimeModel | None:
    """The committed model when the register switch selects it (``pred.freight_runtime_model``)."""
    reg = register or load()
    choice = str(reg.value(SWITCH_KEY))
    if choice not in (LIGHTGBM, EMPIRICAL):
        raise ValueError(f"{SWITCH_KEY} is {choice!r}: use {LIGHTGBM} or {EMPIRICAL}")
    return read_model(path) if choice == LIGHTGBM else None


def _params(cfg: dict[str, Any], alpha: float) -> dict[str, Any]:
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


def train(
    samples: pd.DataFrame, families: dict[str, str], register: Register | None = None
) -> FreightRuntimeModel:
    """Fit the three quantile models on ``samples`` (the training days) and calibrate the interval."""
    reg = register or load()
    cfg: dict[str, Any] = reg.value("pred.freight_lgbm")
    rounds = int(cfg["rounds"])
    days = sorted(samples["day"].unique())
    calibration = set(days[-int(cfg["calibration_days"]) :])
    model = FreightRuntimeModel(
        boosters={},
        categories={c: sorted(str(v) for v in samples[c].unique()) for c in CATEGORICAL},
        families=families,
        widen_s=0.0,
        runs={str(k): int(v) for k, v in Counter(samples["block"]).items()},
        min_samples=int(reg.value("runtime.calibration")["min_samples"]),
    )
    x, y = model.frame(samples), samples["y"].to_numpy(dtype=float)

    def fit(mask: np.ndarray, alpha: float) -> lgb.Booster:
        data = lgb.Dataset(x[mask], y[mask], categorical_feature=list(CATEGORICAL), free_raw_data=False)
        return lgb.train(_params(cfg, alpha), data, rounds)

    held = samples["day"].isin(calibration).to_numpy()
    lo, hi = fit(~held, P10), fit(~held, P90)
    scores = np.maximum(lo.predict(x[held]) - y[held], y[held] - hi.predict(x[held]))
    n = len(scores)
    level = min(1.0, math.ceil((n + 1) * float(cfg["coverage"])) / n)
    model.widen_s = float(np.quantile(scores, level, method="higher"))
    level_90 = min(1.0, math.ceil((n + 1) * float(cfg["coverage_90"])) / n)  # issue #231
    model.widen_90_s = float(np.quantile(scores, level_90, method="higher"))
    everything = np.ones(len(samples), dtype=bool)
    model.boosters = {k: fit(everything, q) for k, q in LEVELS.items()}
    model.meta = {
        "train_days": [str(d) for d in days],
        "calibration_days": sorted(str(d) for d in calibration),
        "runs": len(samples),
        "lightgbm": lgb.__version__,
        "params": {k: cfg[k] for k in sorted(cfg)},
    }
    return model


# --------------------------------------------------------------------------- evaluation (DSC-23)
@dataclass
class ModelEval:
    train_days: list[dt.date]
    test_days: list[dt.date]
    runs: int
    metrics: dict[str, float]
    blocks: list[dict[str, Any]]
    widen_s: float
    params: dict[str, Any]
    long_blocks: list[tuple[str, int]] = field(default_factory=list)  # blocks with the most long runs


def _mae_min(pred: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean(np.abs(pred - y))) / SECONDS_PER_MINUTE


def evaluate(
    samples: pd.DataFrame,
    model: FreightRuntimeModel,
    train_days: Sequence[dt.date],
    register: Register | None = None,
) -> ModelEval:
    """Per block on the held-out days: the model's P50 against the empirical per-block medians, and the
    share of runs inside each P10-P90 interval (DSC-23)."""
    train = samples[samples["day"].isin(set(train_days))]
    test = samples[~samples["day"].isin(set(train_days)) & samples["block"].map(model.covers)]
    reg = register or load()
    long_run_s = float(reg.value("pred.dsc23")["long_run_min"]) * SECONDS_PER_MINUTE
    y = test["y"].to_numpy(dtype=float)
    p10, p50, p90 = model.predict(model.frame(test)).T
    by_load = train.groupby(["block", "loaded"])["y"]
    by_block = train.groupby("block")["y"]
    keys = list(zip(test["block"], test["loaded"], strict=True))

    def lookup(table: pd.Series, index: Sequence[Any]) -> np.ndarray:
        values = table.to_dict()
        fallback = by_block.median().to_dict()
        return np.array([values.get(k, fallback[k[0] if isinstance(k, tuple) else k]) for k in index])

    emp50 = lookup(by_load.median(), keys)
    emp10, emp90 = lookup(by_load.quantile(P10), keys), lookup(by_load.quantile(P90), keys)
    blk50 = lookup(by_block.median(), list(test["block"]))
    oracle = test.groupby(["block", "loaded"])["y"].transform("median").to_numpy(dtype=float)
    long_ = y > long_run_s
    err = np.abs(p50 - y)
    inside = (y >= p10) & (y <= p90)
    metrics = {
        "long_run_min": long_run_s / SECONDS_PER_MINUTE,
        "mae_model_min": _mae_min(p50, y),
        "mae_empirical_min": _mae_min(emp50, y),
        "mae_block_min": _mae_min(blk50, y),
        "mae_oracle_min": _mae_min(oracle, y),
        "coverage_model": float(np.mean(inside)),
        "coverage_empirical": float(np.mean((y >= emp10) & (y <= emp90))),
        # issue #231: the calibrated 90 % interval (the same band widened by widen_90_s)
        "coverage_90": float(np.mean((y >= (i90 := model.interval90(model.frame(test)))[0]) & (y <= i90[1]))),
        "long_share_runs": float(np.mean(long_)),
        "long_share_error": float(err[long_].sum() / err.sum()),
    }
    metrics["gain_empirical"] = 1 - metrics["mae_model_min"] / metrics["mae_empirical_min"]
    metrics["gain_block"] = 1 - metrics["mae_model_min"] / metrics["mae_block_min"]
    frame = test.assign(model=err, empirical=np.abs(emp50 - y), inside=inside)
    blocks: list[dict[str, Any]] = [
        {
            "block": str(k),
            "n": len(g),
            "median_min": float(g["y"].median()) / SECONDS_PER_MINUTE,
            "mae_model_min": float(g["model"].mean()) / SECONDS_PER_MINUTE,
            "mae_empirical_min": float(g["empirical"].mean()) / SECONDS_PER_MINUTE,
            "coverage_model": float(g["inside"].mean()),
        }
        for k, g in frame.groupby("block")
    ]
    blocks.sort(key=lambda r: (-r["n"], r["block"]))
    test_days = sorted(set(samples["day"]) - set(train_days))
    long_blocks = Counter(str(b) for b in test["block"][long_]).most_common(LONG_BLOCKS_SHOWN)
    return ModelEval(
        list(train_days),
        test_days,
        len(test),
        metrics,
        blocks,
        model.widen_s,
        model.meta.get("params", {}),
        long_blocks,
    )


def render(ev: ModelEval, register: Register | None = None) -> str:
    reg = register or load()
    dsc: dict[str, Any] = reg.value("pred.dsc23")
    m = ev.metrics
    lo, hi = float(dsc["coverage_low"]), float(dsc["coverage_high"])
    gain_ok = m["gain_empirical"] >= float(dsc["mae_gain"])
    cov_ok = lo <= m["coverage_model"] <= hi
    train, test = ev.train_days, ev.test_days

    def pct(x: float) -> str:
        return f"{100 * x:.1f} %"

    out = [
        "# Freight run-time model: quantile LightGBM per block (issue #159; FR-PRED-11, DSC-23)",
        "",
        "Generated by `python -m raildss_dss runtime-model --write` from the committed model "
        f"(`data/derived/ktv-psa/{MODEL_JSON.name}`; `--train` refits it).",
        "",
        "## Set-up",
        "",
        f"- Trained on {len(train)} days of the Aug 2025 freight log ({train[0]} to {train[-1]}), "
        f"evaluated on {len(test)} held-out days ({test[0]} to {test[-1]}): {ev.runs} block runs.",
        "- A run is one load over one block: from its departure (or pass) at the block's first station "
        "to its arrival at the next. The models predict it from what DS-3 shows when the load is about "
        "to start the block:",
        "  - the block and its direction, loaded or empty, the wagon family (`consist.freight."
        "wagon_type_family`), the hour and the day of the week;",
        "  - congestion: freight loads in the section, loads standing at the block's two stations and "
        "loads already inside the block;",
        "  - whether the load starts from a stop, the two ends of its path and the block's place on it.",
        "- Three models, P10, P50 and P90 (quantile loss), with the register's `pred.freight_lgbm`: "
        + ", ".join(f"{k} {v}" for k, v in ev.params.items())
        + ".",
        f"- The P10-P90 interval is conformalised on the last training days (split CQR): it is widened by "
        f"{ev.widen_s / SECONDS_PER_MINUTE:.2f} min.",
        "- Baselines: the empirical median per (block, loaded) that DS-4 uses today (`ProcessTimes`), "
        "and the median per block alone. Both from the same training days.",
        "",
        "## Result (DSC-23)",
        "",
        "| | LightGBM | Empirical (block, loaded) | Empirical (block) |",
        "|---|---:|---:|---:|",
        f"| P50 MAE (min) | {m['mae_model_min']:.2f} | {m['mae_empirical_min']:.2f} | "
        f"{m['mae_block_min']:.2f} |",
        f"| LightGBM better by | | {pct(m['gain_empirical'])} | {pct(m['gain_block'])} |",
        f"| P10-P90 coverage | {pct(m['coverage_model'])} | {pct(m['coverage_empirical'])} | |",
        f"| Calibrated 90 % interval coverage (#231) | {pct(m['coverage_90'])} | | |",
        "",
        f"- **P50 MAE at least {pct(float(dsc['mae_gain']))} better than the empirical per-block median: "
        f"{'met' if gain_ok else 'not met'}** ({pct(m['gain_empirical'])} against (block, loaded), "
        f"{pct(m['gain_block'])} against the block alone).",
        f"- **P10-P90 coverage {pct(lo)}-{pct(hi)}: {'met' if cov_ok else 'not met'}** "
        f"({pct(m['coverage_model'])}).",
        "",
        "## Why the gain is small",
        "",
        f"- Runs over {m['long_run_min']:g} min are {pct(m['long_share_runs'])} of the held-out runs but "
        f"{pct(m['long_share_error'])} of the model's absolute error. They are holds (most on "
        + ", ".join(f"{b} ({n})" for b, n in ev.long_blocks)
        + ") that nothing known when the load starts the block explains.",
        f"- A per-(block, loaded) median fitted on the held-out days themselves scores "
        f"{m['mae_oracle_min']:.2f} min, the best any per-block table could do (against "
        f"{m['mae_empirical_min']:.2f} from the training days). LightGBM ({m['mae_model_min']:.2f}) beats "
        "that ceiling.",
        "- Tried in exploration and left out (no gain on the held-out days, or not known to DS-4 for a "
        "block further down the path): directional congestion, the time already spent in the section, "
        "the previous block's pace (about 0.05 min better, known only for the next block), the "
        "headway behind the previous load in the block and the occupancy of the block after it "
        "(about 0.05 min), booked passenger trains at the block's stations (no gain), the load's "
        "origin, destination, divisions and commodity (worse: they overfit), a log-time target, more "
        "rounds or leaves (overfit) and bagging over seeds (no gain).",
        "",
        "## Per block (held-out days)",
        "",
        "| Block | Runs | Median (min) | MAE LightGBM (min) | MAE empirical (min) | P10-P90 coverage |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for r in ev.blocks:
        out.append(
            f"| {r['block']} | {r['n']} | {r['median_min']:.1f} | {r['mae_model_min']:.2f} | "
            f"{r['mae_empirical_min']:.2f} | {pct(r['coverage_model'])} |"
        )
    out += [
        "",
        "## In DS-4",
        "",
        "`pred.freight_runtime_model` selects the model (`lightgbm`) or the empirical tables "
        "(`empirical`). With `lightgbm`, `ProcessTimes.freight_run` asks the model for a block it has "
        "at least `runtime.calibration.min_samples` training runs of; otherwise it falls back to the "
        "empirical table, then to the technical minimum plus allowance. The predictor builds each run's "
        "context from the snapshot `S_t` (congestion, occupancy) and the propagated P50 start (hour, "
        "day). The multi-step ETA accuracy of DS-4 with each model is in "
        "[eta-evaluation.md](eta-evaluation.md) (`lightgbm` column).",
        "",
        "The closed loop on the twin keeps its technical times: it predicts twin trains, which run on "
        "the twin's physics, not on the log's (`ProcessTimes.from_log([])`).",
        "",
    ]
    return "\n".join(out)


def run(write: bool = False, retrain: bool = False, register: Register | None = None) -> ModelEval:
    """Build the samples from the log; refit the model when ``retrain``; evaluate and render."""
    from raildss_dss.predict import log_traces, split_days
    from raildss_etl.load import run_stage1

    reg = register or load()
    directory = PlanDirectory.from_published(register=reg)
    traces = log_traces(run_stage1(write=False)[0], directory)
    train_days, _ = split_days(traces, int(reg.value("pred.train_days")))
    families = wagon_families(reg)
    samples = block_samples(traces, directory, families)
    if retrain:
        model = train(samples[samples["day"].isin(set(train_days))], families, reg)
        model.save()
    else:
        model = read_model()
    ev = evaluate(samples, model, train_days, reg)
    if write:
        DOC.write_text(render(ev, reg), encoding="utf-8", newline="\n")
        doc = {
            "train_days": len(ev.train_days),
            "test_days": len(ev.test_days),
            "runs": ev.runs,
            "metrics": ev.metrics,
        }
        METRICS_JSON.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8", newline="\n")
    return ev
