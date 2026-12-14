# RailDSS roadmap

The milestones follow §13 of the RailDSS Software Specification (v2.0, a project artefact). Each milestone
closes with an exit review recorded as a decision record. Status as of 2026-12-14.

| Milestone | Status | Exit review | GitHub milestone |
|---|---|---|---|
| **M0** KTV-PSA ETL and foundations | **Done** | [DR-0002](decisions/0002-m0-exit-review.md) | [M0](https://github.com/Gous0786/RailDSS/milestone/1) |
| **M1** Baseline loop | **Done**, with recorded deviations | [DR-0008](decisions/0008-m1-exit-review.md) | [M1](https://github.com/Gous0786/RailDSS/milestone/2) |
| **M2** Optimiser: MVP demo | **Done**, with deviations; DSS benefit not shown | [DR-0010](decisions/0010-m2-exit-review.md), criteria in [dsc-m2.md](kpi/dsc-m2.md) | [M2](https://github.com/Gous0786/RailDSS/milestone/3) |
| **M3** Uncertainty and disruptions | **Done**, with deviations; DSS benefit still not shown | [DR-0012](decisions/0012-m3-exit-review.md), criteria in [dsc-m3.md](kpi/dsc-m3.md) | [M3](https://github.com/Gous0786/RailDSS/milestone/4) |
| M4 LLM layer | Planned | | |
| M5 Human-in-the-loop learning and trials | Planned | | |
| M6 Advanced (optional) | Planned | | |

## M0-M2 in one line each

- **M0:** canonical schema, KTV-PSA ETL, the published network (now `KTV-PSA-2025-08-r2`), parameter register,
  calibration, licence review.
- **M1:** the twin runs real days; scenario library v0; greedy dispatcher; gates G0-G3; HITL lifecycle
  (TLA+-checked); control chart, mimic, queue, alerts and cards; audit and replay.
- **M2:** CP-SAT rolling horizon as the DSS planner (freeze, stability, line choice, single-line working),
  contrasting options, disruption options, boundary windows, freight LightGBM, comparison arms BL-0/1/2/3/5,
  what-if and management views, library v1 (22 executable scenarios), time-to-quality curves. Met: DSC-03, 05,
  07, 08, 09, 12, 20. Deviations accepted: DSC-06 (Tier 1, disruption), DSC-10, DSC-23, the A5 termination
  penalty, Linux for fast runs. **Not met:** DSC-01, 02, 04, 21, 22, 24 (the DSS against greedy). Not run:
  DSC-11.

## M3: Uncertainty and disruptions (done, with deviations)

**Outcome ([DR-0012](decisions/0012-m3-exit-review.md)).** Every work package below is built. Met: DSC-13, 16
and 19 (passenger prediction, P(conflict) precision, Monte Carlo G3), Z3 G4 against G2 (12 of 22 scenarios),
infeasibility explanations, the MILP cross-check and the DISPLIB benchmark. Not met: the DSS-against-greedy
benefit (DSC-01, 02, 04, 21, 22, 24), DSC-06 Tier 1 (19.8 s on the quiet machine; Tier 2 and the
disruption first plan met), M3-SC-1, 2 and 3; M3-SC-5 is met. Accepted deviations: the seed budget (2 / 1
seeds, no BL-3), the multi-day replay not re-run (#242), the full 08-10 h demo replay not finished (#243), DSC-06 Tier 1, DSC-11. The goals below are
those M3 started with.

M2 built the optimiser but did not show its benefit. CP-SAT beats greedy on its own objective on 38 of 38
instances (DSC-07), yet the day's A5 barely moves. Only the orders of the decisions released reach the
ground truth; the twin dispatches the rest of the plan first come, first served
([DR-0010, root cause](decisions/0010-m2-exit-review.md#not-met-root-cause-carried-to-m3)). M3 fixes that
first, then adds the uncertainty layers.

### Goals

1. **The DSS beats greedy (main goal).** DSC-01, 02, 04, 21, 22 and 24, not met at M2, are met with their
   §12.4 targets.
2. **The DSS is never worse than doing nothing.** BL-2's A5 ≤ BL-0 on every disruption family and on the
   2025-08-20 demo replay. The latest demo run (WSL, 2026-12-04, 08-10 h) gave A5 33,359 against BL-0 30,513
   (+9 %), though P90 exit delay fell 8.7 min and unplanned stops by 30; freight detention rose 22 h. With the
   M3 planner (#243, 2026-12-14) CP-SAT over 08-09 h is +3.3 % (31,516) and the contrast run over 08-08:30 h
   -0.2 %; the 08-10 h run did not finish, so the target is not shown on the full demo window.
3. **Evidence that holds up.** At least 5 seeds per scenario, a deterministic CP-SAT setting for evaluation,
   every value with its spread, and no scenario evaluated with an older planner than the report.
4. **Latency met in full** (DSC-06): greedy plans that verify, so Tier 1 ≤ 10 s and the disruption first plan
   ≤ 60 s P95.
5. **Uncertainty layers** (the spec's own M3 scope): passenger quantile + conformal models (DSC-13), Monte
   Carlo P(conflict) (DSC-16), Monte Carlo G3 (DSC-19), Z3 G4, infeasibility explanations, MILP cross-check,
   DISPLIB benchmark, and the remaining disruption types (SCN-11 in the loop, SCN-17, SCN-18).
6. **DSC-11** judged by an SME panel, or recorded as an MVP deviation by the product owner.

### Work packages

| WP | What | From |
|---|---|---|
| A | DSS benefit: carry the plan into the ground truth, judge options over the KPI horizon, resolve conflicts before they occur | DR-0010 M3-01, M3-03, M3-04 |
| B | Greedy plans that verify; FV-08 and the SCN-05 export; DSC-06 re-measured | M3-02, M3-07 |
| C | Deterministic multi-seed evaluation; library v1 and the multi-day replay re-run; `dsc-m3.md` | M3-05 |
| D | Passenger quantile + conformal, MC P(conflict), MC G3, and their display on the card | spec §13 M3 |
| E | Z3 G4, infeasibility explanations, MILP cross-check, DISPLIB benchmark | spec §13 M3 |
| F | SCN-11 in the loop, SCN-17 and SCN-18, the DSC-11 decision | M3-06, M3-08 |

### Critical path

Deterministic multi-seed evaluation → predicted-against-realised gain attribution → the DSS plan carried into
the ground truth (M3-01) → options judged over the KPI horizon (M3-03) → the multi-day replay and library v1
re-run under 5 seeds (M3-05) → the M3 DSC report → the M3 exit review.

WP-B runs alongside it. WP-D, E and F use the remaining capacity of the two worker lanes and must not delay
the critical path.

### Exit criteria

The spec's §12.5 lists every target with its M2 baseline. In short:

- DSC-01, 02, 04, 21, 22, 24 met over library v1 with ≥ 5 seeds (mean and spread reported).
- DSC-06 met in full on the full section (Linux).
- DSC-13, DSC-16, DSC-19: disruption plans verified with Monte Carlo G3 in < 60 s.
- DSC-11 judged, or the deviation recorded by the product owner.
- BL-2 no worse than BL-0 on any disruption family or on the demo replay. BL-2 differs from BL-1 on at least
  15 of 21 loop scenarios. The realised gain tracks the predicted gain (Spearman ≥ 0.5). Greedy plans
  verify on at least 95 % of cycles.
- DSC-03, 05, 07, 08, 09, 12 and 20 stay met.
- Z3 G4 agrees with G2 on every library v1 plan. Infeasibility explanations name the conflicting
  constraints. The MILP cross-check and the DISPLIB benchmark are published.

A criterion missed at the exit review needs a product-owner decision, as in DR-0010.

### Where to look

- [DR-0010](decisions/0010-m2-exit-review.md): the M2 exit review, root cause of the not-met set and the M3
  carry-over.
- [dsc-m2.md](kpi/dsc-m2.md): every DSC at the M2 exit, with the command behind it (the M3 baseline).
- The GitHub milestone [M3 — Uncertainty & disruptions](https://github.com/Gous0786/RailDSS/milestone/4): the issues, their blocked-by links and the lanes.

**Runs.** Evaluation, latency and replay runs use Linux (WSL 2 on the development machine). The forked twin
needs `os.fork`; on Windows every run replays from midnight, 5-10× slower (DR-0010 D5).
