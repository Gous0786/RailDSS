"""KPIs of the scenario library, under BL-0 and under the decision loop (issues #57, #155; FR-SCN-04).

* **BL-0** (every executable scenario of library v1): the twin plays the scenario with its injected
  disruptions and its seed, nothing else changes; the KPIs come from the ground-truth events (FR-KPI-01).
* **Decision loop** (scenarios whose disruptions are line blocks, speed restrictions, loops out of use, signal
  failures, loco failures, OHE blocks and trips, crew out of hours and late entries): the loop plans in a
  window around the first disruption, verifies and accepts its options, and the day is compared with BL-0
  under the same disruptions (FR-KPI-05). Line blocks are closures (twin directives); the other incidents are
  applied by the injector to the world and to every plan once announced (at their start; plans assume the
  announced ETR until it passes, issue #156), and late entries are known from the start of the window (issue
  #155). Disruption options (re-cross, short-terminate / cancel, contingent ETR plans) are issue #156.
  Two arms: **BL-1**, the loop with the greedy planner (controller practice), and **DSS**, the loop with the
  CP-SAT rolling horizon (#152).
"""

from __future__ import annotations

import dataclasses
import statistics
from typing import Any

from raildss_dss import d2_causes
from raildss_dss.conflict_kpi import d16_pairs, gt_occurrence
from raildss_dss.kpi import KpiReport
from raildss_optimiser.greedy import GreedyDispatcher
from raildss_orchestrator.loop import Disruption, Orchestrator, RunSummary
from raildss_orchestrator.report import alert_rows, conflict_rows
from raildss_orchestrator.twin import TwinDss, TwinPlanner, day_kpis
from raildss_twin import run, sandbox, scenario
from raildss_twin.kpi_eval import run_arm
from raildss_twin.scenario import Scenario

SECONDS_PER_MIN = 60
SECONDS_PER_HOUR = 3600
LEAD_S = 15 * SECONDS_PER_MIN  # the loop starts this long before the first disruption
SPAN_S = 90 * SECONDS_PER_MIN  # and runs this long
NOTICE_S = 30 * SECONDS_PER_MIN  # a closure is known this long before it starts
TICK_S = 120.0
SHOWN = (
    "A2_section_punctuality_pct",
    "A4_mean_arrival_delay_min",
    "A5_weighted_delay_train_min",
    "A6_mean_exit_delay_min",
    "A6_p90_exit_delay_min",
    "B1_trains_exited",
    "C2_freight_detention_h",
    "F1_unplanned_stops",
)


def bl0(world: run.World, sc: Scenario) -> KpiReport:
    """The scenario under BL-0: its seed, freight day and injected disruptions, no decision support."""
    kw = scenario.run_kwargs(sc, world)
    return run_arm(
        world,
        sc.wtt_date,
        "BL-0",
        sc.id,
        directives=kw["directives"],
        seed=kw["seed"],
        day_instance=kw["day_instance"],
        setup=kw["setup"],
        extra_plans=scenario.special_plans(world, sc),
    )


LOOP_KINDS = {
    "line_block",
    "tsr",
    "point_failure",
    "signal_failure",
    "entry_delay",
    "loco_failure",  # issue #156: SCN-04
    "ohe_block",  # SCN-08
    "ohe_trip",  # SCN-09
    "crew_hours",  # SCN-10
    "exit_blocked",  # SCN-23: a boundary acceptance window shuts an exit (issue #157)
    "special_train",  # issue #239: an unplanned train the loop plans for once announced
}
PERCENTILES = 20  # statistics.quantiles cut points: 5 % steps
P95 = PERCENTILES - 2  # index of the 95th percentile among the cut points
PRESENTED = "PRESENTED"  # a recommendation nobody decided on
ARMS = {"BL-1": "greedy", "DSS": "cpsat"}  # the arm and its planner (#152)
# the evaluation arms (spec §12.2, issue #168): BL-2 is the DSS (CP-SAT, auto-accept), BL-3 the same with the
# degraded predictor (pred.degraded)
LOOP_ARMS = {**ARMS, "BL-2": "cpsat", "BL-3": "cpsat"}
DEGRADED = frozenset({"BL-3"})


def loopable(sc: Scenario) -> bool:
    return bool(sc.disruptions) and all(d.type in LOOP_KINDS for d in sc.disruptions)


