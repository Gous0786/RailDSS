"""The closed-loop replay report: the loop's work and the DSS-vs-BL-0 KPI comparison (issue #90)."""

from __future__ import annotations

from typing import Any

from raildss_dss.kpi import comparison_markdown
from raildss_orchestrator.loop import EXECUTED, RunSummary

SECONDS_PER_HOUR = 3600
SECONDS_PER_MIN = 60


def conflict_rows(k: dict[str, Any]) -> list[str]:
    """The D1 / D2 table of a run (DSC-05, DSC-04); ``None`` where there is nothing to measure."""

    def f(x: Any, unit: str = "") -> str:
        return "-" if x is None else f"{x:g}{unit}"

    return [
        "| KPI | Value | Target |",
        "|---|---:|---|",
        f"| Conflicts detected | {k['conflicts']} ({k['near']} near-conflicts) | |",
        f"| D1 median conflict lead time | {f(k['D1_median_conflict_lead_min'], ' min')} "
        "| >= 15 min (DSC-05) |",
        f"| D2 resolved before occurrence | {f(k['D2_resolved_before_occurrence_pct'], ' %')} "
        f"({k['resolved']} resolved, {k['occurred']} occurred, {k['open']} still open) | >= 90 % (DSC-04) |",
    ]


def follow_up_rows(summary: RunSummary) -> list[str]:
    """Issue #161 (FR-HITL-08): how the orders went, next to the final statuses."""
    diverged = summary.statuses.get("DIVERGED", 0)
    share = f"{100 * diverged / summary.released:.0f} %" if summary.released else "-"
    ended = list(summary.follow_up.values())
    executed = sum(1 for o in ended if o == EXECUTED)
    reasons = sorted({o for o in ended if o != EXECUTED})
    return [
        f"| DIVERGED of released | {diverged} of {summary.released} ({share}) |",
        f"| Material state changes (every plan in force diverges) | {summary.material_changes} |",
        f"| Followed up: orders executed as issued / not | {executed} / {len(ended) - executed} |",
        *([f"| Not as issued | {'; '.join(reasons)} |"] if reasons else []),
    ]


def alert_rows(k: dict[str, Any]) -> list[str]:
    """The H1 / H2 table of a run (DSC-09): what the controller is shown, and the raw alerts if managed."""
    per_hour = k["H1_alerts_per_controller_hour"]
    shown = "Alerts shown" if "raw" in k else "Alerts"
    rows = [
        "| KPI | Value | Target |",
        "|---|---:|---|",
        f"| {shown} | {k['alerts']} ({k['from_conflicts']} conflicts, "
        f"{k['from_data_quality']} data quality) | |",
        f"| H1 alerts per controller-hour | {'-' if per_hour is None else f'{per_hour:g}'} "
        f"({k['hours']:g} h, {k['controllers']} controller) | <= {k['budget_per_hour']:g} (DSC-09) |",
        f"| H2 flood events | {k['H2_flood_events']} (most alerts in one window: {k['max_in_flood_window']}) "
        "| 0 (DSC-09) |",
    ]
    raw = k.get("raw")
    if raw is not None:
        raw_h1 = raw["H1_alerts_per_controller_hour"]
        h = k["handled"]
        rows += [
            f"| Raw alerts of the detector | {raw['alerts']} | |",
            f"| Raw H1 / H2 | {'-' if raw_h1 is None else f'{raw_h1:g}'} per controller-hour / "
            f"{raw['H2_flood_events']} flood events | |",
            f"| Folded away by the manager | {h['deduplicated']} repeats, {h['suppressed']} covered by a "
            f"recommendation, {h['folded']} grouped, {h['rate_limited']} rate-limited | |",
        ]
    return rows


def render(
    summary: RunSummary,
    comparison: dict[str, Any],
    date: str,
    *,
    solver: str,
    conflicts: dict[str, Any] | None = None,
    alerts: dict[str, Any] | None = None,
) -> str:
    """Markdown of one replay: window, loop statistics, KPI comparison and the biggest changes per train."""
    gates = [c for cy in summary.cycles for c in cy.candidates]
    ok = sum(c.verified for c in gates)
    lines = [
        f"# Closed-loop replay of {date}",
        "",
        f"Window {summary.from_s / SECONDS_PER_HOUR:g}-{summary.to_s / SECONDS_PER_HOUR:g} h, "
        f"options by {solver}, evaluation auto-accept, identical seed and demand under BL-0 and under "
        "the DSS (FR-SCN-05, FR-SCN-08).",
        "",
        "## The loop",
        "",
        "| What | Value |",
        "|---|---|",
        f"| Clock ticks | {summary.ticks} |",
        f"| Plans (cycles) | {len(summary.cycles)} |",
        f"| Longest gap between plans | {summary.max_replan_gap_s / SECONDS_PER_MIN:.0f} min |",
        f"| Candidate plans verified (G0-G3) / built | {ok} / {len(gates)} |",
        f"| Recommendations released | {summary.released} |",
        f"| Accepted (evaluation policy) | {summary.accepted} |",
        f"| Control orders issued | {summary.orders} ({summary.declined} declined) |",
        f"| Most options for one decision | {summary.max_options_per_decision} |",
        f"| Final statuses | {', '.join(f'{k} {v}' for k, v in sorted(summary.statuses.items())) or '-'} |",
        *follow_up_rows(summary),
        *_planner_rows(summary),
        *contrast_rows(summary),
        "",
        "## KPIs: DSS against BL-0",
        "",
        comparison_markdown(comparison).replace("## ", "### ", 1),
    ]
    if conflicts is not None:
        lines += [
            "",
            "## Conflicts: lead time and resolution (D1, D2)",
            "",
            "The DS-5 conflict log over the window against the ground truth of the DSS arm: a conflict "
            "is resolved if it is no longer predicted before its time and no train of it was held "
            "at its resource in the ground truth; still-open conflicts are left out of D2.",
            "",
            *conflict_rows(conflicts),
        ]
    if alerts is not None:
        lines += ["", "## Alert load (H1, H2)", "", *alert_rows(alerts)]
    delta = comparison["deltas"].get("BL-0")
    if delta:
        lines += ["### DSS minus BL-0", "", "| KPI | Delta |", "|---|---|"]
        lines += [f"| {k} | {v:+g} |" for k, v in delta["kpis"].items()]
        if delta["most_affected"]:
            lines += [
                "",
                "Most affected trains (exit delay, min): "
                + ", ".join(f"{m['run_id']} {m['delta_exit_delay_min']:+g}" for m in delta["most_affected"]),
            ]
        lines += later_rows(summary, delta.get("later", []))
    return "\n".join(lines) + "\n"


