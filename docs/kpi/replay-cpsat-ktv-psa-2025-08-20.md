# Closed-loop replay of 2025-08-20

Window 8-9 h, options by CP-SAT (primary) + greedy, evaluation auto-accept, identical seed and demand under BL-0 and under the DSS (FR-SCN-05, FR-SCN-08).

## The loop

| What | Value |
|---|---|
| Clock ticks | 61 |
| Plans (cycles) | 57 |
| Longest gap between plans | 4 min |
| Candidate plans verified (G0-G3) / built | 155 / 176 |
| Recommendations released | 20 |
| Accepted (evaluation policy) | 17 |
| Control orders issued | 65 (0 declined) |
| Most options for one decision | 3 |
| Final statuses | COMPLETED 6, DIVERGED 3, EXECUTING 6, EXPIRED 3, SUPERSEDED 2 |
| DIVERGED of released | 3 of 20 (15 %) |
| Material state changes (every plan in force diverges) | 0 |
| Followed up: orders executed as issued / not | 6 / 3 |
| Not as issued | revised by REC-0011; revised by REC-0018; revised by REC-0020 |
| Rolling plan by CP-SAT / cycles | 56 / 57 (greedy fallback 1) |
| CP-SAT plans verified (G0-G3) / solved | 56 / 57 |
| CP-SAT delay objective <= greedy hint | 57 / 57 |
| Frozen decisions imposed (outside the IR) | 903 (0) |
| Plan churn per re-plan (mean, max) | 1.5, 13 |
| Decisions released / with 2+ options / with 2+ precedences | 13 / 2 / 0 |
| Other precedence re-solved / verified / reversed | 7 / 6 / 6 |
| Decisions with 2+ feasible precedences given options of both (incl. orders in force) | 0 / 2 |

## KPIs: DSS against BL-0

### day 2025-08-20

| KPI | DSS | BL-0 |
|---|---|---|
| A2_section_punctuality_pct | 66.67 | 65.66 |
| A2_lop_count | 33 | 34 |
| A4_mean_arrival_delay_min | 18.63 | 18.54 |
| A4_max_arrival_delay_min | 248.97 | 230.91 |
| A5_weighted_delay_train_min | 31515.5 | 30512.6 |
| A6_mean_exit_delay_min | 22.98 | 21.84 |
| A6_median_exit_delay_min | 4.17 | 4.17 |
| A6_p90_exit_delay_min | 56.09 | 84.88 |
| A9_mean_time_lost_min | 24.68 | 23.54 |
| B1_trains_exited | 193 | 193 |
| C1_freight_speed_kmh | 18.76 | 19.12 |
| C2_freight_detention_h | 291.38 | 282.26 |
| F1_unplanned_stops | 572 | 585 |


## Conflicts: lead time and resolution (D1, D2)

The DS-5 conflict log over the window against the ground truth of the DSS arm: a conflict is resolved if it is no longer predicted before its time and no train of it was held at its resource in the ground truth; still-open conflicts are left out of D2.

| KPI | Value | Target |
|---|---:|---|
| Conflicts detected | 279 (0 near-conflicts) | |
| D1 median conflict lead time | 44.8 min | >= 15 min (DSC-05) |
| D2 resolved before occurrence | 67.45 % (143 resolved, 69 occurred, 67 still open) | >= 90 % (DSC-04) |

## Alert load (H1, H2)

| KPI | Value | Target |
|---|---:|---|
| Alerts shown | 8 (8 conflicts, 0 data quality) | |
| H1 alerts per controller-hour | 8 (1 h, 1 controller) | <= 6 (DSC-09) |
| H2 flood events | 0 (most alerts in one window: 4) | 0 (DSC-09) |
| Raw alerts of the detector | 279 | |
| Raw H1 / H2 | 279 per controller-hour / 1 flood events | |
| Folded away by the manager | 51 repeats, 30 covered by a recommendation, 21 grouped, 3 rate-limited | |
### DSS minus BL-0

| KPI | Delta |
|---|---|
| A2_section_punctuality_pct | +1.01 |
| A2_lop_count | -1 |
| A4_mean_arrival_delay_min | +0.09 |
| A4_max_arrival_delay_min | +18.06 |
| A5_weighted_delay_train_min | +1002.88 |
| A6_mean_exit_delay_min | +1.14 |
| A6_median_exit_delay_min | +0 |
| A6_p90_exit_delay_min | -28.79 |
| A9_mean_time_lost_min | +1.14 |
| B1_trains_exited | +0 |
| C1_freight_speed_kmh | -0.36 |
| C2_freight_detention_h | +9.12 |
| F1_unplanned_stops | -13 |

Most affected trains (exit delay, min): HDCGVSPS17082025170856 +363.45, MMHRMCS_19082025184346 +341, EMTYTLHR19082025222850 +320.6

### Trains more than 30 min later than BL-0 (exit delay, FV-05)

11 trains, 0 without a recorded reason.

| Train | Later (min) | Reason recorded |
|---|---:|---|
| HDCGVSPS17082025170856 | +363.45 | after the loop window: +0 min against BL-0 when it ended, past the bound at KUK 31:49 under BL-0 dispatching after the window |
| MMHRMCS_19082025184346 | +341 | after the loop window: +0 min against BL-0 when it ended, past the bound at DUSI 17:06 under BL-0 dispatching after the window |
| EMTYTLHR19082025222850 | +320.6 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 21:41 under BL-0 dispatching after the window |
| MGPVGAYA18082025210601 | +37.79 | after the loop window: +0 min against BL-0 when it ended, past the bound at TIU 12:56 under BL-0 dispatching after the window |
| 22643@2025-08-19 | +34.22 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 23:10 under BL-0 dispatching after the window |
| 22820@2025-08-20 | +34.22 | after the loop window: +0 min against BL-0 when it ended, past the bound at NWP 22:48 under BL-0 dispatching after the window |
| 22842@2025-08-20 | +34.22 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 23:27 under BL-0 dispatching after the window |
| 58532@2025-08-20 | +34.21 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 22:54 under BL-0 dispatching after the window |
| MLGCJSPK15082025131119 | +34.21 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 22:37 under BL-0 dispatching after the window |
| RYD_TLHR20082025071131 | +34.21 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 23:42 under BL-0 dispatching after the window |
| RYD_TLHR20082025145519 | +34.21 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 22:17 under BL-0 dispatching after the window |
