# RailDSS documentation

Start with the [project README](../README.md) for setup, one-command runs and status. Then read
[architecture.md](architecture.md) for the pipeline, package map, import boundaries and data flow.
The published network is `KTV-PSA-2025-08-r2`.

**Where the project stands:** [roadmap.md](roadmap.md). M0-M3 are done: M2 and M3 with deviations
([DR-0010](decisions/0010-m2-exit-review.md), [DR-0012](decisions/0012-m3-exit-review.md)). The M3 exit review
judges every §12.5 criterion against [dsc-m3.md](kpi/dsc-m3.md) and carries the not-met set to M4.

## Decision records ([index](decisions/README.md))

| Record | Subject |
|---|---|
| [DR-0001](decisions/0001-licence-review-m0.md) | M0 licence review (train-graph component, Grafana, DEM/OSM, DISPLIB) |
| [DR-0002](decisions/0002-m0-exit-review.md) | M0 exit review and M1 carry-over |
| [DR-0003](decisions/0003-od-04-05-25-policy-rules-horizon.md) | Precedence policy, rule-catalogue ownership, planning horizon (OD-04, OD-05, OD-25) |
| [DR-0004](decisions/0004-od-33-mvp-extent.md) | MVP extent: the full KTV-PSA section, not the VZM-PSA fallback (OD-33, REC-02) |
| [DR-0005](decisions/0005-dsc10-passenger-per-train-reference.md) | DSC-10 passenger KPI against each train's own booked time |
| [DR-0006](decisions/0006-network-version-governance.md) | Network version governance (content hash; a content change needs a new label) |
| [DR-0007](decisions/0007-static-table-version-stamps.md) | Version stamps of static tables |
| [DR-0008](decisions/0008-m1-exit-review.md) | **M1 exit review**: criteria evidence, deviations, M2 carry-over |
| [DR-0009](decisions/0009-m2-product-owner-decisions.md) | **M2 product-owner decisions**: DSC-10 residual accepted, A5 termination penalty kept, DSC-23 deviation (LightGBM stays default) |
| [DR-0010](decisions/0010-m2-exit-review.md) | **M2 exit review**: every DSC against its target, deviations, the not-met DSS-benefit criteria and their root cause, M3 carry-over |
| [DR-0011](decisions/0011-dsc11-sme-face-validity.md) | **DSC-11**: an SME panel, or an MVP deviation recorded by the product owner |
| [DR-0012](decisions/0012-m3-exit-review.md) | **M3 exit review**: every §12.5 criterion against `dsc-m3.md`, deviations (the seed budget, the multi-day and demo replays not re-run, DSC-06, DSC-11), the not-met root causes, M4 carry-over |

## KPIs and evaluation

- [**M3 success criteria**](kpi/dsc-m3.md) (spec §12.5, #245): every §12.5 criterion (the carried DSCs, DSC-13/16/19,
  M3-SC-1..5) with its spread over seeds, status and command (`dsc-report --m3 --write`).
