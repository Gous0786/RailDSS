# Closed-loop replay of 2025-08-20

Window 8-10 h, options by greedy, evaluation auto-accept, identical seed and demand under BL-0 and under the DSS (FR-SCN-05, FR-SCN-08).

## The loop

| What | Value |
|---|---|
| Clock ticks | 121 |
| Plans (cycles) | 110 |
| Longest gap between plans | 5 min |
| Candidate plans verified (G0-G3) / built | 117 / 117 |
| Recommendations released | 62 |
| Accepted (evaluation policy) | 58 |
| Control orders issued | 75 (0 declined) |
| Most options for one decision | 2 |
| Final statuses | COMPLETED 36, EXECUTING 18, EXPIRED 4, ORDER_ISSUED 1, SUPERSEDED 3 |
| DIVERGED of released | 0 of 62 (0 %) |
| Material state changes (every plan in force diverges) | 0 |
| Followed up: orders executed as issued / not | 36 / 0 |
| Decisions released / with 2+ options / with 2+ precedences | 58 / 4 / 7 |
| Other precedence re-solved / verified / reversed | 25 / 7 / 7 |
| Decisions with 2+ feasible precedences given options of both (incl. orders in force) | 7 / 7 |

## KPIs: DSS against BL-0

### day 2025-08-20

| KPI | DSS | BL-0 |
|---|---|---|
| A2_section_punctuality_pct | 67.68 | 65.66 |
| A2_lop_count | 32 | 34 |
| A4_mean_arrival_delay_min | 19.42 | 18.54 |
| A4_max_arrival_delay_min | 249.61 | 230.91 |
| A5_weighted_delay_train_min | 32457.1 | 30512.6 |
| A6_mean_exit_delay_min | 23.89 | 21.84 |
| A6_median_exit_delay_min | 4.17 | 4.17 |
| A6_p90_exit_delay_min | 65.14 | 84.88 |
| A9_mean_time_lost_min | 25.59 | 23.54 |
| B1_trains_exited | 193 | 193 |
| C1_freight_speed_kmh | 18.37 | 19.12 |
| C2_freight_detention_h | 301.85 | 282.26 |
| F1_unplanned_stops | 528 | 585 |


## Conflicts: lead time and resolution (D1, D2)

The DS-5 conflict log over the window against the ground truth of the DSS arm: a conflict is resolved if it is no longer predicted before its time and no train of it was held at its resource in the ground truth; still-open conflicts are left out of D2.

| KPI | Value | Target |
|---|---:|---|
| Conflicts detected | 619 (0 near-conflicts) | |
| D1 median conflict lead time | 46 min | >= 15 min (DSC-05) |
| D2 resolved before occurrence | 77.06 % (403 resolved, 120 occurred, 96 still open) | >= 90 % (DSC-04) |

## Alert load (H1, H2)

| KPI | Value | Target |
|---|---:|---|
| Alerts | 619 (619 conflicts, 0 data quality) | |
| H1 alerts per controller-hour | 309.5 (2 h, 1 controller) | <= 6 (DSC-09) |
| H2 flood events | 1 (most alerts in one window: 85) | 0 (DSC-09) |
### DSS minus BL-0

| KPI | Delta |
|---|---|
| A2_section_punctuality_pct | +2.02 |
| A2_lop_count | -2 |
| A4_mean_arrival_delay_min | +0.88 |
| A4_max_arrival_delay_min | +18.7 |
| A5_weighted_delay_train_min | +1944.52 |
| A6_mean_exit_delay_min | +2.05 |
| A6_median_exit_delay_min | +0 |
| A6_p90_exit_delay_min | -19.74 |
| A9_mean_time_lost_min | +2.05 |
| B1_trains_exited | +0 |
| C1_freight_speed_kmh | -0.75 |
| C2_freight_detention_h | +19.59 |
| F1_unplanned_stops | -57 |

Most affected trains (exit delay, min): HDCGVSPS17082025170856 +345.18, MMHRMCS_19082025184346 +341, EMTYTLHR19082025222850 +320.14

### Trains more than 30 min later than BL-0 (exit delay, FV-05)

21 trains, 0 without a recorded reason.

| Train | Later (min) | Reason recorded |
|---|---:|---|
| HDCGVSPS17082025170856 | +345.18 | after the loop window: +0 min against BL-0 when it ended, past the bound at KUK 31:31 under BL-0 dispatching after the window |
| MMHRMCS_19082025184346 | +341 | after the loop window: +0 min against BL-0 when it ended, past the bound at DUSI 17:06 under BL-0 dispatching after the window |
| EMTYTLHR19082025222850 | +320.14 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 21:43 under BL-0 dispatching after the window |
| AKPKMLDT18082025235838 | +303.23 | after the loop window: +0 min against BL-0 when it ended, past the bound at VZM 12:20 under BL-0 dispatching after the window |
| RYD_TLHR20082025071131 | +160.72 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 26:28 under BL-0 dispatching after the window |
| HPCVHPKB19082025132943 | +113.31 | after the loop window: +0 min against BL-0 when it ended, past the bound at ULM 15:57 under BL-0 dispatching after the window |
| KSLKJEA_19082025115439 | +98.47 | after the loop window: +0 min against BL-0 when it ended, past the bound at NWP 15:35 under BL-0 dispatching after the window |
| 11020@2025-08-20 | +69.42 | after the loop window: +0 min against BL-0 when it ended, past the bound at CPP 21:49 under BL-0 dispatching after the window |
| OEC_TLHR20082025073458 | +53.29 | after the loop window: +0 min against BL-0 when it ended, past the bound at NWP 21:56 under BL-0 dispatching after the window |
| 11019@2025-08-19 | +52.28 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 22:01 under BL-0 dispatching after the window |
| 22643@2025-08-19 | +52.28 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 23:28 under BL-0 dispatching after the window |
| 22820@2025-08-20 | +52.28 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 22:17 under BL-0 dispatching after the window |
| 22842@2025-08-20 | +52.28 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 23:45 under BL-0 dispatching after the window |
| 58532@2025-08-20 | +52.28 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 23:10 under BL-0 dispatching after the window |
| MLGCJSPK15082025131119 | +52.28 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 22:52 under BL-0 dispatching after the window |
| RYD_TLHR20082025145519 | +52.28 | after the loop window: +0 min against BL-0 when it ended, past the bound at KBM 22:35 under BL-0 dispatching after the window |
| VZP_IDBR18082025231039 | +51.52 | REC-0059: VZP_IDBR18082025231039 +37.8 min later than BL-0 (bound 30 min): no verified option for this decision keeps it within the bound |
| 22854@2025-08-20 | +36.12 | after the loop window: +0 min against BL-0 when it ended, past the bound at NWP 22:13 under BL-0 dispatching after the window |
| MGPVGAYA18082025210601 | +32.78 | after the loop window: +8 min against BL-0 when it ended, past the bound at TIU 12:56 under BL-0 dispatching after the window |
| 12703@2025-08-20 | +31.75 | after the loop window: +0 min against BL-0 when it ended, past the bound at NML 22:55 under BL-0 dispatching after the window |
| 12245@2025-08-20 | +31.74 | after the loop window: +0 min against BL-0 when it ended, past the bound at NML 23:10 under BL-0 dispatching after the window |