def busiest_hour_s(world: run.World, sc: Scenario) -> float:
    """Start of the hour of the scenario's day in which most trains enter the section."""
    plans, _, _ = run.plans_for(world, sc.wtt_date, scenario.run_kwargs(sc)["day_instance"])
    counts: dict[int, int] = {}
    for p in plans:
        if p.entry_s >= 0:
            h = int(p.entry_s // SECONDS_PER_HOUR)
            counts[h] = counts.get(h, 0) + 1
    return float(min(counts, key=lambda h: (-counts[h], h)) * SECONDS_PER_HOUR)


def loop_for(
    world: run.World,
    sc: Scenario,
    arm: str = "BL-1",
    span_s: float = SPAN_S,
    start_s: float | None = None,
    deterministic: bool = False,
    mc_tier: str | None = None,
) -> tuple[Orchestrator, float, float, dict[str, Any]]:
    """The decision loop of a scenario with the arm's planner, and its window (from, to): around the first
    disruption, or from the busiest hour (a scenario without one). The last item is what the day's KPI arms
    need: closures, closed exits, incidents and late entries. ``deterministic``: CP-SAT with a deterministic
    time limit (evaluation, issue #220). ``mc_tier``: where Monte Carlo G3 runs (``ver.mc_g3.tier``: the
    register's when None; the what-if export asks for every cycle, issue #234)."""
    # issue #239: an unplanned special train is in the world (the ground truth, the planners' runs, the KPI
    # arms) from the start; the DSS learns its path once announced (TwinDss, dss.special_train_notice_min)
    special = scenario.special_plans(world, sc)
    if special:
        world = dataclasses.replace(world, extra_plans=tuple(special))
    # a line block is a closure, except under single-line working: the injector then works the other line
    # both ways, in the world and in every plan (issue #153)
    slw = {d.incident_id for d in sc.disruptions if d.type == "line_block" and d.single_line_working}
    plain = sc.model_copy(update={"disruptions": [d for d in sc.disruptions if d.incident_id not in slw]})
    closures = GreedyDispatcher(world).closures_of(plain)
    incidents = [d for d in scenario.injected(sc) if d.kind != "line_block" or d.incident_id in slw]
    exits = scenario.exit_windows(sc)  # closed exits: known to the world, the plans and the KPI arms (#157)
    delays = scenario.entry_delays(sc)
    # around the first disruption; a scenario without one (a peak day, SCN-19) from its busiest hour
    first = min((d.start_s for d in sc.disruptions), default=None)
    if start_s is not None:
        from_s = start_s
    else:
        from_s = first - LEAD_S if first is not None else busiest_hour_s(world, sc)
    to_s = from_s + span_s
    day = sc.wtt_date
    dss = TwinDss(
        world,
        day,
        until_s=to_s,
        closures=closures,
        incidents=incidents,
        entry_delays=delays,
        degraded_predictor=arm in DEGRADED,
        eta_bias_min=sc.dss_eta_bias_min,  # SCN-18: a deliberately wrong DSS, in every loop arm
        exit_windows=exits,
    )
    kind = LOOP_ARMS[arm]
    planner = TwinPlanner(
        world, day, planner=kind, cpsat_enabled=kind == "cpsat", alternatives=0, deterministic=deterministic
    )
    loop = Orchestrator(
        world.register,
        dss,
        planner,
        disruptions=tuple(Disruption(c, c.start_s - NOTICE_S) for c in closures),
        incidents=tuple((d, d.start_s) for d in incidents),  # unplanned: known when they start
        entry_delays=delays,
        exit_windows=exits,
    )
    if mc_tier is not None:
        loop.mc_tier = mc_tier
    known = {
        "closures": closures,
        "exits": exits,
        "incidents": incidents,
        "delays": delays,
        "dss": dss,  # typed as the twin's (the loop sees protocols)
        "planner": planner,
        "world": world,  # with the scenario's special trains (issue #239)
    }
    return loop, from_s, to_s, known


def with_loop(
    world: run.World,
    sc: Scenario,
    arm: str = "BL-1",
    span_s: float = SPAN_S,
    start_s: float | None = None,
    sims_out: dict[str, Any] | None = None,
    deterministic: bool = False,
    attribution: bool = False,
    mc_tier: str | None = None,
) -> tuple[RunSummary, dict[str, Any]]:
    """The decision loop around the scenario's first disruption with the arm's planner, and the day's KPIs
    against BL-0 under the same disruptions. ``start_s`` fixes the start of the loop window (multi-day
    replay, issue #169); ``sims_out`` receives the runs of the arm and of BL-0. ``deterministic``: CP-SAT with
    a deterministic time limit (evaluation, issue #220). ``attribution``: the predicted against the realised
    gain
    of every cycle (issue #221), under ``comparison["attribution"]``; it replays the day once per cycle that
    adds orders."""
    loop, from_s, to_s, known = loop_for(world, sc, arm, span_s, start_s, deterministic, mc_tier)
    world = known["world"]  # the scenario's world: its special trains in every run (issue #239)
    closures, exits, incidents, delays = (
        known["closures"],
        known["exits"],
        known["incidents"],
        known["delays"],
    )
    day = sc.wtt_date
    dss, planner = known["dss"], known["planner"]
    summary = loop.run(from_s, to_s, TICK_S)
    holds, lines = loop.commitments()
    gt: list[Any] = []
    ran: dict[str, Any] = sims_out if sims_out is not None else {}
    comparison = day_kpis(
        world,
        day,
        closures=closures,
        exit_windows=exits,
        holds=holds,
        lines=lines,
        incidents=incidents,
        entry_delays=delays,
        arm=arm,
        events_out=gt,
        terminations=loop.terminations(),
        sims_out=ran,
    )
    comparison["safety"] = sandbox.executed_safety(  # head-on and deadlocks executed (issue #153)
        ran[arm], day, from_s, register=world.register, net=planner.dispatcher.net
    )
    if loop.conflict_log is not None:  # D1 and D2: the DS-5 log against the ground truth
        occurred = gt_occurrence(gt, dss.origin, world.register)
        threshold = float(world.register.value("cd.p_conflict_threshold"))  # DSC-16 (issue #232)
        lead_s = loop.funnel.required_lead_s  # the conflicts in progress at the first tick apart (#262)
        comparison["conflicts"] = loop.conflict_log.kpis(
            occurred, to_s=to_s, p_threshold=threshold, from_s=from_s, required_lead_s=lead_s
        ).as_dict()
        comparison["d16_tracks"] = d16_pairs(loop.conflict_log, occurred, to_s)  # the threshold sweep
        comparison["conflict_tracks"] = loop.conflict_log.tracks  # the conflict list of the export (#234)
        comparison["d2_unaddressed"] = d2_causes.breakdown(  # why the occurred ones were not answered (#224)
            loop.conflict_log.outcomes(occurred, to_s=to_s)[1],
            loop.funnel.traces,
            loop.conflict_log.tracks,  # and why the too-late ones were (issue #225)
            from_s,
            lead_s,
        )
    comparison["alerts"] = loop.alert_log.kpis(from_s, to_s).as_dict()  # H1, H2 (DSC-09)
    if attribution:
        from .attribution import A5, attribute

        att = attribute(
            world,
            day,
            loop,
            summary,
            closures=closures,
            exit_windows=exits,
            incidents=incidents,
            entry_delays=delays,
        )
        if att.a5_all != comparison["arms"][arm][A5]:  # the replays rebuild the arm's orders (a check)
            att.notes.append(
                f"the replay under every order gives A5 {att.a5_all:.1f}, "
                f"the arm {comparison['arms'][arm][A5]:.1f}"
            )
        comparison["attribution"] = att
    return summary, comparison


Loop = tuple[Scenario, dict[str, tuple[RunSummary, dict[str, Any]]]]


def render(rows: list[tuple[Scenario, KpiReport]], loops: list[Loop], command: str = "") -> str:
    out = [
        "# KPIs of the scenario library (issues #57, #155)",
        "",
        f"Generated by `{command or 'python -m raildss_orchestrator scenarios'}`.",
        "",
        "## BL-0: the twin with the scripted disruptions, no decision support",
        "",
        "| Scenario | Disruptions | "
        + " | ".join(k.split("_", 1)[0] + " " + k.split("_", 1)[1] for k in SHOWN)
        + " |",
        "|---|---|" + "---:|" * len(SHOWN),
    ]
    for sc, rep in rows:
        kinds = ", ".join(sorted({d.type for d in sc.disruptions})) or "none"
        out.append(f"| {sc.id} | {kinds} | " + " | ".join(f"{rep.kpis[k]:g}" for k in SHOWN) + " |")
    out += [
        "",
        "## Decision loop on the disruption scenarios",
        "",
        "The loop plans in a window around the first disruption with options verified by gates G0-G3 and "
        "accepted by the evaluation policy. **BL-1** is the loop with the greedy planner (controller "
        "practice), **DSS** the loop with the CP-SAT rolling horizon. Every arm of the day runs under the "
        "same disruptions (line blocks as closures, other incidents through the injector, late entries), so "
        "the BL-0 column here can differ from the BL-0 table above.",
    ]
    for sc, arms in loops:
        out += ["", f"### {sc.id}: {sc.title}", ""]
        for arm, (summary, _) in arms.items():
            verified = sum(c.verified for cy in summary.cycles for c in cy.candidates)
            built = sum(len(cy.candidates) for cy in summary.cycles)
            out.append(
                f"- {arm}: window {summary.from_s / SECONDS_PER_HOUR:.2f}-"
                f"{summary.to_s / SECONDS_PER_HOUR:.2f} h,"
                f" {len(summary.cycles)} plans, **{verified} of {built} candidate plans passed G0-G3**, "
                f"{summary.accepted} recommendations accepted, {summary.orders} orders."
            )
            out += [f"  - {line}" for line in option_lines(summary)]
            safety = arms[arm][1].get("safety")
            if safety is not None:
                cp = [c for cy in summary.cycles for c in cy.candidates if c.name == "cpsat"]
                out.append(
                    f"  - CP-SAT plans verified: {sum(c.verified for c in cp)} of {len(cp)}; executed from "
                    f"the window start: {safety.get('closed_exit', 0)} trains into a closed exit "
                    "(VER-EXT-01), "
                    f"{safety['head_on']} head-on movements (VER-BLK-04), "
                    f"{safety['deadlocks']} deadlocks, {safety['stuck']} stuck trains"
                )
        names = list(arms)
        base = next(iter(arms.values()))[1]["arms"]["BL-0"]
        both = {"DSS", "BL-1"} <= set(names)
        head = [*names, "BL-0", *(f"{a} - BL-0" for a in names), *(["DSS - BL-1"] if both else [])]
        out += ["", "| KPI | " + " | ".join(head) + " |", "|---|" + "---:|" * len(head)]
        for k in SHOWN:
            vals = {a: comp["arms"][a][k] for a, (_, comp) in arms.items()}
            row = (
                [f"{vals[a]:g}" for a in names]
                + [f"{base[k]:g}"]
                + [f"{vals[a] - base[k]:+.2f}" for a in names]
            )
            if both:
                row.append(f"{vals['DSS'] - vals['BL-1']:+.2f}")
            out.append(f"| {k} | " + " | ".join(row) + " |")
        for arm, (_, comp) in arms.items():
            if "conflicts" in comp:
                out += ["", f"Conflicts (D1, D2), {arm}:", "", *conflict_rows(comp["conflicts"])]
            if "alerts" in comp:
                out += ["", f"Alert load (H1, H2), {arm}:", "", *alert_rows(comp["alerts"])]
    return "\n".join(out) + "\n"


def option_lines(summary: RunSummary) -> list[str]:
    """Disruption options of a loop run (issue #156): options built and verified by kind, those accepted,
    contingent plans and their switch rules, and the disruption first-plan latency (DSC-06)."""
    kinds = ("recross", "short-term", "cancel")
    out = []
    for k in kinds:
        built = [c for cy in summary.cycles for c in cy.candidates if c.name == k]
        taken = [o for cy in summary.cycles for o in cy.released if o.candidate == k]
        taken = [o for o in taken if o.status != PRESENTED]
        if built:
            out.append(
                f"option {k}: {sum(c.verified for c in built)} of {len(built)} verified, "
                f"{len(taken)} recommendations decided"
            )
    rules = [c for cy in summary.cycles for c in cy.contingent]
    if rules:
        out.append(
            f"contingent ETR plans: {sum(c.verified for c in rules)} of {len(rules)} verified; "
            + "; ".join(sorted({c.rule for c in rules}))
        )
    first = sorted(
        s for cy in summary.cycles if "disruption" in cy.triggers and (s := cy.first_released_s) is not None
    )
    if first:
        cuts = statistics.quantiles(first, n=PERCENTILES, method="inclusive") if len(first) > 1 else []
        p95 = cuts[P95] if cuts else first[0]
        out.append(
            f"disruption first plan: P95 {p95:.1f} s over {len(first)} disruption cycles "
            f"(max {first[-1]:.1f} s; DSC-06 budget 60 s)"
        )
    mc = [(cy.now_s, c) for cy in summary.cycles for c in cy.candidates if c.mc is not None]
    if mc:
        released = {(cy.now_s, o.candidate) for cy in summary.cycles for o in cy.released}
        shown = [m for t, c in mc if (t, c.name) in released and (m := c.mc) is not None]
        out.append(
            f"Monte Carlo G3: {len(mc)} options replayed, {sum(not c.verified for _, c in mc)} not verified; "
            f"released {len(shown)}, max P(hard) {max((m['p_hard'] for m in shown), default=0.0):.2f}, "
            f"max P(deadlock) {max((m['p_deadlock'] for m in shown), default=0.0):.2f}"
        )
    return out


def run_all(
    world: run.World,
    ids: list[str],
    *,
    with_loops: bool,
    arms: tuple[str, ...] = tuple(ARMS),
    span_s: float | None = None,
) -> tuple[list[tuple[Scenario, KpiReport]], list[Loop]]:
    library = [s for s in scenario.load_library_v1() if s.executable and (not ids or s.id in ids)]
    rows = [(s, bl0(world, s)) for s in library]
    loops: list[Loop] = []
    if with_loops:
        for s in library:
            if loopable(s) or (s.id in ids and not s.disruptions):  # a peak day only when named
                loops.append((s, {arm: with_loop(world, s, arm, span_s or SPAN_S) for arm in arms}))
    return rows, loops
