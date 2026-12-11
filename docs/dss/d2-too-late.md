# D2: why conflicts come too late, and the decided trains' lookahead (#225, M3-A5)

> The breakdown was re-published by #262 ([short-range conflicts](short-range-conflicts.md)): the conflicts in progress at the loop's first tick are now counted apart and left out of D2. The numbers below are #225's.

D2 (DSC-04) is the share of the conflicts the detector reports that are over before they occur. Its target is 90 %.

[#224's breakdown](../kpi/d2-unaddressed.md) says where the loop lost each conflict that occurred. This issue re-runs that breakdown on top of #222 (plan-window orders) and #223 (the settle horizon), splits its largest cause, and acts on the part the loop can reach.

## The breakdown on top of #222 and #223

[`docs/kpi/d2-unaddressed.md`](../kpi/d2-unaddressed.md) is re-published: 8 disruption families, BL-0 and BL-2, #220's deterministic setting, WSL 2, 2026-12-10.

These runs used the register with `opt.plan_orders.decided_lookahead_min: 0`, a copy given by `RAILDSS_PARAMS`. That is #222/#223's behaviour; the generated report's command line does not show the override.

| Cause (BL-2, 8 families) | Conflicts | Share of 187 that occurred |
|---|---:|---:|
| **too late** (lead shorter than release plus execution) | **77** | **41 %** |
| blocked by the no-change guard | 46 | 25 % |
| not targeted (no plan decision) | 40 | 21 % |
| order issued, not executed in time | 18 | 10 % |
| other | 6 | 3 % |

**Too late** is still the largest cause (#224: 76 of 180, 42 %).

## Why too late

The detector dates a conflict whose overlap has begun at the current tick (`max(at, now)` in `raildss_dss.conflicts`). Its lead is therefore 0 at every tick while it lasts. `d2_causes.too_late_detail` now splits the too-late conflicts:

| Too late, by why (BL-2, 8 families) | Conflicts |
|---|---:|
| **first reported less than the required lead ahead** (short notice) | **47** |
| in progress at the loop's first tick | 27 |
| the same trains again, after a decision at another resource | 3 |

- **Short notice (61 %).** A new overlap that the detector did not predict at the previous tick, 2 min earlier, not even on the P90 near-conflict band (FR-CD-03). These are short-range prediction misses: the DSS predicts P50 and P90 intervals, while the ground truth is seeded. The loop cannot act on a conflict before it is reported. **Follow-up #262** (detect short-range conflicts earlier) takes this on.
- **In progress at the first tick (35 %).** These began before the loop existed: an artefact of the 30 min evaluation window, which starts 15 min before the first disruption. #262 also takes this on, in the evaluation.
- **Recurrences (4 %).** The same pair, decided at one resource, met again further along the line after #222's 10 min of plan-window orders had run out. This is the part the loop can reach.

## The change: the decided trains' lookahead

For the trains of the decisions ordered in a cycle, the plan-window recommendation (#222) now carries their plan decisions on to `opt.plan_orders.decided_lookahead_min` (30 min). The other trains' orders still stop at the freeze window. The loop, the DSC-12 replay and #223's settle run derive these orders the same way.

## Before and after (4 of the 8 families)

The same code ran with the lookahead off (0) and on (30 min) on **SCN-02, SCN-03, SCN-06 and SCN-07**. By the orchestrator's decision, the lookahead-on runs were not made for **SCN-04, SCN-05, SCN-09 and SCN-10**, so the comparison covers these 4 families only. Nothing is pending.

| Scenario | D2 (%) off → on | D1 median (min) | Occurred | Too late (short / first tick / recurrence) | A5 off → on | Orders | Head-on / deadlocks |
|---|---|---:|---|---|---|---|---|
| SCN-02 | 76.74 → 76.74 | 44.7 | 10 → 10 | 4 (4/0/0) → 4 (4/0/0) | 18,321.0 → 18,321.0 | 25 → 27 | 0/0 |
| SCN-03 | 65.38 → 65.38 | 32.0 | 27 → 27 | 12 (5/5/2) → 12 (5/5/2) | 26,921.4 → 26,921.4 | 87 → 100 | 0/0 |
| SCN-06 | 66.22 → **70.13** | 35.5 | 25 → **23** | 16 (12/4/0) → 16 (11/4/1) | 21,491.1 → **21,438.8** | 28 → 38 | 0/0 |
| SCN-07 | 58.73 → 58.73 | 39.8 | 26 → 26 | 9 (6/3/0) → 9 (6/3/0) | 17,990.0 → 17,990.0 | 42 → 48 | 0/0 |
| **4 families** | **66.8 → 67.7** (mean) | | **88 → 86** | 41 → 41 | | 182 → 213 | 0/0 |

- **D2 improves, by a little.**
  - On SCN-06 it goes from 66.2 % to 70.1 %: 2 fewer conflicts occur and A5 falls by 52 train-min.
  - The other 3 families are unchanged, though the lookahead issues more orders in each.
  - Across the 4 families, 2 fewer conflicts occur, from the guard and not-targeted causes. Too late stays at 41: one short-notice conflict became a recurrence.
- **This is the size the split predicts.** Recurrences are 3 of the 77 too-late conflicts on the 8 families. Most of the loss is short notice and the first-tick artefact, which no loop change can reach: #262.
- **DSC-05 stays met.** D1's median lead is 32.0 to 44.7 min, unchanged, against the 15 min target.
- **Safety:** 0 executed head-on movements and 0 deadlocks in every run.
- **Alert load:** H1 is 10 per controller-hour on SCN-03, -06 and -07, with or without the lookahead, against DSC-09's 6. That is the existing alert load, not this change (SCN-02: 6 → 4).
