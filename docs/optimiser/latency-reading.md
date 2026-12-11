# Latency on the full section: reading and the REC-02 condition (issues #158, #213, #170; DSC-06, REC-02, REC-03)

The figures are in [time-to-quality.md](time-to-quality.md), generated from
[`time-to-quality.json`](time-to-quality.json) by `python -m raildss_orchestrator benchmark`. This page says
what they mean and what follows from them.

## What is measured

The decision loop with CP-SAT as the primary planner (the DSS arm) runs on the full KTV-PSA section, on
each library v1 scenario, in a 20 min window: around the scenario's first disruption, or from its busiest
hour. Every cycle that builds options is timed, as it runs:

- **Tier 1:** the time to the first verified option (greedy plan, G0-G2 and the deterministic G3);
- **Tier 2:** the whole cycle (the optimised options, the contrasting re-solves and their verification);
- **Disruption:** the first verified plan of a cycle a disruption triggers.

All 22 executable scenarios are measured (205 option cycles): SCN-01 to SCN-08 in #213, SCN-09 to SCN-24 in
#170 (`benchmark latency SCN-09 ...` in two batches, each inside 2 h, then `benchmark curves`).

## M3 re-measurement (#244, 2026-12-11)

After #222 (the plan's orders), #223 (G3's settle horizon), #228 (greedy plans that verify) and #233 (Monte Carlo
G3), `benchmark latency` ran on **all 24 executable scenarios** (219 option cycles) in WSL, then `curves` on the 48
captured instances. Every cycle is timed as it runs; the disruption first plan includes Monte Carlo G3
(`first_released_s`, DSC-19).

