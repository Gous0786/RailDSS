# Monte Carlo G3 (#233, M3-D3; FR-VER-05, DSC-19)

The deterministic G3 replays a plan once, in the twin without noise. Monte Carlo G3 replays each option about to be released `ver.mc_g3.samples` times (50) from the cycle's state, with the twin's run-time and dwell noise from the fork on (replay k seeded `seed + k`). An option is released only if:

- **P(hard)** ≤ `max_p_hard` (0): a hard replay has a FAIL-level rule broken on its executed trace;
- **P(deadlock)** < `max_p_deadlock` (0.01): a deadlock replay has a deadlocked or stuck train.

Two kinds of result are reported but do not block a release:

- **Refused steps** (`p_refused`): a planned step the twin did not take, because another train was where the plan put this one. This measures how robust the plan is, not whether it is safe.
- **Noise rules** (`noise_rules`, reported as `p_noise`): rules that the noise alone breaks, whatever the plan.
  - **VER-LSP-01:** a leg run faster than the line speed under a run-time factor below 1 (#266).
  - **VER-FRZ-01:** a frozen departure time that a train running late under the noise cannot keep. This is plan adherence, not safety.

The safety rules stay gated: block, headway, crossing, capacity, speed restriction, maintenance and single-line working. Each rule broken in any replay has its share on the candidate record, `rule:<id>`.

By default Monte Carlo G3 runs in disruption cycles (`ver.mc_g3.tier: disruption`, the refined/disruption tier, NFR-PERF-04). The deterministic G3 stays the Tier 1 path.

## Evidence

Both runs use the DSS arm (CP-SAT) on WSL 2 with 6 cores (`opt.parallel.workers` 6), 2026-12-11.

**Speed.** 50 replays of SCN-03's greedy plan, 2 h horizon: **6.4 s**. The parent warms the twin's caches once per day (11.4 s), so the forked workers inherit them.

**Every cycle replayed.** The 8 disruption families (SCN-02 to 07, 09, 10), each in a 20-min window, with `MC_TIER=all`. The per-scenario files are in [`docs/kpi/mc-g3/`](../kpi/mc-g3/).

- **Options replayed:** 20, in 14 cycles.
- **Rejected:** 2, each with P(deadlock) 0.02.
- **Released:** 18. Every one has **P(hard) 0** and **P(deadlock) 0**.
- **Monte Carlo time:** 7.0–17.7 s per option, 8.3–35.5 s per cycle (cycles with 2–3 options to replay).
- **Disruption first plan, Monte Carlo included** (DSC-19, budget 60 s), over the 7 disruption cycles: 9.2, 9.6, 10.4, 12.5, 17.0, 24.0 and 26.3 s.
  - P95 25.6 s; maximum 26.3 s.
  - SCN-06 and SCN-10 replayed options (11.2 s each); in the other 5, no option beat the no-change guard.

**Before VER-FRZ-01 was a noise rule.** The same run rejected 20 of 24 options, with P(hard) between 0.62 and 1.0. On SCN-03, the per-rule shares show that VER-FRZ-01 was the only rule broken: under the noise, a train frozen to leave at a time arrives too late to keep it.

**Mutation catch.** The deterministic G3 and the rule catalogue are unchanged. `tests/verifier/test_mutation.py` passes (100 %).

The script that produced these files drives `scenarios.loop_for(world, scenario, "DSS", 20 min)` with `loop.mc_tier` set, and records each option cycle's `first_plan_s`, `mc_s`, `first_released_s`, candidates (with `mc`) and released options.
