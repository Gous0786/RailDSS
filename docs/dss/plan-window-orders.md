# Plan-window orders: the accepted plan reaches the ground truth (#222, M3-01)

Until #222, a released decision carried the orders of its own conflict's trains only. Every other decision of the accepted plan reached the twin as nothing: the twin dispatched those trains first come, first served. [Gain attribution](gain-attribution.md) (#221) measured the result as G3's predicted gain not reaching the day's A5.

#222 releases the accepted plan's other decisions in the freeze window (`opt.freeze_window_min`, 10 min) as one more recommendation, the **plan-window recommendation**:

- It carries holds and received-on lines in time order.
- It leaves out the pairs the cycle's options already command, the orders already in force, and trains the plan ends.
- It is capped at `opt.plan_orders.max_orders` (40). A cap of 0 is the M2 behaviour.

The runs below are on WSL 2, from the #222 branch, 2026-12-08 to 2026-12-10.

## The clean A/B: SCN-09 with the orders off and on

This is the comparison that isolates #222. Both runs use #220's deterministic CP-SAT, seed 0, and the same code; only `opt.plan_orders.max_orders` differs.

`python -m raildss_orchestrator evaluate SCN-09 --arm BL-0 --arm BL-2 --span-min 30 --seeds 1`, run once with `RAILDSS_PARAMS` pointing at a register copy with `max_orders: 0`.

| SCN-09, BL-2 (CP-SAT) | Orders issued | Plans verified | A5 (train-min) | BL-2 − BL-0 |
|---|---:|---:|---:|---:|
| Plan-window orders off (M2 behaviour) | 23 | 22 / 43 | 22,405.2 | +2.6 |
| Plan-window orders on (#222) | 52 | 34 / 47 | 22,355.8 | **−46.8** |

BL-0 is 22,402.5. Both runs had 0 executed head-on movements and 0 deadlocks.

## Four disruption families

`python -m raildss_orchestrator evaluate SCN-07 SCN-03 SCN-09 SCN-05 --arm BL-0 --arm BL-1 --arm BL-2 --span-min 30 --seeds 1 --wall-clock --attribution`.

These runs used the wall-clock CP-SAT budget under a load of 9 to 19 (another session's evaluations), so CP-SAT's figures here are not reproducible to the decimal. The M2 column is [the library evaluation](../kpi/evaluation/), from before the other M3 changes too (#220, #228).

| Scenario | BL-0 | BL-1 (M2 → #222) | BL-2 (M2 → #222) | BL-2 orders (M2 → #222) |
|---|---:|---:|---:|---:|
| SCN-07 signal failure | 17,990.0 | 18,037.7 → 17,990.5 | 17,990.5 → 17,990.5 | 26 → 76 |
| SCN-03 TSR | 27,625.2 | 27,083.4 → 27,083.4 | 27,083.4 → **26,895.4** | 51 → 100 |
| SCN-05 single-line working | 19,714.1 | 19,807.2 → 19,807.2 | 19,786.4 → 19,807.2 | 29 → 77 |
| SCN-09 | 22,402.5 | 22,402.5 → 22,402.5 | 21,711.7 → 22,406.0 | 32 → 55 |

- **Safety:** every arm of every scenario executed 0 head-on movements and 0 deadlocks.
- **Orders:** BL-2 now issues about 2 to 3 times as many orders as at M2. BL-1 does too (SCN-03: 51 → 105).
- **SCN-03:** BL-2 now beats BL-1 by 188 train-min and BL-0 by 730.
- **SCN-09:** the wall-clock BL-2 (22,406.0) is worse than M2's 21,711.7. The deterministic A/B above shows the plan-window orders improve SCN-09 (−46.8 against +2.6), so the change from M2 is not #222's. Both deterministic sides are above M2's figure, which points at the other M3 changes or the wall-clock run's noise.
- **SCN-05:** unchanged. Both loop arms are 93 train-min worse than BL-0, the same as at M2. The cause is the frozen CPP departure under single-line working that #228's PR documents, a follow-up for #223 and #225.

### Attribution (predicted against realised gain)

| Run | Predicted | Realised | Spearman | #221 baseline |
|---|---:|---:|---:|---|
| SCN-07, BL-2 | +385 | −1 | −0.25 (8 cycles) | +604 / −1 / −0.55 |
| SCN-07, BL-1 | +14 | −1 | 0.87 (3 cycles) | +16 / −48 / −0.63 |
| SCN-03, BL-2 | +628 | **+730** | 0.38 (13 cycles) | – |
| SCN-03, BL-1 | +630 | +542 | 0.08 (13 cycles) | – |
| SCN-05, BL-2 | +511 | −93 | 0.27 (7 cycles) | – |
| SCN-05, BL-1 | +411 | −93 | 0.34 (6 cycles) | – |
| SCN-09, BL-2 | +417 | −3 | −0.42 (8 cycles) | – |
| SCN-09, BL-1 | +81 | 0 | – (1 cycle) | – |

## 2025-08-20, 08:00 to 10:00: the closed-loop demo replay

`python -m raildss_orchestrator replay --planner cpsat --wall-clock --attribution`.

| | #221 baseline | #222 |
|---|---:|---:|
| A5, BL-0 | 30,513 | 30,512.6 |
| A5, DSS | 32,681 | 32,052.9 |
| DSS − BL-0 | +2,168 | **+1,540** |
| Cycles with an accepted option | 40 | 32 |
| Orders issued (in force at the end) | 72 (71) | 217 (216) |
| Predicted / realised gain | +13,842 / −2,168 | +6,877 / −1,540 |
| Spearman | −0.07 | −0.04 |

Other figures:

- **Plans:** 112. CP-SAT made 101 of them, and 101 of the 107 it solved were verified.
- **Orders:** 0 declined.
- **D1 lead time:** 47 min.
- **D2:** 76.8 %.
- **Alerts:** H1 5.5 per controller-hour, H2 0.
- **Safety:** the replay report does not count executed head-on movements or deadlocks. The scenario evaluations above do.

**M3-SC-1 is not yet met on the demo day.** The DSS ends 1,540 train-min worse than BL-0, against 2,168 before #222.

- **One option causes the loss.** Cycle 30 (08:36) accepted a contrast option that issued 2 orders. It was predicted +472.7 and realised −3,036, more than the whole day's loss. Without it, the other 31 cycles net +1,496.
- **It is not a plan-window order.** Those 2 orders are the decision's own, the same pattern as #221's cycle 58 (2 orders, −2,758).
- **What remains is not the transmission of the plan.** It is judging an option over a window shorter than its effect, which #223 (a G3 horizon that matches A5) and #225 address.
