"""Conflict KPIs D1 and D2 (spec §12.4 DSC-04, DSC-05; R02 D1, D2; issue #162).

* **D1, median conflict lead time**: for every conflict the DS-5 detector reported, the time from its first
  detection to the occurrence it predicted at that moment. DSC-05: median at least 15 min.
* **D2, conflicts resolved before occurrence**: the share of the conflicts that are over (no longer
  predicted) before their predicted time, among those that are over or came due. DSC-04: at least 90 %.

:class:`ConflictLog` follows the detector's output tick by tick: a conflict is tracked by its key (type,
trains, resource), from the first tick it is reported to the last. It ends one of three ways:

* **resolved**: not reported any more at a tick before its (last) predicted time. The DSS log alone cannot
  tell a real resolution from a prediction that changed its mind, so the **ground truth** decides: the
  conflict only counts as resolved if no train of it was held (``waiting``) at one of the resource's
  stations within ``kpi.conflict_match_window_min`` of the predicted time (:func:`gt_occurrence`);
* **occurred**: still reported when its predicted time came, or resolved on paper but held in the ground
  truth;
* **open**: still reported at the end of the run with a predicted time after it. Open conflicts are left out
  of D2 (they are neither) and counted, so a short window does not inflate the share.

**In progress at the first tick** (issue #262). A run that starts mid-day (the evaluation's loop window) finds
conflicts already under way, or due in less than the required lead (an order's acknowledgement,
``hitl.sm_ack_latency_s``): no loop could have acted on them. Given the run's first tick, D1 and D2 leave out
the conflicts first reported at it with less than the required lead (:func:`in_progress_at_start`), and count
them apart (``D2_in_progress_at_start``).

Hand-made logs test the rules (``tests/dss/test_conflict_kpi.py``); the replay and scenario reports show
both KPIs.
"""

from __future__ import annotations

import datetime as dt
import statistics
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from raildss_common.envelope import EventType
from raildss_params import Register, load

SECONDS_PER_MINUTE = 60
Key = tuple[Any, ...]


class Reported(Protocol):
    """What the log reads of a conflict (``raildss_dss.conflicts.Conflict`` satisfies it)."""

    @property
    def type(self) -> int: ...

    @property
    def trains(self) -> tuple[str, ...]: ...

    @property
    def resource(self) -> str: ...

    @property
    def time(self) -> dt.datetime: ...  # predicted start of the conflict

    @property
    def near(self) -> bool: ...

    @property
    def key(self) -> Key: ...


@dataclass
class Track:
    """One conflict over the run, in seconds on the scenario clock."""

    key: Key
    type: int
    trains: tuple[str, ...]
    resource: str
    near: bool
    first_s: float
    lead_s: float  # predicted occurrence minus first detection, at first detection
    last_s: float  # last tick it was reported
    predicted_s: float  # predicted occurrence at the last tick it was reported
    ended_s: float | None = None  # first tick it was not reported any more
    p_max: float | None = None  # highest Monte Carlo P(conflict) while reported (#232; None: unsampled)
    priority: str | None = (
        None  # the most urgent priority (P1 first) while reported (issue #234; None: unknown)
    )


@dataclass(frozen=True)
class ConflictKpis:
    conflicts: int
    d1_median_lead_min: float | None  # None: no conflict
    resolved: int
    occurred: int
    open: int
    d2_resolved_share_pct: float | None  # None: nothing resolved or occurred yet
    near: int
    at_start: int = 0  # in progress at the run's first tick: left out of D1 and D2 (issue #262)
    # DSC-16 (issue #232): of the conflicts that resolved or occurred, those whose P(conflict) reached the
    # alert threshold; precision = the share of them that occurred, recall = the occurred ones' share alerted
    d16_alerted: int | None = None
    d16_precision_pct: float | None = None
    d16_recall_pct: float | None = None

    def as_dict(self) -> dict[str, float | int | None]:
        return {
            "conflicts": self.conflicts,
            "D1_median_conflict_lead_min": self.d1_median_lead_min,
            "D2_resolved_before_occurrence_pct": self.d2_resolved_share_pct,
            "resolved": self.resolved,
            "occurred": self.occurred,
            "open": self.open,
            "near": self.near,
            "D2_in_progress_at_start": self.at_start,
            "D16_alerted": self.d16_alerted,
            "D16_precision_pct": self.d16_precision_pct,
            "D16_recall_pct": self.d16_recall_pct,
        }


