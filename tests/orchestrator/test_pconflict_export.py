"""P(conflict) and the plan's Monte Carlo robustness in the export, for the card (issue #234)."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any

from raildss_dss.conflict_kpi import ConflictLog
from raildss_orchestrator import whatif

ORIGIN = dt.datetime(2025, 8, 20, tzinfo=dt.UTC)


def _mc(p_hard: float, p10: float, p90: float, n: int = 50) -> dict[str, float]:
    return {
        "n": n,
        "p_hard": p_hard,
        "p_deadlock": 0.0,
        "weighted_p10": p10,
        "weighted_p90": p90,
        "weighted_mean": (p10 + p90) / 2,
    }


def _cycle(best: str, **mc: dict[str, float] | None) -> Any:
    cands = [SimpleNamespace(name=name, mc=m) for name, m in mc.items()]
    return SimpleNamespace(released=[SimpleNamespace(candidate=best)], candidates=cands)


def test_the_robustness_is_the_worst_cycle_of_the_released_candidates() -> None:
    summary = SimpleNamespace(
        cycles=[
            _cycle("cpsat", cpsat=_mc(0.0, 100.0, 130.0), greedy=_mc(0.5, 0.0, 999.0)),
            SimpleNamespace(released=[], candidates=[]),  # nothing released: not counted
            _cycle("cpsat", cpsat=_mc(0.04, 80.0, 200.0, n=40)),
        ]
    )
    r = whatif.robustness(summary)  # type: ignore[arg-type]
    assert r is not None
    assert r["cycles"] == 2 and r["n"] == 40
    assert r["p_hard"] == 0.04 and r["p_deadlock"] == 0.0  # the worst cycle, not the greedy candidate's 0.5
    assert (r["weighted_p10"], r["weighted_p90"]) == (80.0, 200.0)  # the widest spread


def test_no_replayed_option_gives_no_robustness() -> None:
    assert whatif.robustness(SimpleNamespace(cycles=[_cycle("cpsat", cpsat=None)])) is None  # type: ignore[arg-type]
    assert whatif.robustness(SimpleNamespace(cycles=[])) is None  # type: ignore[arg-type]


def test_the_conflict_list_has_p_conflict_most_likely_first_and_leaves_out_unsampled_ones() -> None:
    log = ConflictLog(ORIGIN)

    def conflict(trains: tuple[str, ...], resource: str, minutes: float, p: float | None, prio: str) -> Any:
        at = ORIGIN + dt.timedelta(minutes=minutes)
        return SimpleNamespace(
            type=1,
            trains=trains,
            resource=resource,
            time=at,
            near=False,
            key=(1, trains, resource),
            p_conflict=p,
            priority=prio,
        )

    log.record(
        0.0,
        [
            conflict(("A", "B"), "KBM~NWP", 30, 0.4, "P3"),
            conflict(("C", "D"), "NWP~PUN", 40, 0.9, "P2"),
            conflict(("E", "F"), "PUN~RMZ", 50, None, "P2"),
        ],
    )
    log.record(
        60.0, [conflict(("A", "B"), "KBM~NWP", 30, 0.7, "P2"), conflict(("C", "D"), "NWP~PUN", 40, 0.8, "P2")]
    )
    world = SimpleNamespace(
        layout=SimpleNamespace(ops={"KBM": 1, "NWP": 2}, km=lambda op: {"KBM": 10.0, "NWP": 24.0}[op])
    )
    alerts = whatif.conflict_alerts(world, log.tracks, dt.date(2025, 8, 20))  # type: ignore[arg-type]
    assert [a["trains"] for a in alerts] == [["C", "D"], ["A", "B"]]  # 0.9 then 0.7; the unsampled one is out
    assert [a["p_conflict"] for a in alerts] == [0.9, 0.7]
    assert alerts[1]["priority"] == "P2"  # the most urgent priority it had while reported
    assert alerts[1]["km"] == 10.0 and alerts[1]["type"] == "conflict" and alerts[1]["time_s"] == 1800
    assert alerts[0]["km"] == 24.0  # the km of the resource's first station
    assert "P(conflict) 90 %" in alerts[0]["detail"]
    assert [a["id"] for a in alerts] == ["DS5-1", "DS5-2"]
