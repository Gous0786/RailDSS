"""Forking the twin at the cycle's state (issue #213; DSC-06, NFR-PERF-01..03).

A planning cycle runs the twin several times: the greedy plans, the baseline, a G3 replay per candidate. Each
used to simulate the day from midnight. Here a :class:`Template` per family of runs (the same directives up
to the fork) is run once, kept, and advanced from cycle to cycle; each run of a cycle forks it at the
cycle's time and goes on from there under its own directives, in a child process (:class:`Runs`), several
at a time. The parent keeps the templates; a child returns only its digest of the run.

**Exact, or not at all.** A forked run is the run from midnight under its directives, event for event: the
same trace hash (:meth:`Sim.rescope`), the same stops (:meth:`Sim.finish` on a stop time made at time 0) and
the same decisions. A fork is taken only when its directives would not have changed anything the template
did before the fork (:func:`divergence`): the same priorities, closures, exits, late entries and incidents
throughout, and each hold, line or short-termination that differs either not yet decided by the template or
decided the same way under both. Otherwise the run goes from midnight, as before. The same check decides
whether a template can take a new cycle's directives and go on, or is rebuilt.

``os.fork`` exists on POSIX only: elsewhere (Windows) every run goes from midnight, in process, as before.
"""

from __future__ import annotations

import dataclasses
import gc
import os
import pickle
import tempfile
import time
import traceback
import warnings
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from raildss_twin import run
from raildss_twin.plans import Plan
from raildss_twin.sim import Directives, RunReport, Sim

T = TypeVar("T")
SECONDS_PER_MINUTE = 60
# stop times every minute up to the next day's noon: a run's end is on this grid, and the greedy hint run
# (to 36 h) may end on any hour once its window's trains have gone (issue #170: SCN-09 at 34 h)
GRID_HOURS = 36


def stop_grid(extra: Iterable[float] = ()) -> tuple[float, ...]:
    """The stop times a template is made with: every minute of the day and night, and ``extra``."""
    minutes = range(GRID_HOURS * SECONDS_PER_MINUTE + 1)
    return tuple(sorted({float(SECONDS_PER_MINUTE * m) for m in minutes} | {float(x) for x in extra}))


# --------------------------------------------------------------------------- the exactness check
def divergence(sim: Sim, held: Directives, wanted: Directives) -> str | None:
    """Why running ``sim`` on under ``wanted`` (it ran under ``held`` so far) would not give what a run
    under ``wanted`` from the start of the day gives; None when it would."""
    for name in ("from_s", "priority", "closures", "exit_windows", "entry_delays", "incidents"):
        if getattr(held, name) != getattr(wanted, name):
            return f"{name} differ"
    since = held.from_s

    def hold(h: float | None, at: float) -> float | None:  # as Sim.run_train applies it
        return h if h is not None and h > at and h > since else None

    for key in held.holds.keys() | wanted.holds.keys():
        a, b = held.holds.get(key), wanted.holds.get(key)
        at = sim.hold_at.get(key)
        if a != b and at is not None and hold(a, at) != hold(b, at):
            return f"hold of {key} decided at {at:g} s"
    for key in held.lines.keys() | wanted.lines.keys():
        a2, b2 = held.lines.get(key), wanted.lines.get(key)
        at = sim.line_at.get(key)
        if a2 != b2 and at is not None and at >= since:
            return f"line of {key} chosen at {at:g} s"
    for run_id in held.terminations.keys() | wanted.terminations.keys():
        a3, b3 = held.terminations.get(run_id), wanted.terminations.get(run_id)
        if a3 != b3 and any((run_id, s) in sim.reached for s in (a3, b3) if s):
            return f"termination of {run_id} reached"
    return None


def comparable(x: Any) -> Any:
    """A run's digest without its wall-clock times (``wall_s``, ``runtime_s``), to compare two of them."""
    if hasattr(x, "model_dump"):
        x = x.model_dump(mode="json")
    elif dataclasses.is_dataclass(x) and not isinstance(x, type):
        x = {f.name: getattr(x, f.name) for f in dataclasses.fields(x)}
    if isinstance(x, dict):
        return {k: comparable(v) for k, v in x.items() if k not in ("wall_s", "runtime_s")}
    if isinstance(x, list | tuple):
        return [comparable(v) for v in x]
    return x


