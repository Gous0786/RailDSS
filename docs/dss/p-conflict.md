# Monte Carlo P(conflict) and the alert threshold (#232, M3-D2, DSC-16)

DS-5 used to report conflicts found on DS-4's P50 trajectories, with a P90 band for near-conflicts. This issue adds **P(conflict)**.

- **Sampling:** each DSS tick with conflicts, DS-4 draws `cd.monte_carlo.samples` (20) trajectories from its process-time distributions, seeded per tick and sample.
- **Scoring:** DS-5 sweeps each trajectory. A conflict's P(conflict) is the share of trajectories it occurs in.
- **The alert threshold:** a P2 or P3 conflict alerts only once its P(conflict) reaches `cd.p_conflict_threshold`. P1 conflicts always alert.

**The spread.** The loop's DSS times activities with the twin's technical and booked times, single values. Without a spread every sample would be the P50 and every conflict would have P(conflict) 1, as the first runs showed. The samples therefore take offsets around DS-4's P50:

- **freight:** the real log's P10/P90 offsets from its median per (block, loaded) run and (station, loaded) dwell;
- **passenger:** the #231 model's residual offsets for the train's context.

The P50 prediction is unchanged. With 20 samples a tick takes about 0.1 s in SCN-03's window (23 trains, 43 to 60 conflicts), the same as without.

**DSC-16** (precision ≥ 80 %, recall reported). Of the conflicts that resolved or occurred in the loop window, those whose highest P(conflict) reached the threshold are "alerted":

- **precision** is the share of them that occurred in the ground truth;
- **recall** is the share of the conflicts that occurred that were alerted.

## The runs

