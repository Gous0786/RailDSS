# Latency on the full section: reading and the REC-02 condition (issue #158; DSC-06, REC-02, REC-03)

The figures are in [time-to-quality.md](time-to-quality.md) (generated from
[`time-to-quality.json`](time-to-quality.json) by `python -m raildss_orchestrator benchmark`). This page says
what they mean and what follows from them.

## What is measured

The decision loop with CP-SAT as the primary planner (the DSS arm) runs on the full KTV-PSA section, on
each library v1 scenario, in a 20 min window: around the scenario's first disruption, or from its busiest
hour. Every cycle that builds options is timed, as it runs: Tier 1 is the time to the first verified option
(greedy plan, G0-G2 and the deterministic G3), Tier 2 the whole cycle (the optimised options, the
contrasting re-solves and their verification), the disruption figure the first verified plan of a cycle a
disruption triggers.

The first measurement covers 8 of the 22 executable scenarios (SCN-01 to SCN-08, 68 option cycles). The
other 14 are pending and listed in the report; `benchmark latency SCN-09 ...` adds them in batches (each
inside 2 h), and the report is re-rendered from all the rows.

## Result: the budgets are missed, by about 3x to 6x

On the 8 scenarios: Tier 1 P50 29 s and P95 140 s (budget 10 s), Tier 2 P50 68 s and P95 184 s (budget
30 s), disruption first plan P50 26 s and P95 192 s (budget 60 s, 6 cycles). The machine was otherwise idle.
**DSC-06 is not met on the full section: the REC-02 fallback condition is recorded.** 21 routine cycles
built options but released none that verified (no Tier 1 time).

## Where the time goes

A profile of one SCN-02 cycle at 15:00: twelve twin runs, each from midnight to the cycle's horizon.

- **Tier 1** is three of them in a row: the greedy plan (the dispatcher simulates the day with its
  decisions), the baseline (BL-0 in the world as it stands, for the KPI deltas) and the G3 replay of the
  greedy plan. At a 15:00 fork each simulates about 17 hours of the day: 7-14 s each.
- **Tier 2** adds one greedy plan and one G3 replay per contrasting re-solve (two per cycle), the greedy plan
  to the end of the day that warm-starts CP-SAT, the CP-SAT solve (model build 0.2-0.5 s on these
  instances, then `opt.time_limit_s` routine 15 s) and its G3 replay, the per-train BL-0 reference (#161, once per
  disruption set), and the feed re-simulation after each accepted order.

The solver is not the bottleneck: the twin re-simulations are. A cycle costs more the later in the day it
runs, because every run starts at midnight.

## CP-SAT against greedy (DSC-07)

16 CP-SAT instances were captured (2 per scenario) and re-solved for 60 s, warm-started with the greedy
schedule. Only 6 have a greedy reference: on the other 10 the loop could not cast the greedy schedule into the
instance (see the fixes below), so the loop solved them cold and so does the re-solve.

- On the 6: at 15 s CP-SAT is no worse than greedy on 5 and better on 5; the sixth (SCN-02-1) is 0.2 %
  worse, so DSC-07 (100 % no worse) is **not met** on this sample. By 30 s CP-SAT is better on all 6 (median
  0.90 of greedy's objective), by 60 s at a median of 0.72.
- In the loop, where the primary solve keeps the frozen decisions and caps the delay at greedy's, 25 of 30
  primary solves were no worse than greedy and 24 better.
- SCN-07-0 (block-instrument failure, disruption cycle) has no CP-SAT plan in 60 s, solved cold.

The 10 instances get their greedy reference once captured again with the fixes; #170 does that with the
pending scenarios.

## Why the VZM-PSA fallback would not meet the budgets

REC-02's fallback shortens the section to VZM-PSA (18 of 22 stations, 142 of 177 km). That removes the
KTV-VZM automatic-block stretch from the model, but the twin re-simulations would still start at midnight
and replay about the same traffic: the cost scales with the hours simulated and the trains in them, not
much with four stations. On these figures a 20 % smaller section would not bring a 140 s P95 to 10 s.

What would:

1. **Fork the twin at the cycle's state** instead of re-simulating from midnight: checkpoint the simulation
   at `now` once per cycle and run every plan, baseline and G3 replay from there over the 2 h horizon only.
   This removes the dependence on the time of day; each run would then cost about the horizon's share of a
   day.
2. **Run the independent runs in parallel**: the baseline, each candidate's G3 and the contrasting re-solves
   do not depend on one another (12 logical CPUs here; CP-SAT already uses 8 workers).
3. **Defer what is not Tier 1**: the contrasting re-solves and the BL-0 reference can follow the first
   option instead of preceding the release.

These are architecture work for the product owner to schedule; they are not in #158.

## Also found: two reasons the greedy warm start was lost (both fixed)

**Float noise.** `schedule_from_trace` matched a train's first operation in the IR against the twin's trace
with the raw time, while the IR rounds its bounds down to whole seconds (`fl`): a train held at KUK since
29323.99999999998 s did not match its bound of 29324 s, the whole hint was dropped and CP-SAT ran cold. That
is why SCN-03 to SCN-08 have no greedy reference above. The trace time is now rounded as the IR rounds.

**Late entries started mid-route.**

A train entering late was placed where its timetable had it by the time it entered (`Sim.run_train`
treated any train entering after its booked time as one already running at the start of the day). SCN-02's
Vande Bharat, 31 min late at KTV, appeared at VZM. The greedy warm start of CP-SAT then failed on every
SCN-02 instance (CP-SAT ran cold, objectives about ten times worse). Fixed in this PR: a train is running at
the start only if it was booked to enter before the run began. SCN-02 is the only scenario with a late
entry; its recorded hash is re-recorded. The other scenarios and the 27 real days are unchanged.
