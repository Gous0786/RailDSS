# Gain attribution: predicted against realised A5 change per cycle (issue #221)

This is the baseline before #222 (M3-01, carrying the DSS plan into the ground truth), for M3-SC-2 in spec v2.0 §12.5.

**What is measured** (`raildss_orchestrator.attribution`):

- **Predicted gain** of a cycle: the G3 window gain of the option accepted in it. This is minus its `weighted_delay_min` delta, the measure #216 ranks options by, in weighted delay-minutes.
- **Realised gain** of cycle k: the day's A5 under the orders of the cycles before k, minus the day's A5 under the orders of the cycles up to k. Both are the same day, seed and disruptions; a later order at a train and station replaces an earlier one, as in the loop.
  - The realised gains add up to BL-0's A5 minus the arm's A5.
  - A cycle whose orders were all withdrawn, replaced or declined realises nothing.
- **Orders issued and in force:** the orders of the options accepted in the cycle, and how many of them are still in force at the end of the loop.
- **Plan decisions and without an order:** how many decisions (departures and lines of the trains it sequences) the accepted plan has, and how many no order carries.
- **Spearman rank correlation** between predicted and realised gain, over the cycles that accepted an option. The M3-SC-2 target is at least 0.5.

**Commands** (WSL 2):

- `python -m raildss_orchestrator evaluate SCN-07 --arm BL-0 --arm BL-1 --arm BL-2 --span-min 30 --seeds 1 --attribution` (deterministic CP-SAT, #220).
- `python -m raildss_orchestrator replay --planner cpsat --wall-clock --attribution` for the 2025-08-20 demo window.

## Findings

| Run | Predicted (sum) | Realised (sum) | Spearman | A5 BL-0 | A5 arm |
|---|---:|---:|---:|---:|---:|
| SCN-07, BL-2 (CP-SAT) | +604 | -1 | -0.55 (9 cycles) | 17,990 | 17,991 |
| SCN-07, BL-1 (greedy) | +16 | -48 | -0.63 (4 cycles) | 17,990 | 18,038 |
| 2025-08-20 08-10 h demo, CP-SAT primary (`--wall-clock`) | +13,842 | -2,168 | -0.07 (40 cycles) | 30,513 | 32,681 |

- **The CP-SAT plan does not reach the ground truth.** G3 predicts +604 weighted delay-minutes over 9 cycles on SCN-07, and the day realises nothing of it.
  - Cycles 1 to 7 issue orders that are all withdrawn or replaced by the end: 0 in force. Cycle 0 keeps 3 of its 8.
  - Of each accepted plan's 136 to 173 decisions, 135 to 171 carry no order: the twin dispatches them first come, first served.
  - This is DR-0010's root cause, measured cycle by cycle. #222 carries the plan's decisions in the freeze and commit window as orders.
- **The predicted and realised gains are not even in the same order** (Spearman -0.55 and -0.63 on SCN-07, -0.07 on the demo day). #223 (judging over a horizon that matches A5) is measured against this.
- **On the demo day the loss comes from a single cycle.** Cycle 58 (08:58) was predicted +389 and realised -2,758; its 2 orders in force account for more than the day's whole loss. The other 39 cycles net +590.
  - All 40 accepted options were greedy plans or contrasts. With CP-SAT as the primary planner, no CP-SAT option was accepted in this window.
  - Each accepted plan had 138 to 198 decisions, 128 to 197 of them without an order.
- **The greedy loop's one large realised loss on SCN-07** (cycle 10: predicted +5.0, realised -47.1) comes from 2 orders whose effect outlasts the window.

## SCN-07 (signal failure, 09:15-09:45)

#### BL-1

Predicted: G3's window gain of the accepted option (weighted delay-min). Realised: the day's A5 change its cycle's orders in force make (train-min; positive is better). Day A5 with no order 17990, under every order in force 18038: realised in total -48 against +16 predicted. Spearman rank correlation (predicted, realised) over 4 cycles: -0.63. 5 replays of the day.

| Cycle | Time | Option | Predicted (min) | Realised (min) | Orders issued | In force at the end | Plan decisions | Without an order |
|---:|---|---|---:|---:|---:|---:|---:|---:|
| 8 | 09:31 | greedy | +4.5 | +0.0 | 7 | 7 | 141 | 134 |
| 9 | 09:33 | greedy | +4.0 | -0.5 | 6 | 6 | 140 | 134 |
| 10 | 09:35 | greedy | +5.0 | -47.1 | 2 | 2 | 139 | 137 |
| 12 | 09:39 | greedy | +2.5 | +0.0 | 1 | 1 | 138 | 137 |

#### BL-2

Predicted: G3's window gain of the accepted option (weighted delay-min). Realised: the day's A5 change its cycle's orders in force make (train-min; positive is better). Day A5 with no order 17990, under every order in force 17991: realised in total -1 against +604 predicted. Spearman rank correlation (predicted, realised) over 9 cycles: -0.55. 6 replays of the day.

| Cycle | Time | Option | Predicted (min) | Realised (min) | Orders issued | In force at the end | Plan decisions | Without an order |
|---:|---|---|---:|---:|---:|---:|---:|---:|
| 0 | 09:15 | cpsat | +19.9 | +0.0 | 8 | 3 | 170 | 162 |
| 1 | 09:17 | cpsat | +122.0 | +0.0 | 2 | 0 | 173 | 171 |
| 2 | 09:19 | cpsat | +14.6 | +0.0 | 1 | 0 | 168 | 167 |
| 3 | 09:21 | cpsat | +81.3 | +0.0 | 1 | 0 | 171 | 170 |
| 7 | 09:29 | cpsat | +49.1 | +0.0 | 1 | 0 | 171 | 170 |
| 8 | 09:31 | greedy | +4.5 | +0.0 | 7 | 7 | 141 | 134 |
| 9 | 09:33 | cpsat | +132.2 | -0.5 | 5 | 5 | 143 | 138 |
| 10 | 09:35 | cpsat | +87.8 | +0.0 | 1 | 1 | 136 | 135 |
| 13 | 09:41 | cpsat | +92.2 | +0.0 | 1 | 1 | 137 | 136 |


## 2025-08-20, 08:00-10:00, the closed-loop demo replay

`python -m raildss_orchestrator replay --planner cpsat --wall-clock --attribution` (WSL 2). The run used the wall-clock CP-SAT budget to fit the 2 h run limit, so it is not reproducible to the decimal (#220). 110 plans, 40 cycles with an accepted option, 40 replays of the day. The replay under every order in force reproduces the arm's own A5 exactly.

| Cycle | Time | Option | Predicted (min) | Realised (min) | Orders issued | In force at the end | Plan decisions | Without an order |
|---:|---|---|---:|---:|---:|---:|---:|---:|
| 0 | 08:00 | contrast:18418@2025-08-20 | +114.1 | +63.2 | 10 | 10 | 138 | 128 |
| 1 | 08:01 | greedy | +50.8 | +0.0 | 4 | 4 | 140 | 136 |
| 2 | 08:02 | greedy | +57.4 | +0.0 | 3 | 3 | 142 | 139 |
| 17 | 08:17 | greedy | +59.1 | +0.0 | 1 | 1 | 154 | 153 |
| 18 | 08:18 | greedy | +55.1 | +0.0 | 2 | 2 | 153 | 151 |
| 21 | 08:25 | greedy | +111.7 | +0.0 | 1 | 1 | 156 | 155 |
| 22 | 08:26 | greedy | +146.7 | +0.0 | 2 | 2 | 156 | 154 |
| 23 | 08:29 | greedy | +180.8 | +0.0 | 1 | 1 | 159 | 158 |
| 24 | 08:30 | greedy | +183.8 | +0.0 | 1 | 1 | 159 | 158 |
| 28 | 08:35 | greedy | +169.9 | +0.0 | 1 | 1 | 163 | 162 |
| 29 | 08:36 | greedy | +165.4 | +0.0 | 1 | 1 | 161 | 160 |
| 35 | 08:42 | greedy | +193.0 | +0.0 | 1 | 1 | 162 | 161 |
| 39 | 08:46 | greedy | +252.3 | +0.0 | 2 | 2 | 165 | 163 |
| 40 | 08:47 | greedy | +247.5 | -161.2 | 4 | 4 | 165 | 161 |
| 45 | 08:52 | greedy | +192.7 | +0.0 | 1 | 1 | 166 | 165 |
| 50 | 08:57 | greedy | +226.3 | +0.0 | 1 | 1 | 169 | 168 |
| 53 | 09:01 | greedy | +302.6 | +0.0 | 1 | 1 | 169 | 168 |
| 55 | 09:03 | contrast:HPCVHBTI19082025201302 | +320.2 | +281.6 | 1 | 1 | 168 | 167 |
| 57 | 09:06 | greedy | +366.0 | +0.0 | 2 | 2 | 171 | 169 |
| 58 | 09:07 | greedy | +389.3 | -2758.3 | 2 | 2 | 173 | 171 |
| 59 | 09:08 | greedy | +149.0 | +0.0 | 2 | 2 | 172 | 170 |
| 64 | 09:13 | greedy | +356.0 | +259.0 | 1 | 1 | 181 | 180 |
| 74 | 09:24 | greedy | +381.4 | +0.0 | 2 | 2 | 189 | 187 |
| 79 | 09:29 | greedy | +390.8 | +0.0 | 1 | 1 | 189 | 188 |
| 81 | 09:31 | greedy | +406.8 | +0.0 | 1 | 1 | 192 | 191 |
| 82 | 09:32 | greedy | +438.3 | +0.0 | 1 | 1 | 192 | 191 |
| 83 | 09:33 | greedy | +444.3 | +0.0 | 1 | 1 | 190 | 189 |
| 84 | 09:34 | greedy | +449.2 | +0.0 | 1 | 1 | 192 | 191 |
| 85 | 09:35 | greedy | +450.3 | +0.0 | 3 | 3 | 194 | 191 |
| 86 | 09:36 | greedy | +450.2 | +0.0 | 2 | 2 | 195 | 193 |
| 87 | 09:37 | greedy | +445.2 | +0.0 | 1 | 1 | 196 | 195 |
| 88 | 09:38 | greedy | +444.7 | -264.2 | 2 | 2 | 198 | 196 |
| 89 | 09:39 | greedy | +538.6 | +0.0 | 2 | 2 | 198 | 196 |
| 90 | 09:40 | greedy | +539.0 | +0.0 | 1 | 1 | 197 | 196 |
| 91 | 09:41 | greedy | +539.4 | +0.0 | 1 | 1 | 196 | 195 |
| 94 | 09:44 | greedy | +510.4 | +0.0 | 1 | 1 | 196 | 195 |
| 101 | 09:52 | greedy | +735.7 | -105.9 | 3 | 3 | 196 | 193 |
| 103 | 09:54 | greedy | +769.7 | +0.0 | 2 | 2 | 196 | 194 |
| 105 | 09:56 | greedy | +781.6 | +0.0 | 1 | 0 | 193 | 192 |
| 109 | 10:00 | greedy | +837.1 | +517.9 | 1 | 1 | 198 | 197 |
