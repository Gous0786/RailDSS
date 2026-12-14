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

## M3 re-measurement on a quiet machine (#244, 2026-12-14)

After #222 (the plan's orders), #223 (G3's settle horizon), #228 (greedy plans that verify) and #233 (Monte Carlo
G3), `benchmark latency` ran on **all 24 executable scenarios** (219 option cycles) in WSL, then `curves` on the 48
captured instances, **alone on the machine** (nothing else running on WSL; the first run, in #271, shared it with
other evaluations at load 9-17 and was an upper bound). Every cycle is timed as it runs; the disruption first plan
includes Monte Carlo G3 (`first_released_s`, DSC-19).

| Measure (P95) | M2 (#170) | M3, loaded (#271) | **M3, quiet (this run)** | Budget | Met |
|---|---:|---:|---:|---:|---|
| Tier 1: first verified option | 26.9 s | 26.1 s | **19.8 s** (P50 4.0 s, max 26.4 s, 198 cycles) | 10 s | no |
| Tier 2: optimised options | 29.6 s | 48.2 s | **30.0 s** (P50 23.5 s, max 38.1 s, 206 cycles) | 30 s | yes, by 0.0 s |
| Disruption first plan, Monte Carlo included | 74.6 s | 61.0 s | **25.3 s** (P50 10.0 s, 13 cycles) | 60 s | **yes** |

- **Disruption first plan (DSC-19) is met with room:** 25.3 s at most. Four of the 13 disruption cycles replayed an
  option under Monte Carlo G3 (the others had none beating the no-change guard): SCN-06 13.2 s (Monte Carlo
  6.5 s), SCN-10 13.2 s (6.4 s), SCN-17 24.6 s (17.9 s) and SCN-08 25.3 s (18.5 s). The other 9 give a first plan in
  6.9-13.6 s. The loaded run's 61.0 s (SCN-17) was the machine.
- **Tier 2 is met, on the edge** (30.0 s against 30 s; the margin is the CP-SAT limit and 2 h of simulated time per
  run, as in M2). The loaded run's 48.2 s was contention.
- **Tier 1 is still missed (19.8 s against 10 s)**, as in M2, and for the same reason: routine cycles where the greedy
  plan and the contrasts fail verification take CP-SAT's first verified option at the end of the cycle (within Tier 2's
  budget). It is a plan-quality question, not a latency one, and the M2 deviation on Tier 1 stands.
- **DSC-07 at 15 s is met again:** CP-SAT no worse than greedy on 40 of 40 and better on 40 of 40 (the six that were
  above greedy at 15 s in the loaded run were contention).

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
