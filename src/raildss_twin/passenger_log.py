"""A synthetic passenger running log from the twin (issue #231, FR-PRED-06; REC-15, FV-03, C-14).

There are no passenger actuals: no NTES feed and no running record (C-03, C-14). DS-4's passenger models are
therefore trained on the twin's **stochastic** passenger running: each real freight day of Aug 2025 (the
27 days of SCN-22) is simulated from midnight with the seeded perturbations of FR-TWIN-11 (entry delays,
run-time and dwell noise) under BL-0, for each seed, and every passenger train's calls are written with its
booked times and the times the twin ran it.

**This data is synthetic.** A model trained on it learns the twin's noise model and its interactions, not
real passenger running; that circularity (REC-15) is stated with every result built on it
(``docs/dss/passenger-prediction.md``). Real passenger data, if ever obtained, replaces this file.

``python -m raildss_twin passenger-log --seeds 0 1 --write`` writes ``data/derived/ktv-psa/
ktv_psa_passenger_synthetic_log.csv.gz`` and its provenance (``..._log.json``): days, seeds, the register
and network versions and the command. The same days, seeds and register give the same file.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from raildss_etl.gradients import OUT_DIR
from raildss_twin import run, scenario
from raildss_twin.plans import day_start
from raildss_twin.sandbox import train_meta
from raildss_twin.sim import token
from raildss_verifier import network
from raildss_verifier.auditor import plan_from_trace

LOG_CSV = OUT_DIR / "ktv_psa_passenger_synthetic_log.csv.gz"
LOG_JSON = OUT_DIR / "ktv_psa_passenger_synthetic_log.json"
COLUMNS = (
    "day",
    "seed",
    "run_id",
    "category",
    "traction",
    "trailing_t",
    "length_m",
    "station",
    "halt",
    "stop",
    "booked_arr_s",
    "booked_dep_s",
    "arr_s",
    "dep_s",
)
ROUND_S = 1  # decimals kept on times (s)


def real_days() -> list[dt.date]:
    """The real freight days of Aug 2025 (SCN-22's), in order."""
    sc = next(s for s in scenario.load_library_v1() if s.id == "SCN-22")
    return sorted(d.wtt_date for d in scenario.day_scenarios(sc))


def day_rows(world: run.World, day: dt.date, seed: int, net: network.Network) -> Iterator[dict[str, Any]]:
    """Every passenger train's calls on ``day`` under BL-0 with the perturbations of ``seed``."""
    plans, _, _ = run.plans_for(world, day)
    _, sim = run.run_day(
        world, day, plans=plans, seed=seed, perturb=True, keep_events=True, scenario_id=f"paxlog-{seed}"
    )
    ran = {
        t.run_id: {c.op: c for c in t.calls}
        for t in plan_from_trace(sim.events, train_meta(sim), net, day_start(day)).trains
    }
    for p in plans:
        if p.kind != "passenger":
            continue
        calls = ran.get(token(p.run_id), {})
        loco = p.template.loco
        for n in p.nodes:
            c = calls.get(n.op)
            yield {
                "day": day.isoformat(),
                "seed": seed,
                "run_id": token(p.run_id),
                "category": p.category,
                "traction": loco.traction,
                "trailing_t": p.template.consist.trailing_t,
                "length_m": round(p.template.length_m, 1),
                "station": n.op,
                "halt": bool(world.layout.ops[n.op].is_halt),
                "stop": bool(n.stop),
                "booked_arr_s": round(n.arr, ROUND_S),
                "booked_dep_s": round(n.dep, ROUND_S),
                "arr_s": round(c.arr_s, ROUND_S) if c is not None else None,
                "dep_s": round(c.dep_s, ROUND_S) if c is not None else None,
            }


def build(
    world: run.World, days: Iterable[dt.date], seeds: Sequence[int], progress: bool = True
) -> pd.DataFrame:
    net = network.load(world.layout.network_version)
    rows: list[dict[str, Any]] = []
    for day in days:
        for seed in seeds:
            before = len(rows)
            rows.extend(day_rows(world, day, seed, net))
            if progress:
                print(f"{day} seed {seed}: {len(rows) - before} passenger calls", flush=True)
    return pd.DataFrame(rows, columns=list(COLUMNS))


def write(
    frame: pd.DataFrame, world: run.World, days: Sequence[dt.date], seeds: Sequence[int], command: str
) -> None:
    LOG_CSV.parent.mkdir(parents=True, exist_ok=True)
    # gzip without a timestamp: the same rows give the same bytes (the manifest stays stable)
    frame.to_csv(LOG_CSV, index=False, compression={"method": "gzip", "mtime": 0}, lineterminator="\n")
    meta = {
        "synthetic": True,
        "what": "passenger calls of the twin's stochastic BL-0 runs (FR-TWIN-11), not real data",
        "days": [d.isoformat() for d in days],
        "seeds": list(seeds),
        "rows": len(frame),
        "register_version": world.register.version,
        "network_version": world.layout.network_version,
        "generated_by": command,
    }
    LOG_JSON.write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8", newline="\n")


def read(path: Path = LOG_CSV) -> pd.DataFrame:
    return pd.read_csv(path, compression="gzip")
