"""Re-plan cadence and the freeze window (spec FR-OPT-07; OD-25, DR-0003).

* Re-plan immediately on a trigger event (``opt.replan_triggers``) and at least every
  ``opt.replan_max_interval_min`` minutes.
* The live demo (issue #300) may set ``min_interval_s``: a trigger then re-plans no sooner than that after
  the last plan (a controller action or a disruption still re-plans at once), so a small machine keeps up.
* Decisions that start within ``opt.freeze_window_min`` of the plan time are frozen: the next plan keeps
  their line and time. A decision that has begun is history and never changes either.
"""

from __future__ import annotations

from collections.abc import Iterable

from raildss_optimiser.greedy import Decision
from raildss_params import Register

SECONDS_PER_MIN = 60
URGENT = frozenset({"controller_action", "disruption", "order_decline"})  # not throttled (issue #300)


class Cadence:
    def __init__(self, register: Register) -> None:
        self.max_interval_s = float(register.value("opt.replan_max_interval_min")) * SECONDS_PER_MIN
        self.freeze_s = float(register.value("opt.freeze_window_min")) * SECONDS_PER_MIN
        self.triggers = frozenset(str(t) for t in register.value("opt.replan_triggers"))
        self.last_plan_s: float | None = None
        self.first_plan_s: float | None = None
        self.frozen: dict[tuple[str, str], Decision] = {}
        self.done: dict[tuple[str, str], Decision] = {}  # started decisions: history never changes
        self.starts: list[float] = []
        self.min_interval_s = 0.0  # the live demo's throttle (issue #300); 0: every trigger re-plans

    def fired(self, events: Iterable[str]) -> list[str]:
        """The events that are replan triggers."""
        return sorted({e for e in events if e in self.triggers})

    def due(self, now_s: float, events: Iterable[str] = ()) -> bool:
        if self.last_plan_s is None:
            return True
        since = now_s - self.last_plan_s
        fired = set(self.fired(events))
        if since < self.min_interval_s:
            fired &= URGENT
        return bool(fired) or since >= self.max_interval_s

    def freeze(self, previous: Iterable[Decision], now_s: float) -> list[Decision]:
        """Freeze the previous plan's decisions inside the window; return every decision still to hold."""
        for d in previous:
            if now_s <= d.dep_s < now_s + self.freeze_s:
                self.frozen.setdefault((d.run_id, d.station), d)
        for k, d in self.frozen.items():
            if d.dep_s < now_s:
                self.done[k] = d
        self.frozen = {k: d for k, d in self.frozen.items() if d.dep_s >= now_s}
        return list(self.frozen.values())

    def release(self, now_s: float) -> None:
        """Re-open the freeze window (an incident changed the world, issue #156): what has started stays
        history, the rest is re-planned."""
        self.freeze((), now_s)
        self.frozen = {}

    def history(self) -> list[Decision]:
        """Decisions that have started: re-planning re-simulates the day, so they stay fixed (VER-FRZ-01)."""
        return list(self.done.values())

    def mark(self, now_s: float) -> None:
        if self.first_plan_s is None:
            self.first_plan_s = now_s
        self.last_plan_s = now_s
        self.starts.append(now_s)

    @property
    def max_gap_s(self) -> float:
        return max((b - a for a, b in zip(self.starts, self.starts[1:], strict=False)), default=0.0)
