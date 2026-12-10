"""DS-14 alert manager: group, deduplicate and suppress alerts (spec §8, DSC-09, FR-ALR-04; issue #209).

The raw alerts of :mod:`raildss_dss.alert_kpi` (a conflict newly reported with priority P1 to P3, a
data-quality alert) are what the detector would show one by one: 47 to 54 per controller-hour and 66 to 81
floods a day on the nominal days (issue #163), against the DSC-09 targets of 6 and 0. The manager turns them
into what the controller is shown, a **notification**: a new group, an escalation, a digest, or a P1.

Rules, in this order, for every alert newly reported at a tick (all thresholds are register parameters,
``alert.manager``):

1. **P1 always visible.** A P1 is a notification of its own: never grouped, deduplicated, suppressed or
   rate-limited.
2. **Deduplicate.** The same conflict (type, trains, resource) reported again within ``dedup_min`` of the last
   tick the detector reported it is a repeat across re-plans, not a new alert.
3. **Suppress what is covered.** A conflict one of whose trains is under a released recommendation that is
   still in force (``covered_trains`` of the loop) is already answered by its card.
4. **Group.** A conflict joins the open group (a *decision and conflict cluster*) it shares a train or a
   resource with. A group is open for ``group_window_min`` from the moment it opened, however many conflicts
   join it, so a busy section cannot chain one group over the whole day. Joining is silent, except when the
   conflict has a higher priority than the group (an escalation, shown once). Otherwise it opens a new group,
   which is the notification.
5. **Rate-limit.** At most ``rate_limit.alerts`` notifications other than P1 in ``rate_limit.window_min``; the
   next ones wait in a digest, one notification ``digest_min`` after the first of them that counts them.

H1 and H2 of the managed log count notifications; the raw counts stay in the same KPI record.
"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from raildss_dss.alert_kpi import (
    COUNTED_PRIORITIES,
    SECONDS_PER_MINUTE,
    AlertKpis,
    AlertLog,
    Key,
    Reported,
)
from raildss_params import Register

PRIORITY_RANK = {p: i for i, p in enumerate(COUNTED_PRIORITIES)}  # P1 is the most urgent


class Clustered(Reported, Protocol):
    """What the manager reads of a conflict besides its priority and key."""

    @property
    def trains(self) -> tuple[str, ...]: ...

    @property
    def resource(self) -> str: ...


@dataclass
class Group:
    """An open cluster: the conflicts one notification stands for."""

    id: str
    priority: str
    opened_s: float
    last_s: float
    trains: set[str] = field(default_factory=set)
    resources: set[str] = field(default_factory=set)
    members: int = 1
    source: str = "conflict"


@dataclass(frozen=True)
class Notification:
    """What the controller is shown."""

    id: str
    time_s: float
    priority: str
    kind: str  # "p1" | "group" | "escalation" | "digest" | "data_quality"
    source: str  # "conflict" | "data_quality"
    members: int  # alerts it stands for when shown (a digest: the ones it counts)
    trains: tuple[str, ...]
    resources: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "time_s": self.time_s,
            "priority": self.priority,
            "kind": self.kind,
            "source": self.source,
            "members": self.members,
            "trains": list(self.trains),
            "resources": list(self.resources),
        }


@dataclass(frozen=True)
class ManagerSettings:
    dedup_s: float
    group_window_s: float
    rate_alerts: int
    rate_window_s: float
    digest_s: float
    cover_suppresses: bool
    # issue #232: a P2/P3 conflict alerts only once its Monte Carlo P(conflict) reaches this (P1 always does)
    p_threshold: float = 0.0

    @classmethod
    def from_register(cls, reg: Register) -> ManagerSettings:
        m = reg.value("alert.manager")
        rate = m["rate_limit"]
        return cls(
            dedup_s=float(m["dedup_min"]) * SECONDS_PER_MINUTE,
            group_window_s=float(m["group_window_min"]) * SECONDS_PER_MINUTE,
            rate_alerts=int(rate["alerts"]),
            rate_window_s=float(rate["window_min"]) * SECONDS_PER_MINUTE,
            digest_s=float(m["digest_min"]) * SECONDS_PER_MINUTE,
            cover_suppresses=bool(m["suppress_covered"]),
            p_threshold=float(reg.value("cd.p_conflict_threshold")),
        )


class AlertManager:
    """Turns the alerts of each tick into notifications (see the module docstring)."""

    def __init__(self, register: Register, settings: ManagerSettings | None = None) -> None:
        self.settings = settings or ManagerSettings.from_register(register)
        self.notifications: list[Notification] = []
        self.groups: list[Group] = []  # every group opened, with the alerts it stands for
        self.counts: Counter[str] = Counter()  # raw, deduplicated, suppressed, folded, rate_limited
        self._last_seen: dict[Key, float] = {}
        self._open: list[Group] = []
        self._shown: deque[float] = deque()  # times of the non-P1 notifications in the rate window
        self._pending = 0  # alerts waiting in the digest
        self._pending_trains: set[str] = set()
        self._pending_resources: set[str] = set()
        self._pending_since = 0.0  # when the first alert of the digest was held back
        self._next_id = 0
        self._eligible: set[Key] = set()  # conflicts at or above the P(conflict) threshold last tick (#232)

    # ------------------------------------------------------------------ one tick
    def observe(
        self,
        now_s: float,
        conflicts: Iterable[Clustered],
        new_keys: Collection[Key],
        data_quality: Iterable[Mapping[str, Any]] = (),
        covered_trains: Collection[str] = (),
    ) -> list[Notification]:
        """The notifications of this tick; ``new_keys`` are the conflicts not reported at the last tick."""
        out: list[Notification] = []
        self._open = [g for g in self._open if now_s - g.opened_s < self.settings.group_window_s]
        covered = set(covered_trains)
        present = [c for c in conflicts if c.priority in COUNTED_PRIORITIES]
        # issue #232: a P2/P3 conflict below the P(conflict) threshold is held back; it alerts as new once it
        # reaches it
        eligible = [c for c in present if self._likely(c)]
        self.counts["below_p"] += sum(1 for c in present if c.key in new_keys and not self._likely(c))
        fresh = set(new_keys) | {c.key for c in eligible if c.key not in self._eligible}
        self._eligible = {c.key for c in eligible}
        for c in eligible:
            if c.key not in fresh:
                continue
            self.counts["raw"] += 1
            note = self._conflict(now_s, c, covered, self._last_seen.get(c.key))
            if note is not None:
                out.append(note)
        for c in eligible:  # a conflict reported now is a repeat if it comes back soon after (one held back
            self._last_seen[c.key] = now_s  # below the P(conflict) threshold has not been seen, #232)
        for a in data_quality:
            if a.get("priority") in COUNTED_PRIORITIES:
                self.counts["raw"] += 1
                note = self._data_quality(now_s, a)
                if note is not None:
                    out.append(note)
        digest = self._digest(now_s)
        if digest is not None:
            out.append(digest)
        return out

    def _likely(self, c: Clustered) -> bool:
        p = getattr(c, "p_conflict", None)
        return c.priority == "P1" or p is None or p >= self.settings.p_threshold

    def _conflict(
        self, now_s: float, c: Clustered, covered: set[str], last_seen: float | None
    ) -> Notification | None:
        trains, resource = tuple(c.trains), c.resource
        if c.priority == "P1":
            return self._notify(now_s, "P1", "p1", "conflict", 1, trains, (resource,))
        if last_seen is not None and now_s - last_seen < self.settings.dedup_s:
            self.counts["deduplicated"] += 1
            return None
        if self.settings.cover_suppresses and covered & set(trains):
            self.counts["suppressed"] += 1
            return None
        group = next(
            (
                g
                for g in self._open
                if g.source == "conflict" and (g.trains & set(trains) or resource in g.resources)
            ),
            None,
        )
        if group is not None:
            group.members += 1
            group.last_s = now_s
            group.trains |= set(trains)
            group.resources.add(resource)
            if PRIORITY_RANK[c.priority] < PRIORITY_RANK[group.priority]:
                group.priority = c.priority
                return self._limited(now_s, group, "escalation", c.priority)
            self.counts["folded"] += 1
            return None
        group = Group(self._new_id("G"), c.priority, now_s, now_s, set(trains), {resource})
        self._open.append(group)
        self.groups.append(group)
        return self._limited(now_s, group, "group", c.priority)

    def _data_quality(self, now_s: float, a: Mapping[str, Any]) -> Notification | None:
        source = str(a.get("source", ""))
        group = next((g for g in self._open if g.source == "data_quality" and source in g.resources), None)
        if group is not None:
            group.members += 1
            group.last_s = now_s
            self.counts["folded"] += 1
            return None
        group = Group(
            self._new_id("G"), str(a["priority"]), now_s, now_s, set(), {source}, source="data_quality"
        )
        self._open.append(group)
        self.groups.append(group)
        return self._limited(now_s, group, "data_quality", group.priority)

    # ------------------------------------------------------------------ rate limit and digest
    def _limited(self, now_s: float, group: Group, kind: str, priority: str) -> Notification | None:
        window = self.settings.rate_window_s
        while self._shown and self._shown[0] <= now_s - window:
            self._shown.popleft()
        if len(self._shown) >= self.settings.rate_alerts:
            self.counts["rate_limited"] += 1
            if not self._pending:
                self._pending_since = now_s
            self._pending += 1
            self._pending_trains |= group.trains
            self._pending_resources |= group.resources
            return None
        self._shown.append(now_s)
        return self._notify(
            now_s,
            priority,
            kind,
            group.source,
            group.members,
            tuple(sorted(group.trains)),
            tuple(sorted(group.resources)),
        )

    def _digest(self, now_s: float) -> Notification | None:
        if not self._pending or now_s - self._pending_since < self.settings.digest_s:
            return None
        note = self._notify(
            now_s,
            "P3",
            "digest",
            "conflict",
            self._pending,
            tuple(sorted(self._pending_trains)),
            tuple(sorted(self._pending_resources)),
        )
        self._pending = 0
        self._pending_trains, self._pending_resources = set(), set()
        return note

    def _notify(
        self,
        now_s: float,
        priority: str,
        kind: str,
        source: str,
        members: int,
        trains: tuple[str, ...],
        resources: tuple[str, ...],
    ) -> Notification:
        note = Notification(self._new_id("N"), now_s, priority, kind, source, members, trains, resources)
        self.notifications.append(note)
        return note

    def _new_id(self, prefix: str) -> str:
        self._next_id += 1
        return f"{prefix}-{self._next_id:04d}"


class ManagedAlertLog(AlertLog):
    """The alerts of a run as the controller gets them: H1 and H2 count notifications; raw counts are kept."""

    def __init__(self, register: Register | None = None) -> None:
        super().__init__(register)
        self.manager = AlertManager(self.register)
        self.raw = AlertLog(self.register)

    def record(
        self,
        now_s: float,
        conflicts: Iterable[Reported],
        data_quality: Iterable[Mapping[str, Any]] = (),
        covered_trains: Collection[str] = (),
    ) -> None:
        conflicts, data_quality = list(conflicts), list(data_quality)
        before = set(self.raw._previous)
        self.raw.record(now_s, conflicts, data_quality)
        counted = {c.key for c in conflicts if c.priority in COUNTED_PRIORITIES}
        new_keys = counted - before
        for note in self.manager.observe(
            now_s,
            conflicts,  # type: ignore[arg-type]  # the loop's conflicts are Clustered
            new_keys,
            data_quality,
            covered_trains,
        ):
            self._add(note.time_s, note.priority, note.source)

    def kpis(self, from_s: float, to_s: float) -> AlertKpis:
        managed = super().kpis(from_s, to_s)
        raw = self.raw.kpis(from_s, to_s)
        return AlertKpis(
            alerts=managed.alerts,
            hours=managed.hours,
            controllers=managed.controllers,
            per_controller_hour=managed.per_controller_hour,
            budget_per_hour=managed.budget_per_hour,
            flood_events=managed.flood_events,
            max_in_flood_window=managed.max_in_flood_window,
            by_priority=managed.by_priority,
            from_conflicts=managed.from_conflicts,
            from_data_quality=managed.from_data_quality,
            raw_alerts=raw.alerts,
            raw_per_controller_hour=raw.per_controller_hour,
            raw_flood_events=raw.flood_events,
            handled={
                k: self.manager.counts[k] for k in ("deduplicated", "suppressed", "folded", "rate_limited")
            },
        )
