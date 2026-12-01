# Closed-loop replay of 2025-08-20

Window 8-9 h, options by CP-SAT (primary) + greedy, evaluation auto-accept, identical seed and demand under BL-0 and under the DSS (FR-SCN-05, FR-SCN-08).

## The loop

| What | Value |
|---|---|
| Clock ticks | 61 |
| Plans (cycles) | 53 |
| Longest gap between plans | 5 min |
| Candidate plans verified (G0-G3) / built | 150 / 151 |
| Recommendations released | 54 |
| Accepted (evaluation policy) | 30 |
| Control orders issued | 36 (0 declined) |
| Most options for one decision | 3 |
| Final statuses | COMPLETED 19, EXECUTING 9, EXPIRED 22, PRESENTED 1, SUPERSEDED 3 |
| DIVERGED of released | 0 of 54 (0 %) |
| Material state changes (every plan in force diverges) | 0 |
| Followed up: orders executed as issued / not | 19 / 0 |
| Rolling plan by CP-SAT / cycles | 53 / 53 (greedy fallback 0) |
| CP-SAT plans verified (G0-G3) / solved | 53 / 53 |
| CP-SAT delay objective <= greedy hint | 51 / 51 |
| Frozen decisions imposed (outside the IR) | 960 (0) |
| Plan churn per re-plan (mean, max) | 2.5, 21 |
| Decisions released / with 2+ options / with 2+ precedences | 30 / 20 / 4 |
| Other precedence re-solved / verified / reversed | 19 / 4 / 4 |
| Decisions with 2+ feasible precedences given options of both (incl. orders in force) | 4 / 4 |

## KPIs: DSS against BL-0

### day 2025-08-20

| KPI | DSS | BL-0 |
|---|---|---|
| A2_section_punctuality_pct | 66.67 | 65.66 |
| A2_lop_count | 33 | 34 |
| A4_mean_arrival_delay_min | 18.52 | 18.54 |
| A4_max_arrival_delay_min | 230.91 | 230.91 |
| A5_weighted_delay_train_min | 30610.6 | 30512.6 |
| A6_mean_exit_delay_min | 21.84 | 21.84 |
| A6_median_exit_delay_min | 3.61 | 4.17 |
| A6_p90_exit_delay_min | 86.26 | 84.88 |
| A9_mean_time_lost_min | 23.54 | 23.54 |
| B1_trains_exited | 193 | 193 |
| C1_freight_speed_kmh | 19.03 | 19.12 |
| C2_freight_detention_h | 284.34 | 282.26 |
| F1_unplanned_stops | 566 | 585 |


## Conflicts: lead time and resolution (D1, D2)

The DS-5 conflict log over the window against the ground truth of the DSS arm: a conflict is resolved if it is no longer predicted before its time and no train of it was held at its resource in the ground truth; still-open conflicts are left out of D2.

| KPI | Value | Target |
|---|---:|---|
| Conflicts detected | 264 (0 near-conflicts) | |
| D1 median conflict lead time | 46.5 min | >= 15 min (DSC-05) |
| D2 resolved before occurrence | 70.16 % (134 resolved, 57 occurred, 73 still open) | >= 90 % (DSC-04) |

## Alert load (H1, H2)

| KPI | Value | Target |
|---|---:|---|
| Alerts | 264 (264 conflicts, 0 data quality) | |
| H1 alerts per controller-hour | 264 (1 h, 1 controller) | <= 6 (DSC-09) |
| H2 flood events | 1 (most alerts in one window: 81) | 0 (DSC-09) |
### DSS minus BL-0

| KPI | Delta |
|---|---|
| A2_section_punctuality_pct | +1.01 |
| A2_lop_count | -1 |
| A4_mean_arrival_delay_min | -0.02 |
| A4_max_arrival_delay_min | +0 |
| A5_weighted_delay_train_min | +97.99 |
| A6_mean_exit_delay_min | +0 |
| A6_median_exit_delay_min | -0.56 |
| A6_p90_exit_delay_min | +1.38 |
| A9_mean_time_lost_min | +0 |
| B1_trains_exited | +0 |
| C1_freight_speed_kmh | -0.09 |
| C2_freight_detention_h | +2.08 |
| F1_unplanned_stops | -19 |

Most affected trains (exit delay, min): KSLKJEA_19082025115439 +106.86, HPCVHBTI19082025201302 -91.08, KSLKNDJ_19082025144304 +77.19

### Trains more than 30 min later than BL-0 (exit delay, FV-05)

2 trains, 0 without a recorded reason.

| Train | Later (min) | Reason recorded |
|---|---:|---|
| KSLKJEA_19082025115439 | +106.86 | after the loop window: +0 min against BL-0 when it ended, past the bound at NWP 15:43 under BL-0 dispatching after the window |
| KSLKNDJ_19082025144304 | +77.19 | after the loop window: +0 min against BL-0 when it ended, past the bound at NWP 18:10 under BL-0 dispatching after the window |
