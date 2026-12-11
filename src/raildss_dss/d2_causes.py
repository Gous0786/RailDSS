"""Why conflicts go unaddressed (spec §12.4 DSC-04, D2; issue #224).

D2 is the share of the conflicts that are over before they occur. The conflicts that *occur* in the ground
truth are the rest; this module says, for each of them, where the decision loop lost it. The loop records a
:class:`Funnel` entry per conflict key (the furthest stage it reached while there was still time to act) and
:func:`breakdown` reads it against the conflict log's tracks:

====================  ===================================================================================
cause                 meaning
====================  ===================================================================================
``too_late``          never seen with ``required_lead_s`` (release plus execution) left to its predicted time
``not_targeted``      seen in time, but no plan decision for it (not planned for, or no plan acts on it)
``no_verified_option``  a plan acts on it, but none passed G0-G3
``no_change_guard``   a verified plan acts on it, none beats doing nothing by ``opt.release_min_gain_min``
``order_not_executed``  an order was issued but not executed before the predicted time
``other``             options released but not accepted, or anything else
====================  ===================================================================================

A conflict with an order executed before its predicted time counts as ``addressed``: the order was given and
carried out, and the conflict occurred anyway (reported apart, it is not a loop failure).

A conflict **in progress at the loop's first tick** (first reported at it with less than the required lead:
under way, or about to be, before the loop existed) is in no cause either: it is counted apart
(``in_progress_at_start``) and left out of ``occurred``, as D1 and D2 leave it out (issue #262,
:func:`raildss_dss.conflict_kpi.in_progress_at_start`). It is an artefact of a window that starts mid-day,
not a loop failure.

``too_late`` is split by why the conflict came so late (issue #225; :func:`too_late_detail`). The detector
dates a conflict whose overlap has begun at the current tick, so its lead stays 0 while it lasts:

=============================  ==========================================================================
``late_recurring_pair``        its trains already met at another resource, in a conflict the loop
                               released an option for: the same pair again, further along the line
``late_short_notice``          the rest: first reported less than the required lead ahead
=============================  ==========================================================================
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from raildss_params import Register

from .conflict_kpi import Key, Track, in_progress_at_start

TOO_LATE = "too_late"
NOT_TARGETED = "not_targeted"
NO_VERIFIED = "no_verified_option"
GUARD = "no_change_guard"
NOT_EXECUTED = "order_not_executed"
OTHER = "other"
CAUSES = (NOT_TARGETED, GUARD, NO_VERIFIED, TOO_LATE, NOT_EXECUTED, OTHER)
LABELS = {
    NOT_TARGETED: "not targeted (no plan decision)",
    GUARD: "blocked by the no-change guard",
    NO_VERIFIED: "no verified option (G0-G3 failed)",
    TOO_LATE: "too late (lead shorter than release plus execution)",
    NOT_EXECUTED: "order issued, not executed in time",
    OTHER: "other",
}
ADDRESSED = "addressed"  # an order was executed in time and the conflict occurred anyway
AT_START = "in_progress_at_start"  # left out of occurred, as of D1 and D2 (issue #262)
AT_START_LABEL = "in progress at the loop's first tick (left out)"
LATE_RECURRING = "late_recurring_pair"
LATE_SHORT = "late_short_notice"
LATE_DETAIL = (LATE_RECURRING, LATE_SHORT)
LATE_LABELS = {
    LATE_RECURRING: "the same trains again, after a decision at another resource",
    LATE_SHORT: "first reported less than the required lead ahead",
}

# the stages a conflict goes through in the loop, in order
S_NOT_TARGETED, S_NO_VERIFIED, S_GUARD, S_RELEASED, S_ORDERED = range(5)


@dataclass
class Trace:
    """What the loop did with one conflict key."""

    actionable: bool = False  # seen at some tick with at least the required lead left
    stage: int = S_NOT_TARGETED  # furthest stage reached in a cycle with the required lead left
    executed_s: float | None = None  # when an order for it was seen executed as issued


class Funnel:
    """The loop's per-conflict record (keys are the conflict log's)."""

    def __init__(self, required_lead_s: float) -> None:
        self.required_lead_s = required_lead_s
        self.traces: dict[Key, Trace] = {}

    def _trace(self, key: Key) -> Trace:
        return self.traces.setdefault(key, Trace())

    def seen(self, key: Key, lead_s: float) -> None:
        """The conflict is in the detector's output with ``lead_s`` left to its predicted time."""
        trace = self._trace(key)
        trace.actionable = trace.actionable or lead_s >= self.required_lead_s

    def reached(self, key: Key, stage: int, lead_s: float) -> None:
        """A planning cycle took the conflict to ``stage``; only a cycle with the required lead counts."""
        trace = self._trace(key)
        if lead_s >= self.required_lead_s:
            trace.actionable = True
            trace.stage = max(trace.stage, stage)

    def executed(self, key: Key, now_s: float) -> None:
        trace = self._trace(key)
        trace.executed_s = now_s if trace.executed_s is None else min(trace.executed_s, now_s)