class ConflictLog:
    """The detector's conflicts, tick by tick (DS-5 log); ``origin`` is the clock's zero.

    A conflict that is reported, goes away and comes back later is two conflicts: the first ended."""

    def __init__(self, origin: dt.datetime) -> None:
        self.origin = origin
        self.tracks: list[Track] = []
        self._live: dict[Key, Track] = {}
        self.ticks = 0
        self.now_s = 0.0

    def record(self, now_s: float, conflicts: Iterable[Reported]) -> None:
        self.ticks += 1
        self.now_s = now_s
        seen: set[Key] = set()
        for c in conflicts:
            predicted = (c.time - self.origin).total_seconds()
            seen.add(c.key)
            track = self._live.get(c.key)
            if track is None:
                track = Track(
                    c.key, c.type, c.trains, c.resource, c.near, now_s, predicted - now_s, now_s, predicted
                )
                self.tracks.append(track)
                self._live[c.key] = track
            else:
                track.last_s, track.predicted_s = now_s, predicted
                track.near = track.near and c.near  # near only while it has never been a firm prediction
            p = getattr(c, "p_conflict", None)
            if p is not None:
                track.p_max = p if track.p_max is None else max(track.p_max, p)
            prio = getattr(c, "priority", None)
            if prio is not None:
                track.priority = prio if track.priority is None else min(track.priority, prio)
        for key in [k for k in self._live if k not in seen]:
            self._live.pop(key).ended_s = now_s

    def outcomes(
        self, occurred: Callable[[Track], bool] | None = None, *, to_s: float | None = None
    ) -> tuple[list[Track], list[Track], list[Track]]:
        """The tracks that ended resolved, occurred, or are still open at ``to_s`` (the default: now)."""
        end = self.now_s if to_s is None else to_s
        resolved: list[Track] = []
        occ: list[Track] = []
        open_: list[Track] = []
        for t in self.tracks:
            if t.ended_s is not None and t.ended_s <= t.predicted_s:  # gone before it was due
                if occurred is not None and occurred(t):
                    occ.append(t)
                else:
                    resolved.append(t)
            elif t.ended_s is None and t.predicted_s > end:  # still predicted for later
                open_.append(t)
            else:  # came due while reported, or ended after its time
                occ.append(t)
        return resolved, occ, open_

    def kpis(
        self,
        occurred: Callable[[Track], bool] | None = None,
        *,
        to_s: float | None = None,
        p_threshold: float | None = None,
        from_s: float | None = None,
        required_lead_s: float = 0.0,
    ) -> ConflictKpis:
        """D1 and D2 of the run so far. ``occurred`` is the ground-truth check (None: log only). With
        ``p_threshold`` and sampled P(conflict), DSC-16's precision and recall at that threshold. With the
        run's first tick ``from_s``, the conflicts in progress at it (:func:`in_progress_at_start`) are left
        out of D1 and D2 and counted apart (issue #262)."""
        res, occ_t, open_t = self.outcomes(occurred, to_s=to_s)
        at_start = (
            [t for t in self.tracks if in_progress_at_start(t, from_s, required_lead_s)]
            if from_s is not None
            else []
        )
        res_d, occ_d, open_d = ([t for t in ts if t not in at_start] for ts in (res, occ_t, open_t))
        resolved, occ, open_ = len(res_d), len(occ_d), len(open_d)
        # already in progress: lead 0
        leads = [max(0.0, t.lead_s) for t in self.tracks if t not in at_start]
        decided = resolved + occ
        d16: dict[str, Any] = {}
        sampled = [t for t in res + occ_t if t.p_max is not None]
        if p_threshold is not None and sampled:
            alerted = [t for t in sampled if (t.p_max or 0.0) >= p_threshold]
            hits = [t for t in alerted if t in occ_t]
            occurred_sampled = [t for t in occ_t if t.p_max is not None]
            d16 = {
                "d16_alerted": len(alerted),
                "d16_precision_pct": round(100 * len(hits) / len(alerted), 2) if alerted else None,
                "d16_recall_pct": (
                    round(100 * len(hits) / len(occurred_sampled), 2) if occurred_sampled else None
                ),
            }
        return ConflictKpis(
            conflicts=len(self.tracks),
            d1_median_lead_min=round(statistics.median(leads) / SECONDS_PER_MINUTE, 1) if leads else None,
            resolved=resolved,
            occurred=occ,
            open=open_,
            d2_resolved_share_pct=round(100 * resolved / decided, 2) if decided else None,
            near=sum(t.near for t in self.tracks),
            at_start=len(at_start),
            **d16,
        )


def in_progress_at_start(track: Track, from_s: float, required_lead_s: float) -> bool:
    """Whether a conflict was in progress at the run's first tick ``from_s`` (issue #262): first reported at
    it with less than the required lead left, so no loop starting then could have acted on it."""
    return track.first_s <= from_s and track.lead_s < required_lead_s


def d16_pairs(
    log: ConflictLog, occurred: Callable[[Track], bool], to_s: float | None = None
) -> list[list[float]]:
    """[highest P(conflict), occurred (1) or resolved (0)] of every sampled conflict that resolved or
    occurred (issue #232): what DSC-16's precision and recall are at any alert threshold."""
    res, occ, _ = log.outcomes(occurred, to_s=to_s)
    pairs = [[round(t.p_max, 3), 1.0] for t in occ if t.p_max is not None]
    return pairs + [[round(t.p_max, 3), 0.0] for t in res if t.p_max is not None]


def gt_occurrence(
    events: Sequence[Any], origin: dt.datetime, register: Register | None = None
) -> Callable[[Track], bool]:
    """Ground-truth check: a train of the conflict stood held (``waiting``) at a station of its resource
    within ``kpi.conflict_match_window_min`` of the predicted time. ``events`` are the ``gt.*`` events of
    the run (``Sim.events``)."""
    reg = register or load()
    window_s = float(reg.value("kpi.conflict_match_window_min")) * SECONDS_PER_MINUTE
    held: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for e in events:
        if e.event_type is EventType.TRAIN_STATE and e.train_run_id and e.payload.get("status") == "waiting":
            held[e.train_run_id].append(
                ((e.event_time - origin).total_seconds(), str(e.payload.get("station")))
            )

    def occurred(t: Track) -> bool:
        stations = set(t.resource.split("~"))
        return any(
            station in stations and abs(when - t.predicted_s) <= window_s
            for train in t.trains
            for when, station in held.get(train, ())
        )

    return occurred