| Measure (P95) | M2 (#170, 22 scenarios) | M3 (#244, 24 scenarios) | Budget | Met |
|---|---:|---:|---:|---|
| Tier 1: first verified option | 26.9 s | **26.1 s** (P50 6.2 s, 197 cycles) | 10 s | no |
| Tier 2: optimised options | 29.6 s | **48.2 s** (P50 27.3 s, max 84.6 s, 206 cycles) | 30 s | no |
| Disruption first plan, Monte Carlo included | 74.6 s | **61.0 s** (P50 15.7 s, max 61.0 s, 13 cycles) | 60 s | no, by 1.0 s |

- **Disruption first plan (DSC-19).** Of the 13 disruption cycles, 4 replayed an option under Monte Carlo G3
  (`ver.mc_g3.tier` is `disruption`; in the other 9 no option beat the no-change guard, so nothing was replayed).
  Their first plan with Monte Carlo: SCN-06 22.9 s (Monte Carlo 10.6 s), SCN-10 23.2 s (15.2 s), SCN-08 35.9 s
  (27.7 s) and **SCN-17 61.0 s (42.8 s)**. The other 9 cycles give a first plan in 7.0-22.4 s. The only cycle over
  60 s is SCN-17's: five TSRs at once and the slowest Monte Carlo (42.8 s for the replays of its options).
  Without it the P95 is 35.9 s. Against M2 (74.6 s) the disruption first plan is faster, since the greedy plan
  verifies more often (#228) and 50 replays take 10-43 s on a loaded machine.
- **Tier 1 is unchanged (26.1 s)** and **Tier 2 is 18.6 s over its M2 figure.** Routine cycles run no Monte Carlo
  (`tier` disruption), so Tier 2's growth is the optimiser's and the machine's: the cycle also builds the plan's
  window orders (#222) and keeps G3's longer settle (#223).
- **The machine was not quiet.** The latency batches ran while WSL also ran the multi-day replay and the other
  lane's evaluation runs (load average 9-17 on 6 CPUs), so every figure here is an upper bound and the
  contention is part of the Tier 2 and Tier 1 misses. A re-measurement on an idle machine is **pending**; the
  same command gives it (`benchmark latency` in three batches of 8 scenarios, about 65 minutes each).
- **DSC-07 at 15 s** is 34 of 40 (no worse than greedy), against 38 of 38 in M2: SCN-02-0, SCN-02-1, SCN-05-0,
  SCN-16-0, SCN-16-1 and SCN-24-0 are still 0.2-9.5 % above greedy's objective at 15 s and below it by 60 s
  (40 of 40 better at 60 s). The curves were re-solved while the multi-day replay used the other cores, so these
  six are suspect for the same reason.

## Result (M2, #170; superseded by the table above)

| Measure (P95) | #158: every run from midnight (8 scenarios) | #213: forked (SCN-01..08) | #170: forked, all 22 | Budget |
|---|---:|---:|---:|---:|
| Tier 1: first verified option | 140 s | 25.8 s (P50 6.5 s) | 26.9 s (P50 6.0 s, 124 cycles) | 10 s |
| Tier 2: optimised options | 184 s | **29.6 s** (P50 24.8 s) | **29.6 s** (P50 23.8 s, max 34.7 s, 193 cycles) | 30 s |
| Disruption: first verified plan | 192 s (6 cycles) | 70.8 s (P50 7.2 s, 6 cycles) | 74.6 s (P50 7.2 s, 12 cycles) | 60 s |

- **Tier 2 is met**, narrowly, over the whole library: the margin is the CP-SAT limit (15 s) plus 2 h of
  simulated time per run.
- **Tier 1 and the disruption first plan are met wherever the greedy plan verifies.** Over the 78 routine cycles
  (of 124 with an option) whose first verified option is the greedy plan, a disruption option or a contrast,
  Tier 1 is P50 4.2 s, P95 8.8 s and at most 12.8 s. The P95 above comes from the other 46 routine cycles:
  there the greedy plan and the contrasts fail G2 or G3, and the first verified option is CP-SAT's, at the end
  of the cycle (16.9-29.6 s, within Tier 2's budget). The two slow disruption cycles (70.8 s and 74.6 s) are
  the same case with the disruption time limit (`opt.time_limit_s.disruption`, 60 s); the other ten
  disruption cycles give a first plan in 5.2-8.8 s.
- 69 of the 205 cycles release no verified option at all.
- The product owner accepted the Tier 1 and disruption misses as M2 deviations on 2026-12-02; reducing how
  often the greedy plan fails verification is an M3 follow-up ([DSC report](../kpi/dsc-m2.md)).

The remaining misses are therefore not latency: they are how often the greedy plan fails verification.
That is a plan-quality question for the next milestone, not a reason for the REC-02 fallback.

**The REC-02 fallback condition is recorded as the report states it (Tier 1 and the disruption first plan
miss their P95), with this reading: on the cycles where a greedy-side option verifies, all three budgets are
met on the full section.**

## How (issue #213)

- **Forks.** Each twin run of a cycle forks a template held at the cycle's time instead of simulating
  the day from midnight. The runs go in parallel, up to `opt.parallel.workers`. A fork is the run from
  midnight event for event, or the run goes from midnight (`raildss_twin.fork`). The orchestrator page has
  the details.
- **CP-SAT first.** CP-SAT, the cycle's longest chain (its warm start, the instance, the 15 s solve and its
  G3), starts first, in a process of its own.
- **The world feed runs on.** It no longer simulates the day again after each accepted order (8 s per order
  before).
- **Day plans built once.** `run.plans_for` builds the day's plans once instead of about seven times a cycle.

## Machine

The forked figures are from Linux (WSL 2 on the same workstation, 6 CPUs; `os.fork` is POSIX only). On
Windows every run still goes from midnight, as in #158, with only the world feed and the day plans
faster. The CI runs Linux. Deployment is Linux (the Docker compose files).

## CP-SAT against greedy (DSC-07)

44 CP-SAT instances were captured (2 per scenario) and re-solved for 60 s, warm-started with the greedy
schedule. With the two warm-start fixes below, 38 have a greedy reference (6 in #158, 13 in #213 over SCN-01..08).

- **On the 38: at 15 s CP-SAT is no worse than greedy on all 38 and better on all 38. DSC-07 is met.** Its
  objective is a median 0.91 of greedy's at 15 s, 0.85 at 30 s and 0.73 at 60 s.
- In the loop, where the primary solve keeps the frozen decisions and caps the delay at greedy's, all 162
  primary solves returned a plan, and 132 were better than greedy.
- The 6 without a reference (SCN-03-0, SCN-04-0, SCN-07-0, SCN-14-0, SCN-15-0, SCN-20-0) are instances whose
  greedy schedule still cannot be cast into the instance, so they are solved cold. SCN-07-0 (a block-instrument
  failure) has no plan in 60 s.

## Why the VZM-PSA fallback would not change this

REC-02's fallback shortens the section to VZM-PSA (18 of 22 stations, 142 of 177 km). After #213, the
cycle's time is the 15 s CP-SAT limit and 2 h of simulated time per run; a 20 % smaller section would shave
little of either. The misses that remain come from plans failing verification, which a shorter section does
not cure either.

## Also found in #158: two reasons the greedy warm start was lost (both fixed)

**Float noise.** `schedule_from_trace` matched a train's first operation in the IR against the twin's trace
with the raw time, while the IR rounds its bounds down to whole seconds (`fl`). A train held at KUK since
29323.99999999998 s did not match its bound of 29324 s, so the whole hint was dropped and CP-SAT ran cold.
The trace time is now rounded as the IR rounds.

**Late entries started mid-route.** A train entering late was placed where its timetable had it by the time
it entered (`Sim.run_train` treated any train entering after its booked time as one already running at the
start of the day). SCN-02's Vande Bharat, 31 min late at KTV, appeared at VZM. CP-SAT then ran cold on every
SCN-02 instance. Now a train counts as running at the start only if it was booked to enter before the run
began.