def later_rows(summary: RunSummary, later: list[dict[str, Any]]) -> list[str]:
    """FV-05 (issue #161): every train the DSS makes more than the bound later than BL-0 over the day, with
    the reason recorded when its orders were accepted."""
    cap = summary.later_cap_min
    over = [m for m in later if m["delta_exit_delay_min"] > cap]
    head = ["", f"### Trains more than {cap:g} min later than BL-0 (exit delay, FV-05)", ""]
    if not over:
        return [*head, "None."]
    unexplained = sum(1 for m in over if m["run_id"] not in summary.later_reasons)
    return [
        *head,
        f"{len(over)} trains, {unexplained} without a recorded reason.",
        "",
        "| Train | Later (min) | Reason recorded |",
        "|---|---:|---|",
        *(
            f"| {m['run_id']} | {m['delta_exit_delay_min']:+g} | "
            f"{summary.later_reasons.get(m['run_id'], 'none')} |"
            for m in over
        ),
    ]


def contrast_rows(summary: RunSummary) -> list[str]:
    """Contrasting options (issue #154): the decisions released, those with two or more options that differ
    in who goes first, and the 'why not' re-solves of the other precedence."""
    decisions = [d for cy in summary.cycles for d in cy.decisions]
    if not decisions:
        return []
    contrasts = [c for cy in summary.cycles for c in cy.contrasts]
    feasible = []  # decisions with more than one feasible precedence: their contrast verified and reversed
    for cy in summary.cycles:
        ok = {(c.resource, frozenset(c.trains)) for c in cy.contrasts if c.verified and c.reversed}
        feasible += [d for d in cy.decisions if (d.resource, frozenset(d.trains)) in ok]
    both = sum(d.precedences > 1 for d in feasible)  # an order in force is one of them (issue #196)
    return [
        f"| Decisions released / with 2+ options / with 2+ precedences | {len(decisions)} / "
        f"{sum(d.options > 1 for d in decisions)} / {sum(d.precedences > 1 for d in decisions)} |",
        f"| Other precedence re-solved / verified / reversed | {len(contrasts)} / "
        f"{sum(c.verified for c in contrasts)} / {sum(c.verified and c.reversed for c in contrasts)} |",
        f"| Decisions with 2+ feasible precedences given options of both (incl. orders in force) | "
        f"{both} / {len(feasible)} |",
    ]


def _planner_rows(summary: RunSummary) -> list[str]:
    """CP-SAT rolling horizon (issue #152): which plan carried the rolling state, the CP-SAT plans against
    the greedy hint, kept frozen decisions and the plan churn."""
    cycles = summary.cycles
    primary = [c for cy in cycles for c in cy.candidates if c.solver.get("primary")]
    if not primary:
        return []
    by_cpsat = sum(cy.planner == "cpsat" for cy in cycles)
    no_worse = sum(
        c.solver.get("objective") is not None
        and c.solver.get("hint_objective") is not None
        and c.solver["objective"] <= c.solver["hint_objective"]
        for c in primary
    )
    hinted = sum(c.solver.get("hint_objective") is not None for c in primary)
    churns = [cy.churn for cy in cycles if cy.churn is not None]
    fixed = sum(int(c.solver.get("fixed") or 0) for c in primary)
    outside = sum(int(c.solver.get("fixed_outside_ir") or 0) for c in primary)
    return [
        f"| Rolling plan by CP-SAT / cycles | {by_cpsat} / {len(cycles)} "
        f"(greedy fallback {len(cycles) - by_cpsat}) |",
        f"| CP-SAT plans verified (G0-G3) / solved | {sum(c.verified for c in primary)} / {len(primary)} |",
        f"| CP-SAT delay objective <= greedy hint | {no_worse} / {hinted} |",
        f"| Frozen decisions imposed (outside the IR) | {fixed} ({outside}) |",
        f"| Plan churn per re-plan (mean, max) | "
        f"{(sum(churns) / len(churns)) if churns else 0:.1f}, {max(churns, default=0)} |",
    ]
