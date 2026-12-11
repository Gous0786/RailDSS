"""D2: why conflicts that occur go unaddressed, on synthetic conflict lists (issue #224)."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from raildss_dss import d2_causes as d2
from raildss_dss.conflict_kpi import ConflictLog
from raildss_params import load

ORIGIN = dt.datetime(2025, 8, 20, tzinfo=dt.UTC)
MIN = 60.0
REQUIRED = 60.0


@dataclass
class C:
    name: str
    predicted_s: float
    trains: tuple[str, ...] = ("T1", "T2")
    resource: str = "ALM~KUK"
    type: int = 1
    near: bool = False

    @property
    def time(self) -> dt.datetime:
        return ORIGIN + dt.timedelta(seconds=self.predicted_s)

    @property
    def key(self) -> tuple[Any, ...]:
        return (self.type, self.trains, self.resource, self.name)


def _occurred(conflicts: list[C]) -> ConflictLog:
    """Every conflict is reported until its time passes: all occur."""
    log = ConflictLog(ORIGIN)
    log.record(0.0, conflicts)
    log.record(max(c.predicted_s for c in conflicts) + MIN, conflicts)
    return log


def test_each_conflict_gets_the_cause_of_the_stage_it_stopped_at() -> None:
    cs = [C(n, 30 * MIN) for n in ("late", "plain", "none", "guard", "idle", "slow", "kept", "rejected")]
    f = d2.Funnel(REQUIRED)
    f.seen(cs[0].key, 10.0)  # first seen 10 s before its time: no order can be executed
    f.seen(cs[1].key, 20 * MIN)  # seen in time, never planned for
    f.reached(cs[2].key, d2.S_NO_VERIFIED, 20 * MIN)
    f.reached(cs[3].key, d2.S_GUARD, 20 * MIN)
    f.reached(cs[4].key, d2.S_NOT_TARGETED, 20 * MIN)  # planned for: no plan acts on it
    f.reached(cs[5].key, d2.S_ORDERED, 20 * MIN)  # order issued, never seen executed
    f.reached(cs[6].key, d2.S_ORDERED, 20 * MIN)
    f.executed(cs[6].key, 25 * MIN)  # executed before it was due
    f.reached(cs[7].key, d2.S_RELEASED, 20 * MIN)  # options released, none accepted
    log = _occurred(cs)
    _, occurred, _ = log.outcomes()
    counts = d2.breakdown(occurred, f.traces)
    assert counts == {
        d2.NOT_TARGETED: 2,
        d2.GUARD: 1,
        d2.NO_VERIFIED: 1,
        d2.TOO_LATE: 1,
        d2.NOT_EXECUTED: 1,
        d2.OTHER: 1,
        d2.ADDRESSED: 1,
        "occurred": 8,
    }
    assert d2.largest(counts) == d2.NOT_TARGETED


def test_an_order_executed_after_the_conflict_was_due_is_not_in_time() -> None:
    c = C("a", 30 * MIN)
    f = d2.Funnel(REQUIRED)
    f.reached(c.key, d2.S_ORDERED, 20 * MIN)
    f.executed(c.key, 40 * MIN)
    _, occurred, _ = _occurred([c]).outcomes()
    assert d2.breakdown(occurred, f.traces)[d2.NOT_EXECUTED] == 1


def test_a_cycle_inside_the_required_lead_does_not_advance_a_conflict() -> None:
    c = C("a", 30 * MIN)
    f = d2.Funnel(REQUIRED)
    f.reached(c.key, d2.S_ORDERED, 30.0)  # an order 30 s before the conflict: too late to count
    _, occurred, _ = _occurred([c]).outcomes()
    assert d2.breakdown(occurred, f.traces)[d2.TOO_LATE] == 1


def test_a_conflict_the_loop_never_recorded_is_too_late_and_resolved_ones_are_left_out() -> None:
    a, b = C("a", 30 * MIN), C("b", 40 * MIN)
    log = ConflictLog(ORIGIN)
    log.record(0.0, [a, b])
    log.record(5 * MIN, [a])  # b is over before its time: resolved, not in the breakdown
    log.record(50 * MIN, [a])
    resolved, occurred, _ = log.outcomes()
    assert [t.key for t in resolved] == [b.key] and [t.key for t in occurred] == [a.key]
    counts = d2.breakdown(occurred, {})
    assert counts[d2.TOO_LATE] == 1 and counts["occurred"] == 1


def test_no_unaddressed_conflicts_names_no_largest_cause_and_a_tie_the_first_cause() -> None:
    assert d2.largest(d2.breakdown([], {})) is None
    assert d2.largest({d2.GUARD: 2, d2.NO_VERIFIED: 2}) == d2.GUARD


def test_the_required_lead_is_the_mean_acknowledgement_latency() -> None:
    assert d2.required_lead_s(load()) == 60.0  # hitl.sm_ack_latency_s 30..90 s


def test_too_late_is_split_by_why_and_the_conflicts_in_progress_at_the_first_tick_are_apart() -> None:
    """Issue #225: the same trains again after a decision at another resource, or short notice. Issue #262:
    a conflict in progress at the loop's first tick is no cause: counted apart, out of ``occurred``. The
    detector dates an overlap that has begun at the current tick."""
    start = 0.0
    ongoing = C("ongoing", start, trains=("A", "B"), resource="ALM~KUK")  # under way at the first tick
    decided = C("decided", 20 * MIN, trains=("C", "D"), resource="KUK~VZM")  # the loop released an option
    again = C("again", 12 * MIN, trains=("C", "D"), resource="ALM~KPL")  # the same pair further along
    sudden = C("sudden", 12 * MIN, trains=("E", "F"), resource="KPL~KTV")  # a new pair at short notice
    log = ConflictLog(ORIGIN)
    log.record(start, [ongoing, decided])
    log.record(12 * MIN, [ongoing, decided, again, sudden])  # again and sudden: reported as they begin
    log.record(25 * MIN, [ongoing, decided, again, sudden])
    f = d2.Funnel(REQUIRED)
    f.seen(ongoing.key, 0.0)
    f.reached(decided.key, d2.S_RELEASED, 20 * MIN)
    f.seen(again.key, 0.0)
    f.seen(sudden.key, 0.0)
    _, occurred, _ = log.outcomes()
    counts = d2.breakdown(occurred, f.traces, log.tracks, start, REQUIRED)
    assert counts[d2.TOO_LATE] == 2 and counts[d2.OTHER] == 1
    assert counts[d2.AT_START] == 1 and counts["occurred"] == 3
    assert {k: counts[k] for k in d2.LATE_DETAIL} == {d2.LATE_RECURRING: 1, d2.LATE_SHORT: 1}
    plain = d2.breakdown(occurred, f.traces)  # without the tracks and the first tick: no split
    assert d2.AT_START not in plain and plain[d2.TOO_LATE] == 3 and plain["occurred"] == 4


def test_d1_and_d2_leave_out_the_conflicts_in_progress_at_the_first_tick() -> None:
    """Issue #262: the window's first tick finds a conflict already under way; it is counted apart."""
    start = 10 * MIN
    ongoing = C("ongoing", start, trains=("A", "B"))  # lead 0 at the first tick
    soon = C("soon", start + 30.0, trains=("G", "H"), resource="KPL~KTV")  # under the required lead
    ahead = C("ahead", start + 20 * MIN, trains=("C", "D"), resource="KUK~VZM")  # in time: kept
    log = ConflictLog(ORIGIN)
    log.record(start, [ongoing, soon, ahead])
    log.record(start + 5 * MIN, [ongoing])  # ahead resolved
    plain = log.kpis(to_s=start + 5 * MIN)
    k = log.kpis(to_s=start + 5 * MIN, from_s=start, required_lead_s=REQUIRED)
    assert plain.occurred == 2 and plain.resolved == 1 and plain.d1_median_lead_min == 0.5
    assert k.at_start == 2 and k.occurred == 0 and k.resolved == 1 and k.d2_resolved_share_pct == 100.0
    assert k.d1_median_lead_min == 20.0 and k.as_dict()["D2_in_progress_at_start"] == 2