def required_lead_s(register: Register) -> float:
    """The shortest lead an order can still be executed in: the station master's acknowledgement latency
    (``hitl.sm_ack_latency_s``, mean of its range), as the loop applies it; a conflict is planned for in the
    cycle it is first reported (``new_conflict`` trigger), so the release adds nothing."""
    ack = register.value("hitl.sm_ack_latency_s")
    return (float(ack["min"]) + float(ack["max"])) / 2


def classify(track: Track, trace: Trace | None) -> str:
    """The cause an occurred conflict went unaddressed, or :data:`ADDRESSED`."""
    if trace is None or not trace.actionable:
        return TOO_LATE
    if trace.executed_s is not None and trace.executed_s <= track.predicted_s:
        return ADDRESSED
    return {
        S_NOT_TARGETED: NOT_TARGETED,
        S_NO_VERIFIED: NO_VERIFIED,
        S_GUARD: GUARD,
        S_RELEASED: OTHER,  # options released, none accepted (rejected, expired or superseded)
        S_ORDERED: NOT_EXECUTED,
    }[trace.stage]


def breakdown(
    occurred: Iterable[Track],
    traces: Mapping[Key, Trace],
    tracks: Sequence[Track] | None = None,
    from_s: float | None = None,
    required_lead_s: float = 0.0,
) -> dict[str, int]:
    """Counts per cause over the conflicts that occurred; ``occurred`` is their total, ``addressed`` those
    with an order executed in time (not in any cause). Given every track of the log and the loop's first
    tick, the conflicts in progress at it are counted apart and left out (``in_progress_at_start``, issue
    #262), and ``too_late`` is split (:func:`too_late_detail`, the ``late_*`` keys)."""
    out = dict.fromkeys(CAUSES, 0) | {ADDRESSED: 0}
    total = 0
    late: list[Track] = []
    split = tracks is not None and from_s is not None
    if split:
        out[AT_START] = 0
    for t in occurred:
        if split and from_s is not None and in_progress_at_start(t, from_s, required_lead_s):
            out[AT_START] += 1
            continue
        cause = classify(t, traces.get(t.key))
        out[cause] += 1
        total += 1
        if cause == TOO_LATE:
            late.append(t)
    out["occurred"] = total
    if tracks is not None:
        out |= too_late_detail(late, tracks, traces)
    return out


def too_late_detail(
    late: Iterable[Track], tracks: Sequence[Track], traces: Mapping[Key, Trace]
) -> dict[str, int]:
    """Why each too-late conflict came so late (issue #225): a recurrence of trains the loop already
    released an option for at another resource, or short notice."""
    decided: dict[frozenset[str], list[float]] = {}
    for t in tracks:
        trace = traces.get(t.key)
        if trace is not None and trace.stage >= S_RELEASED:
            decided.setdefault(frozenset(t.trains), []).append(t.first_s)
    out = dict.fromkeys(LATE_DETAIL, 0)
    for t in late:
        if any(s < t.first_s for s in decided.get(frozenset(t.trains), ())):
            out[LATE_RECURRING] += 1
        else:
            out[LATE_SHORT] += 1
    return out


def largest(counts: Mapping[str, int]) -> str | None:
    """The cause with the most conflicts (the first of CAUSES on a tie), or None when there is none."""
    top = max(CAUSES, key=lambda c: counts.get(c, 0))
    return top if counts.get(top, 0) > 0 else None
