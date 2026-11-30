# DR-0009: M2 product-owner decisions: DSC-10 residual, the A5 termination penalty, the DSC-23 run-time model

| Field | Value |
|---|---|
| Spec references | §12.4 DSC-10 (rev. v1.7), DSC-23; FR-PRED-11; FR-KPI (A5); FR-OPT-11; DR-0008 M2-01 |
| Issues | #150 (this record), #137 (DSC-10 reference), #153 and PR #193 (A5 and terminations), #156, #159 and PR #207 (LightGBM) |
| Date | 2026-11-30 |
| Status | **Accepted** (PR merged). The three decisions were given by the product owner on 2026-11-30 |
| Supersedes | Nothing. It closes the open items of DR-0005 (the shortfall "stays documented for product-owner review") and DR-0008 D1 |

## Context

Three items were waiting for the product owner: the DSC-10 passenger timing shortfall, a change to the A5 KPI made
while building the disruption options, and a missed accuracy target of the freight run-time model. Each carried a
recommendation in its own issue or PR; this record keeps the decisions, their evidence and their treatment at the M2
exit in one place.

## Decision 1: DSC-10 passenger timing residual is accepted as a documented limitation

**Decided.** The residual is accepted. About **32 % of passenger spans (98 of 307, 31.9 %)** are within ±1 min of their
own train's booked net time, against the 95 % target. The target is **not met and is not changed**; the shortfall is a
documented limitation of the MVP, not a defect to fix in M2.

Evidence:

- Any per-leg model has a ceiling of about **52 %** (160 of 307 spans; 164 with a value per train class), even before
  the speed limits. The rest is time the WTT books for individual trains beyond the labelled allowances, for example
  PUN to PSA at 1,140 s for some trains and 540 s for others (per-train WTT padding).
- Reaching 95 % would need per-train timing data or per-train fitting, which DSC-10 forbids. No such data is available.
- Variants that score higher (133 to 145 of 307) do so only by letting legs run faster than the line speed, and the
  verifier rejects those plans (VER-LSP-01).
- Sources: [DR-0005](0005-dsc10-passenger-per-train-reference.md),
  [passenger residual](../twin/passenger-residual.md), [calibration report](../twin/runtime-calibration.md).

Treatment at the M2 exit:

- DSC-10 is reported as **met for freight** (59 of 64 blocks within ±15 %, 92.2 %, target 90 %) and **accepted as a
  documented limitation for passenger timing** (31.9 %, ceiling 52 %). It is not listed as an open defect.
- The passenger KPIs of the DSS are quoted as a difference against BL-0 on the same twin, never against an absolute
  passenger delay (the dataset has no passenger actuals).
- It is reopened only if per-train passenger timing data becomes available.

## Decision 2: the A5 change for short-terminated and cancelled trains is kept

**Decided.** The change of PR #193 stays. A short-terminated or cancelled train adds its class weight times
`opt.disruption.terminate_penalty_min` (120 passenger delay-minutes, register `opt.disruption`) to A5. This is
the same penalty the planner ranks the option with.

Evidence:

- Before the change, the later delay of a terminated train simply vanished from A5. On SCN-20 that made the greedy loop
  (BL-1) look 258 weighted train-minutes better than the DSS only because it had terminated two trains (B1 173 against
  175).
- With the penalty, A5 charges a termination what the planner charges, so a plan cannot win by removing trains.
- Where it is described: [orchestrator](../dss/orchestrator.md) ("A5 and terminations"),
  [CP-SAT on lines and single-line working](../kpi/cpsat-lines-slw.md).

Treatment at the M2 exit:

- A5 values computed before PR #193 are not comparable with those after it for any run that terminates a train; the
  evaluation and multi-day reports quote A5 with the penalty.
- The penalty is a register parameter (`opt.disruption.terminate_penalty_min`) and may be changed by a register edit with
  a new network version; it is not a decision to revisit casually.

## Decision 3: LightGBM stays the default freight run-time model; the 10 % target is a recorded deviation

**Decided.** `pred.freight_runtime_model` stays `lightgbm`. DSC-23's P50 MAE criterion is **not met** and is recorded as
a **deviation** (the 10 % target is not changed in the spec).

Evidence ([freight-runtime-model.md](../dss/freight-runtime-model.md), [eta-evaluation.md](../dss/eta-evaluation.md);
20 training days, 7 held-out days, 4,979 block runs):

| DSC-23 criterion | Target | Result | Status |
|---|---|---:|---|
| P50 MAE against the empirical per-block median | at least 10 % better | **6.4 %** (7.79 against 8.32 min; 6.0 % against the block alone) | **Not met: deviation** |
| P10 to P90 coverage | 75 % to 85 % | 80.0 % | Met |

- DS-4 multi-step ETA MAE is better with LightGBM at every horizon: 14 % at 15 min (3.6 against 4.2), 16 % at 30 min,
  12 % at 60 min and 4 % at 120 min.
- The gain per block is small because runs over 60 min (3.9 % of runs, 36.1 % of the error) are holds that nothing known
  at the start of the block explains. LightGBM (7.79) already beats the best any per-block table could do on the
  held-out days (8.06).
- About 20 feature and tuning variants were tried; the best (7.4 %) needs features DS-4 cannot know for a block further
  down the path.

Treatment at the M2 exit:

- DSC-23 is reported as **partly met**: coverage met, MAE target missed by 3.6 points, deviation accepted, ETA accuracy
  better at every horizon.
- The model has a fallback: a block with fewer than `runtime.calibration.min_samples` training runs uses the empirical
  table, and `pred.freight_runtime_model = empirical` restores the old behaviour.
- It is revisited if a feature known to DS-4 for downstream blocks is found (for example the previous block's pace), or
  if more log days are available.

## Consequences

- #150 is closed by this record. DR-0008 D1 is handled by Decision 1; the M2 exit review lists DSC-10 and DSC-23 as
  above.
- No code or register value changes. DR-0005, DR-0008, the passenger-residual note and the index point here.
- Documents generated by commands (`runtime-calibration.md`, `freight-runtime-model.md`) are not edited by hand; their
  statements stay as generated, and this record is the place where the status is set.