`python -m raildss_orchestrator evaluate SCN-xx --arm BL-0 --arm BL-2 --span-min 30 --seeds 1`, run 2026-12-10/11 over the 23 loopable scenarios of library v1 (SCN-11 is #239's), with #220's deterministic CP-SAT. The outputs are in [`docs/kpi/p-conflict/`](../kpi/p-conflict/).

- **Where they ran:**
  - WSL 2, 2 processes: SCN-02 to 07, 16 to 22;
  - 2 GitHub codespaces (4-core): SCN-01, 08 to 10, 12 to 15, 23, 24.
- **Fork workers:** the codespaces ran with 3 workers (`opt.parallel.workers`). A forked twin run is exact whatever the count, so the results are the same.
- **SCN-20** crashed twice on a codespace: a forked worker was killed, very likely for memory. It ran on WSL.
- **The alert gate** in these runs was the first threshold, 0.3. Each row keeps every conflict's highest P(conflict) and outcome (`d16_tracks`), so DSC-16 can be read at any threshold.

## Calibrating the threshold

The threshold was chosen on 10 scenarios (SCN-02 to 07 and 16 to 19): the lowest threshold with precision ≥ 80 % is **0.6** (83.2 %, recall 80.1 %). It was then checked on the other 13, which played no part in the choice.

| At 0.6 | Conflicts resolved or occurred | Occurred | Alerted | Precision | Recall |
|---|---:|---:|---:|---:|---:|
| Calibration (10 scenarios) | 550 | 191 | 184 | 83.2 % | 80.1 % |
| **Held out (13 scenarios)** | 790 | 324 | 309 | **83.5 %** | **79.6 %** |
| All 23 | 1,340 | 515 | 493 | 83.4 % | 79.8 % |

**DSC-16 is met on the held-out scenarios.** `cd.p_conflict_threshold` is now 0.6; R04's starting value was 0.3.

All 23 scenarios, every threshold:

23 scenarios, 1340 conflicts resolved or occurred, 515 occurred
| Threshold | Alerted | Precision | Recall |
|---:|---:|---:|---:|
| 0.0 | 1340 | 38.4 % | 100.0 % |
| 0.1 | 953 | 51.3 % | 95.0 % |
| 0.2 | 766 | 60.1 % | 89.3 % |
| 0.3 | 661 | 68.1 % | 87.4 % |
| 0.4 | 585 | 74.5 % | 84.7 % |
| 0.5 | 538 | 79.7 % | 83.3 % |
| 0.6 | 493 | 83.4 % | 79.8 % |
| 0.7 | 456 | 87.7 % | 77.7 % |
| 0.8 | 419 | 91.6 % | 74.6 % |
| 0.9 | 387 | 94.8 % | 71.3 % |
| 1.0 | 353 | 96.3 % | 66.0 % |

- **P(conflict) ranks the conflicts:** precision rises steadily with the threshold, from 38 % with every conflict alerted to 96 % at P(conflict) = 1.
- **At the old threshold of 0.3:** precision is 68.1 %.

## Per scenario (BL-2)

| Scenario | Set | Resolved or occurred | Occurred | Alerted at 0.6 | Precision | Recall | D1 (min) | D2 (%) | H1 at 0.3 | Head-on / deadlocks |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| SCN-01 | held out | 3 | 2 | 2 | 100.0 % | 100.0 % | 42 | 33.33 | 4 | 0 / 0 |
| SCN-02 | calibration | 43 | 10 | 12 | 83.3 % | 100.0 % | 44.7 | 76.74 | 4 | 0 / 0 |
| SCN-03 | calibration | 78 | 27 | 29 | 82.8 % | 88.9 % | 32 | 65.38 | 10 | 0 / 0 |
| SCN-04 | calibration | 44 | 21 | 20 | 85.0 % | 81.0 % | 28.4 | 52.27 | 10 | 0 / 0 |
| SCN-05 | calibration | 98 | 33 | 28 | 82.1 % | 69.7 % | 41.3 | 66.33 | 10 | 0 / 0 |
| SCN-06 | calibration | 74 | 25 | 20 | 100.0 % | 80.0 % | 35.5 | 66.22 | 10 | 0 / 0 |
| SCN-07 | calibration | 63 | 26 | 29 | 69.0 % | 76.9 % | 39.8 | 58.73 | 10 | 0 / 0 |
| SCN-08 | held out | 53 | 19 | 27 | 55.6 % | 78.9 % | 29.9 | 64.15 | 6 | 0 / 0 |
| SCN-09 | held out | 37 | 24 | 25 | 92.0 % | 95.8 % | 21.5 | 35.14 | 10 | 0 / 0 |
| SCN-10 | held out | 68 | 21 | 28 | 75.0 % | 100.0 % | 34.4 | 69.12 | 10 | 0 / 0 |
| SCN-12 | held out | 37 | 25 | 23 | 100.0 % | 92.0 % | 22.5 | 32.43 | 8 | 0 / 0 |
| SCN-13 | held out | 80 | 22 | 21 | 81.0 % | 77.3 % | 47.7 | 72.5 | 10 | 0 / 0 |
| SCN-14 | held out | 77 | 31 | 21 | 90.5 % | 61.3 % | 34.6 | 59.74 | 10 | 0 / 0 |
| SCN-15 | held out | 97 | 34 | 32 | 96.9 % | 91.2 % | 42.6 | 64.95 | 10 | 0 / 0 |
| SCN-16 | calibration | 3 | 3 | 3 | 100.0 % | 100.0 % | 5.2 | 0 | 4 | 0 / 0 |
| SCN-17 | calibration | 99 | 28 | 26 | 84.6 % | 78.6 % | 45 | 71.72 | 10 | 0 / 0 |
| SCN-18 | calibration | 2 | 1 | 2 | 50.0 % | 100.0 % | 57.1 | 50 | 4 | 0 / 0 |
| SCN-19 | calibration | 46 | 17 | 15 | 86.7 % | 76.5 % | 40 | 63.04 | 8 | 0 / 0 |
| SCN-20 | held out | 93 | 41 | 34 | 82.4 % | 68.3 % | 36.3 | 55.91 | 12 | 0 / 0 |
| SCN-21 | held out | 123 | 55 | 44 | 77.3 % | 61.8 % | 35.2 | 55.28 | 10 | 0 / 0 |
| SCN-22 | held out | 31 | 16 | 18 | 77.8 % | 87.5 % | 30 | 48.39 | 6 | 0 / 0 |
| SCN-23 | held out | 88 | 31 | 31 | 90.3 % | 90.3 % | 36.5 | 64.77 | 10 | 0 / 0 |
| SCN-24 | held out | 3 | 3 | 3 | 100.0 % | 100.0 % | 5.2 | 0 | 4 | 0 / 0 |

- **Safety:** 0 executed head-on movements and 0 deadlocks in every scenario.
- **Precision varies:** it is low on SCN-08 (55.6 %), SCN-07 (69.0 %) and SCN-21 (77.3 %). SCN-16, 18 and 24 have 2 or 3 conflicts each and say little.
- **Recall is lowest** on SCN-14 (61.3 %), SCN-21 (61.8 %) and SCN-20 (68.3 %): conflicts that occur though few trajectories show them.
- **DSC-05 (median lead ≥ 15 min)** holds in every scenario but SCN-16 and SCN-24 (5.2 min, 3 conflicts each). The threshold does not change D1, nor D2.
- **DSC-09 (≤ 6 alerts per controller-hour)** is not met: H1 was 10 in most scenarios at the first threshold, as before #232.
  - A higher threshold holds back more P2/P3 alerts, so H1 at 0.6 is at most these figures.
  - These runs did not measure it at 0.6. The library evaluation (#245) will.

## On the card (#234)

- **The alert list** shows `P(conflict) NN %` next to each DS-5 conflict that was sampled. The what-if export lists the loop window's conflicts (at most 40, the most likely first) as alerts of type `conflict` with `p_conflict`, the most urgent priority each had, and the km of its resource's first station.
- **The card** shows, for the chosen option, the Monte Carlo G3 line of its plan (#233): **P(hard violation)**, **P(deadlock)** and the **A5 spread** (P10-P90 of the priority-weighted delay over the replays, train-min). An option's `robustness` is the worst cycle of the candidates its best released options came from (highest P(hard) and P(deadlock), widest spread); it is null when no released option was replayed under noise.
- **Export:** `python -m raildss_orchestrator whatif SCN-xx` replays every released option in every cycle (`mc_tier` "all", whatever `ver.mc_g3.tier` says), so the figures are there to show. `web/public/data/SCN-10.json` is the committed example (DSS arm, 20 min); `2025-08-20.json` is the twin's demo card and has no loop, hence no Monte Carlo figures.