- [**M2 demo success criteria**](kpi/dsc-m2.md): every DSC value over library v1 against its target, with the
  command that produced it and the deviations the product owner accepted (#170). The M3 baseline.
- [Evaluation of library v1](kpi/evaluation/), one report and JSON per scenario (BL-0/1/2/3/5; #168, #170, #216),
  and the [evaluation export](kpi/evaluation-export.md) the management view reads (#173).
- [Closed-loop replay of 2025-08-20](kpi/replay-ktv-psa-2025-08-20.md): DSS (greedy options, 08-10 h) against
  BL-0, the demo replay. Variants: [CP-SAT as the primary planner](kpi/replay-cpsat-ktv-psa-2025-08-20.md)
  (08-09 h, #152) and [contrasting options](kpi/replay-contrast-ktv-psa-2025-08-20.md) (08-08:30 h, #154).
- [Replay determinism](kpi/replay-determinism-2025-08-20.md) (DSC-12, #164).
- [Multi-day replay](kpi/multi-day-replay.md): BL-1 and BL-2 against BL-0 on five real days (DSC-21, DSC-22;
  #169, before #216).
- [SCN-22: the 27 real freight days against BL-5](kpi/real-days-bl5.md) (DSC-20, #166) and
  [freight detention and baseline realism](kpi/freight-detention-dsc20.md) (#145).
- Alert load (DSC-09, #209): [the tuned nominal days](kpi/alert-load-nominal.md) and
  [the other nominal days](kpi/alert-load-holdout.md).
- [KPIs of the v0 scenarios](kpi/scenarios-v0.md): BL-0 and the decision loop.
- [KPIs of the disruption-option scenarios](kpi/scenarios-disruption-options.md) (#155),
  [boundary acceptance windows on SCN-23](kpi/scenarios-exit-windows.md) (#157) and
  [CP-SAT on the 3-line block, line blocks and single-line working](kpi/cpsat-lines-slw.md) (#153).
- [Historical reference KPIs](kpi/historical-reference-ktv-psa.md) (BL-5, from the freight log), with
  its [JSON](kpi/historical-reference-ktv-psa.json).
- [BL-0 against the historical day](kpi/bl0-reference-check-2025-08-20.md): the K1 reference check.
- [ETA accuracy on held-out real freight days](dss/eta-evaluation.md).
- [Freight run-time model: quantile LightGBM per block](dss/freight-runtime-model.md) (DSC-23: coverage met, P50 MAE 6.4 % against the 10 % target, a deviation accepted in DR-0009).
- [Passenger prediction: quantile models with conformal intervals](dss/passenger-prediction.md) (DSC-13, #231):
  trained on the twin's synthetic passenger running (REC-15); coverage and MAE at 30 min against persistence.

## Twin and calibration

- [Running-time calibration report](twin/runtime-calibration.md) (DSC-10: freight met; the passenger residual is accepted as a
  documented limitation, DR-0009) and the [passenger residual](twin/passenger-residual.md).
- [Solver-facing IR, DISPLIB-style](twin/displib-ir.md) and the [DISPLIB cross-check](twin/displib-crosscheck.md).
- Scenarios: [`scenarios/v0`](../scenarios/v0/INDEX.md) (10 scenarios) and [`scenarios/v1`](../scenarios/v1/INDEX.md)
  (14 more); library v1 is both, 24 scenarios executable in the twin.

## Reviews

- [M1 face-validity review](review/m1-face-validity.md) (historical chart comparison, FV-01 to FV-06).
- [M2 face-validity review, round 2](review/m2-face-validity.md) (five charts after the twin fixes, status of FV-01 to FV-06, FV-07 and FV-08).

## DSS, optimiser and orchestrator

- [Decision orchestrator](dss/orchestrator.md) (DS-9, the rolling loop).
- [Gain attribution](dss/gain-attribution.md): what each cycle's orders realise in the day's A5 against what G3
  predicted (#221, M3-SC-2; the baseline before #222).
- [Plan-window orders](dss/plan-window-orders.md): the accepted plan's decisions in the freeze window reach the
  ground truth (#222, M3-01); the SCN-09 A/B, four disruption families and the demo replay.
- [Judging options over a horizon that matches A5](dss/judge-horizon.md) (#223, M3-A3): the settle horizon,
  predicted against realised gain on both horizons, the release-guard sweep and the latency A/B.
- [D2: why conflicts come too late](dss/d2-too-late.md) (#225, M3-A5): the breakdown on top of #222/#223, the
  too-late split, and the decided trains' lookahead before and after; [the breakdown](kpi/d2-unaddressed.md).
- [D2's short-notice misses and the first-tick rule](dss/short-range-conflicts.md) (#262, M3-A6): why short-range conflicts
  are reported late, the headway fix, the first-tick rule, and D2 before and after.
- [Monte Carlo P(conflict) and the alert threshold](dss/p-conflict.md) (#232, M3-D2, DSC-16): the threshold
  calibrated on 10 scenarios and checked on 13 held out.
- [Monte Carlo G3](verifier/mc-g3.md) (#233, M3-D3, DSC-19): each option to be released replayed 50 times under the
  twin's noise, P(hard) and P(deadlock) gating the release; speed and the disruption first plan.
- [CP-SAT latency spike](optimiser/cpsat-latency-spike.md) on the full section (the evidence for DR-0004).
- [Latency on the full section and time-to-quality curves](optimiser/time-to-quality.md) (DSC-06, DSC-07), with [its reading and the REC-02 condition](optimiser/latency-reading.md).

## Data and ETL

- [KTV-PSA mapping](etl/mapping-ktv-psa.md): COA master tables to the canonical schema.
- [Data-quality baseline](etl/dq/ktv-psa-baseline.md) (DQ-14 to DQ-22).
- [Boundary review](etl/boundary-review-ktv-psa.md).
- [Dummy-data catalogue](data/dummy-data-catalogue.md) and [dummy parameter values](params/dummy-values.md).

## Licensing

- [DISPLIB licence request](licensing/displib-licence-request.md) (OD-17).