# --------------------------------------------------------------------------- templates
class Template:
    """A run kept at a time: the common past of a family of runs (issue #213)."""

    def __init__(
        self,
        world: run.World,
        day: Any,
        plans: list[Plan],
        directives: Directives,
        scenario_id: str,
        grid: tuple[float, ...],
    ) -> None:
        self.sim, _ = run.build_sim(
            world, day, plans=plans, keep_events=True, directives=directives, scenario_id=scenario_id
        )
        self.sim.lines_kept = []
        self.sim.grid_s = grid

    def ensure(self, directives: Directives, now_s: float) -> str | None:
        """Take ``directives`` and run on to ``now_s``; why not, when the past would differ under them."""
        if self.sim.env.now > now_s:
            return "the template is past this time"
        why = divergence(self.sim, self.sim.directives, directives)
        if why is not None:
            return why
        self.sim.directives = directives
        self.sim.advance(now_s)
        return None


# --------------------------------------------------------------------------- forked runs
class Future[T]:
    """The result of a run: at once (in process), or from a child process."""

    def __init__(self, value: Any = None, pid: int | None = None, path: str | None = None) -> None:
        self._value, self._pid, self._path = value, pid, path

    @property
    def pending(self) -> bool:
        return self._pid is not None

    def result(self) -> T:
        if self._pid is not None:
            os.waitpid(self._pid, 0)
            assert self._path is not None
            with open(self._path, "rb") as fh:
                kind, payload = pickle.load(fh)
            os.unlink(self._path)
            self._pid = None
            if kind == "error":
                raise RuntimeError(f"forked twin run failed:\n{payload}")
            self._value = payload
        value: T = self._value
        return value


