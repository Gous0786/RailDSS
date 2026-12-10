# Judging options over a horizon that matches A5 (#223, M3-A3)

G3 used to judge an option by the priority-weighted delay at the end of its 2 h window. A5 judges the day.

[Gain attribution](gain-attribution.md) (#221) and [plan-window orders](plan-window-orders.md) (#222) measured the gap:

- On the demo day an option at 08:36 was predicted +473 and realised −3,036. Its train was still in the section 8 h later.
- SCN-02 released no order at all: inside the window, no option beat doing nothing.

## What changed

**The settle horizon** (`opt.judge_horizon`: step 15 min, at most 240 min past the window).

- G3's verdict is still taken on the whole plan at the window's end. The rules, the deadlocks, the departures and the window KPIs are unchanged.
- Beside it, a second run replays **what the loop issues of the plan**:
  - the orders of the cycle's decisions;
  - the plan's decisions in the freeze window (#222);
  - the short-terminations of the decisions' trains.
- That run starts from the world under the orders in force, the G3 baseline, with no frozen decision imposed. It runs on until every train due in the section by the window's end has left it.
- Two KPIs are then measured, on that run and on the baseline:
  - **`a5_settled_min`:** those trains' A5. That is the class weight × (lateness at the last block station − lateness at entry). A test checks it against the KPI engine's per-train A5 terms within 2 %.
  - **`c2_settled_h`:** their freight standing time.
- A stuck or deadlocked train has not left the section, and is charged as overdue until the limit.

**Why the issued orders, not the whole plan.** The first version settled the whole plan.

- On SCN-07 it predicted about +480 per greedy cycle and +2,330 in total for CP-SAT. The day realised −151 to 0.
- The loop issues only part of a plan; the rest is planned again in the next cycles. Over the window that difference was small. Past the window it dominates.
- The realised gain (#221) is the day under the issued orders, so the prediction must be too.

**Ranking and the release guard** use `a5_settled_min`. The window's `weighted_delay_min` stays beside it, and is the measure used when G3 has no settled figure. `kpi: weighted_delay_min, max_min: 0` is the M2 behaviour.

**C2 beside A5.** Every option's delta carries `c2_settled_h`, so it is in the audit trace. The card shows the freight detention change beside the weighted delay.

**Attribution** reports the predicted gain and its Spearman correlation on both horizons.

## Disruption families

`python -m raildss_orchestrator evaluate SCN-xx --arm BL-0 --arm BL-1 --arm BL-2 --span-min 30 --seeds 1 --attribution`. This uses #220's deterministic CP-SAT and ran on WSL 2, 2026-12-10.

A5 in train-min:

| Scenario | BL-0 | BL-1 | BL-2 | BL-2 before (#222) | Orders BL-1 / BL-2 |
|---|---:|---:|---:|---:|---:|
| SCN-02 late entry | 19,055.8 | **18,321.0** | **18,321.0** | 19,055.8 (M2: 0 orders) | 25 / 25 |
| SCN-03 TSR | 27,625.2 | 27,083.4 | **26,921.4** | 26,895.4 | 50 / 87 |
| SCN-05 single-line working | 19,714.1 | 19,714.1 | 19,714.1 | 19,807.2 | 0 / 0 |
| SCN-07 signal failure | 17,990.0 | 17,990.0 | 17,990.0 | 17,990.5 | 42 / 42 |
| SCN-09 | 22,402.5 | **21,938.5** | **21,938.5** | 22,355.8 (deterministic A/B) | 29 / 46 |

- **Safety:** 0 executed head-on movements and 0 deadlocks in every arm.
- **SCN-02 releases orders now.** Both loop arms are 735 train-min (3.9 %) better than BL-0, and freight detention is down 1.5 h.
- **SCN-05 no longer loses.**
  - Under the window measure, both loop arms ended 93 train-min worse than BL-0.
  - Now no option beats doing nothing on the settle horizon, and the guard releases none.
- **SCN-09:** both arms gain 464 train-min. The plan-window A/B gained 47.
- **SCN-03:** BL-2 is 26 train-min behind #222's run, which used the wall-clock CP-SAT under load. It is still 162 better than BL-1 and 704 better than BL-0.
- **Freight detention, the C2 trade-off:** on SCN-09 the gain costs +3.9 h of freight detention. It is now visible on every option, beside the A5 gain.

### Predicted against realised gain (Spearman, #221's measure)

| Run | Cycles | Window | Settle horizon | Predicted (settle) / realised total |
|---|---:|---:|---:|---|
| SCN-02, BL-1 = BL-2 | 2 | 1.00 | −1.00 | +393 / +735 |
| SCN-03, BL-1 | 3 | −0.87 | **0.87** | +535 / +542 |
| SCN-03, BL-2 | 6 | −0.44 | **0.68** | +1,161 / +704 |
| SCN-07, BL-1 = BL-2 | 2 | – | – | +864 / 0 |
| SCN-09, BL-1 | 3 | 0.00 | 0.00 | +1,017 / +464 |
| SCN-09, BL-2 | 7 | −0.20 | **0.69** | +1,018 / +464 |
| Demo 2025-08-20 08-09 h | 5 | −0.30 | **0.90** | +961 / −2,810 |
| **Pooled, every cycle** | 32 | −0.22 | **0.38** | |
| **Pooled, each distinct cycle once** | 23 | −0.25 | **0.50** | |

BL-1 and BL-2 made the same choices on SCN-02 and SCN-07, so their cycles appear twice in the first pooled row. The second pooled row counts each once.

- **The settle horizon ranks options the way the day does where the window did not.** Per run it reaches 0.68 to 0.90; the window reaches −0.87 to −0.20.
- **M3-SC-2 (≥ 0.5) is met only on the distinct cycles, and only just.** It rests on few cycles; it needs the whole library and several seeds.
- **What still separates prediction and outcome is the world, not the horizon.**
  - SCN-07's cycles predict +430 and realise 0. The sandbox plans with the announced ETR (`etr: offset 15 min, sigma 15 min`). The ground truth clears at the seeded real time, so the holds have nothing left to protect.
  - The sandbox also runs at P50 durations, while the ground truth is seeded.
  - This is ETR and run-time uncertainty, which #225 addresses.

## 2025-08-20 demo replay, 08:00 to 09:00

`python -m raildss_orchestrator replay --planner cpsat --wall-clock --attribution --from-h 8 --to-h 9`.

The full 08:00–10:00 window does not fit the 2 h run limit with the settle runs.

- **Totals:** 53 plans, 22 accepted, 67 orders, 0 declined.
- **A5:** DSS 33,322.8 against BL-0 30,512.6, **+2,810**.
- **C2:** +21.0 h.

| Cycle | Time | Option | Predicted, window | Predicted, settle | Realised |
|---:|---|---|---:|---:|---:|
| 0 | 08:00 | contrast | +114.1 | +63.3 | **+63.2** |
| 26 | 08:34 | cpsat | −697.3 | +330.7 | +849.2 |
| 28 | 08:36 | contrast | +657.3 | +475.5 | **+266.4** |
| 39 | 08:47 | greedy | +325.1 | +59.6 | 0.0 |
| 51 | 08:59 | cpsat | +301.9 | +31.8 | **−3,988.9** |

- **The 08:36 option is now a gain.** Under the window measure it was predicted +473 and realised −3,036 (#222). Now it is predicted +475.5 on the settle horizon and realises +266.4.
- **The day's loss is one cycle, at 08:59, one minute before the loop stops.**
  - Its 14 orders are never followed up, withdrawn or revised: no later cycle exists to do it.
  - The ground truth runs under them unattended to the end of the day.
  - The other 4 cycles net +1,179.
  - This is a hypothesis to check on the full window: an edge of the replay window, not a fault of the ranking.

## The release guard (`opt.release_min_gain_min`)

The sweep below is from the attribution rows of the 27 scenario cycles above. It is first-order: a blocked cycle's realised gain is dropped, and later cycles are taken as they were.

| Horizon | Threshold (min) | Cycles released | Realised, released | Realised, blocked | Released cycles that lost A5 |
|---|---:|---:|---:|---:|---:|
| window | 0 | 13 / 27 | +1,246 | +2,398 | 0 |
| window | 50 | 10 / 27 | +1,246 | +2,398 | 0 |
| window | 100 | 6 / 27 | +162 | +3,481 | 0 |
| settle | 0 | 27 / 27 | +3,643 | 0 | 1 (−0.01) |
| settle | 5 | 23 / 27 | +3,643 | −0 | 0 |
| settle | 50 | 20 / 27 | +3,643 | −0 | 0 |
| settle | 100 | 15 / 27 | +2,844 | +799 | 0 |
| settle | 200 | 13 / 27 | +2,682 | +961 | 0 |

- **On the window, the guard blocked most of the realised gain:** +2,398 of +3,643.
- **On the settle horizon, any threshold from 0 to 50 keeps all of it.**
  - Thresholds of 5 to 50 block only cycles that realised under 1 train-min. The one loss among them is −0.01.
  - Thresholds of 100 and more block real gains.
- **0 is kept** and recorded in the register with this evidence.

## Latency (Tier 2, NFR-PERF-02)

`python -m raildss_orchestrator benchmark latency SCN-01 SCN-03 SCN-07`. Both runs used the same idle WSL 2 machine (6 CPUs, 6 fork workers), one after the other. The M2 run used a register copy with `opt.judge_horizon: {kpi: weighted_delay_min, max_min: 0}`.

| Routine cycles (23) | Tier 2 P50 | Tier 2 P95 | Tier 2 max | Tier 1 P95 |
|---|---:|---:|---:|---:|
| M2 setting (window only) | 26.8 s | 34.5 s | 35.9 s | 26.8 s |
| #223 settle horizon | 28.9 s | 35.7 s | 36.5 s | 14.3 s |

- **The settle runs cost about 2 s per cycle** (P50 +2.1 s, P95 +1.2 s). Each is forked in parallel beside the verdict run.
- **The 30 s Tier 2 budget is missed on this machine today with or without #223.** The same three scenarios gave a P95 of 28.5 s in [the #170 measurement](../optimiser/latency-reading.md), on another day.
- The Tier 1 difference comes from which option verifies first, not from the settle runs.
- The library-wide latency figure is #170's, to be measured again with the next full benchmark.
