# Closed-loop replay of 2025-08-20

Window 8-8.5 h, options by greedy, evaluation auto-accept, identical seed and demand under BL-0 and under the DSS (FR-SCN-05, FR-SCN-08).

## The loop

| What | Value |
|---|---|
| Clock ticks | 31 |
| Plans (cycles) | 24 |
| Longest gap between plans | 5 min |
| Candidate plans verified (G0-G3) / built | 26 / 26 |
| Recommendations released | 7 |
| Accepted (evaluation policy) | 7 |
| Control orders issued | 26 (0 declined) |
| Most options for one decision | 1 |
| Final statuses | COMPLETED 4, EXECUTING 2, SUPERSEDED 1 |
| DIVERGED of released | 0 of 7 (0 %) |
| Material state changes (every plan in force diverges) | 0 |
| Followed up: orders executed as issued / not | 4 / 0 |
| Decisions released / with 2+ options / with 2+ precedences | 6 / 0 / 0 |
| Other precedence re-solved / verified / reversed | 2 / 2 / 2 |
| Decisions with 2+ feasible precedences given options of both (incl. orders in force) | 0 / 2 |

## KPIs: DSS against BL-0

### day 2025-08-20

| KPI | DSS | BL-0 |
|---|---|---|
| A2_section_punctuality_pct | 66.67 | 65.66 |
| A2_lop_count | 33 | 34 |
| A4_mean_arrival_delay_min | 18.51 | 18.54 |
| A4_max_arrival_delay_min | 230.91 | 230.91 |
| A5_weighted_delay_train_min | 30449.4 | 30512.6 |
| A6_mean_exit_delay_min | 21.68 | 21.84 |
| A6_median_exit_delay_min | 3.61 | 4.17 |
| A6_p90_exit_delay_min | 84.88 | 84.88 |
| A9_mean_time_lost_min | 23.38 | 23.54 |
| B1_trains_exited | 193 | 193 |
| C1_freight_speed_kmh | 19.1 | 19.12 |
| C2_freight_detention_h | 282.56 | 282.26 |
| F1_unplanned_stops | 578 | 585 |


## Conflicts: lead time and resolution (D1, D2)

The DS-5 conflict log over the window against the ground truth of the DSS arm: a conflict is resolved if it is no longer predicted before its time and no train of it was held at its resource in the ground truth; still-open conflicts are left out of D2.

| KPI | Value | Target |
|---|---:|---|
| Conflicts detected | 142 (0 near-conflicts) | |
| D1 median conflict lead time | 38.4 min | >= 15 min (DSC-05) |
| D2 resolved before occurrence | 62.79 % (54 resolved, 32 occurred, 56 still open) | >= 90 % (DSC-04) |

## Alert load (H1, H2)

| KPI | Value | Target |
|---|---:|---|
| Alerts shown | 5 (5 conflicts, 0 data quality) | |
| H1 alerts per controller-hour | 10 (0.5 h, 1 controller) | <= 6 (DSC-09) |
| H2 flood events | 0 (most alerts in one window: 4) | 0 (DSC-09) |
| Raw alerts of the detector | 142 | |
| Raw H1 / H2 | 284 per controller-hour / 1 flood events | |
| Folded away by the manager | 21 repeats, 14 covered by a recommendation, 10 grouped, 3 rate-limited | |
### DSS minus BL-0

| KPI | Delta |
|---|---|
| A2_section_punctuality_pct | +1.01 |
| A2_lop_count | -1 |
| A4_mean_arrival_delay_min | -0.03 |
| A4_max_arrival_delay_min | +0 |
| A5_weighted_delay_train_min | -63.24 |
| A6_mean_exit_delay_min | -0.16 |
| A6_median_exit_delay_min | -0.56 |
| A6_p90_exit_delay_min | +0 |
| A9_mean_time_lost_min | -0.16 |
| B1_trains_exited | +0 |
| C1_freight_speed_kmh | -0.02 |
| C2_freight_detention_h | +0.3 |
| F1_unplanned_stops | -7 |

Most affected trains (exit delay, min): RYD_TLHR19082025213828 +17.83, 18418@2025-08-20 -16.21

### Trains more than 30 min later than BL-0 (exit delay, FV-05)

None.