@dataclass
class Runs:
    """The twin runs of a planner: forked from its templates in child processes when the platform forks and
    the fork is exact, else from the start of the day (issue #213). ``workers`` children at most at once."""

    world: run.World
    day: Any
    workers: int
    fork: bool = True
    grid: tuple[float, ...] = field(default_factory=stop_grid)
    templates: dict[str, Template] = field(default_factory=dict)
    stats: Counter[str] = field(default_factory=Counter)
    # check every forked run against the run from midnight (raises on a difference): the proof of #213
    check: bool = False
    _children: list[Future[Any]] = field(default_factory=list)
    _in_child: bool = False

    def __post_init__(self) -> None:
        self.enabled = self.fork and self.workers > 0 and hasattr(os, "fork")
        self.plans, _, self.inst = run.plans_for(self.world, self.day)

    def prepare(self, family: str, directives: Directives, now_s: float) -> None:
        """Make the family's template hold ``directives`` at ``now_s``: run it on, or build it again."""
        if not self.enabled or self._in_child:
            return
        tmpl = self.templates.get(family)
        why = tmpl.ensure(directives, now_s) if tmpl is not None else "no template"
        if why is None:
            return
        self.stats[f"rebuilt {family}"] += 1
        tmpl = Template(self.world, self.day, self.plans, directives, f"{self.inst}-fork-{family}", self.grid)
        tmpl.sim.advance(now_s)
        self.templates[family] = tmpl

    def submit(
        self,
        family: str,
        directives: Directives,
        until_s: float | None,
        scenario_id: str,
        digest: Callable[[RunReport, Sim], T],
        stop: tuple[Callable[[Sim], bool], float, float] | None = None,
        prepare: Callable[[Sim], object] | None = None,
        exact: bool = True,
    ) -> Future[T]:
        """Run under ``directives`` to ``until_s`` (None: the end of the day) as ``scenario_id`` and return
        ``digest(report, sim)``. ``stop`` = (done, step, from_s): the run ends at the first multiple of
        ``step`` after ``from_s`` at which ``done(sim)`` holds, if before ``until_s`` - the same whether
        forked or not. ``prepare`` sets the run up before it goes on (issue #233: Monte Carlo G3's
        perturbations from the fork); from midnight it is the run's ``setup``. ``exact=False`` (Monte Carlo
        G3, #233) forks from the template whenever it holds the run's time, even when ``directives``
        would have changed what it did before: a hold already under way keeps its release time. The
        replays are stochastic from the fork on; what matters is that they start from the cycle's state."""
        tmpl = self.templates.get(family) if self.enabled or self._in_child else None
        why = "no template" if tmpl is None else divergence(tmpl.sim, tmpl.sim.directives, directives)
        if not exact and tmpl is not None and why is not None and not why.endswith("differ"):
            why = None  # only a held or chosen decision differs: the replay may fork (#233)
        if why is None and tmpl is not None and (until_s is None or until_s not in tmpl.sim.grid_s):
            why = "the run's end is not a stop time"
        self.stats["forked" if why is None else "from midnight"] += 1

        def finish(sim: Sim) -> RunReport:
            if stop is None or until_s is None:
                return sim.finish(until_s)
            done, step, from_s = stop
            at = (from_s // step + 1) * step
            while at < until_s:
                sim.advance(at)
                if done(sim):
                    return sim.finish(at)
                at += step
            return sim.finish(until_s)

        def from_midnight() -> T:
            t0 = time.perf_counter()
            if stop is None:
                report, sim = run.run_day(
                    self.world,
                    self.day,
                    plans=self.plans,
                    until_s=until_s,
                    keep_events=True,
                    directives=directives,
                    scenario_id=scenario_id,
                    setup=prepare,
                )
            else:
                sim, _ = run.build_sim(
                    self.world,
                    self.day,
                    plans=self.plans,
                    until_s=until_s,
                    keep_events=True,
                    directives=directives,
                    scenario_id=scenario_id,
                    setup=prepare,
                )
                sim.grid_s = self.grid
                report = finish(sim)
            report.wall_s = round(time.perf_counter() - t0, 2)
            return digest(report, sim)

        def work() -> T:
            if why is not None or tmpl is None:
                return from_midnight()
            t0 = time.perf_counter()
            sim = tmpl.sim
            sim.directives = directives
            if exact:  # a Monte Carlo replay (#233) needs no trace hash of its own: no O(day) re-hash
                sim.rescope(scenario_id)
            if prepare is not None:
                prepare(sim)
            report = finish(sim)
            self.templates.pop(family, None)  # a child uses its copy of a template once
            report.wall_s = round(time.perf_counter() - t0, 2)
            out = digest(report, sim)
            if self.check:
                again = from_midnight()
                if comparable(out) != comparable(again):
                    raise AssertionError(f"forked run {scenario_id} differs from the run from midnight")
            return out

        if not self.enabled or self._in_child:
            return Future(work())
        return self._fork(work)

    def call(self, work: Callable[[], T]) -> Future[T]:
        """Run ``work`` in a child process (it sees the parent's state as it is now), or in process."""
        if not self.enabled or self._in_child:
            return Future(work())
        return self._fork(work)

    def _fork(self, work: Callable[[], T]) -> Future[T]:
        while sum(f.pending for f in self._children) >= self.workers:
            next(f for f in self._children if f.pending).result()
        self._children = [f for f in self._children if f.pending]
        fd, path = tempfile.mkstemp(prefix="raildss-fork-", suffix=".pkl")
        os.close(fd)
        gc.freeze()  # the child's collector leaves the parent's objects alone: no copy-on-write for them
        with warnings.catch_warnings():
            # the parent's threads (BLAS, the solver's) are not used by a child: it only runs the twin
            warnings.simplefilter("ignore", DeprecationWarning)
            pid: int = getattr(os, "fork")()  # noqa: B009 (POSIX only; ``enabled`` checks it)
        if pid:
            gc.unfreeze()
        if pid == 0:  # the child
            code = 0
            try:
                self._in_child = True
                out: tuple[str, Any] = ("ok", work())
            except BaseException:
                out, code = ("error", traceback.format_exc()), 1
            try:
                with open(path, "wb") as fh:
                    pickle.dump(out, fh, protocol=pickle.HIGHEST_PROTOCOL)
            finally:
                os._exit(code)
        future: Future[T] = Future(pid=pid, path=path)
        self._children.append(future)
        return future
