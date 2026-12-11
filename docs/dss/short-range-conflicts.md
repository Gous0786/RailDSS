# D2's short-notice misses and the first-tick rule (#262, M3-A6)

#225 split D2's largest cause, **too late**, over the 8 disruption families (BL-2): 47 short notice, 27 in progress at the loop's first tick, 3 recurrences. This issue looks for why the short-notice conflicts are first reported so late, fixes what the detector can fix, and takes the first-tick conflicts out of D2.

## Where the short-notice conflicts come from

A probe ran the DSS alone on each family's loop window, with no orders (BL-0's world), 2 min ticks, as the loop does. For each conflict that occurred, it records how it was first seen against the required lead (60 s, `hitl.sm_ack_latency_s`). Results are summed over the 8 families (BL-0 world; a codespace, 2026-12-11):

| Variant | Conflicts | Near | Occurred | Seen in time | Short notice: new pair | Short notice: pair seen earlier | In progress at first tick |
|---|---:|---:|---:|---:|---:|---:|---:|
| As on `main` | 769 | 0 | 152 | 35 | 24 | 29 | 64 |
| Near band P50 start to P90 end | 769 | 0 | 152 | 35 | 24 | 29 | 64 |
| Same, plus 60 s on every P90 end | 795 | 33 | 153 | 34 | 25 | 28 | 66 |
| Same, plus 120 s | 814 | 59 | 154 | 35 | 24 | 28 | 67 |
| Monte Carlo near (≥ 20 % of #232's samples) | 1,375 | 616 | 162 | 41 | 26 | 28 | 67 |
| Monte Carlo near (≥ 40 %) | 845 | 81 | 152 | 38 | 24 | 26 | 64 |
| Every pair over capacity (absolute block) | 821 | 0 | 159 | 35 | 24 | 25 | 75 |
| **Every follower against its leader (automatic block)** | 811 | 0 | 162 | **45** | 24 | 26 | 67 |

What this shows:

- **The near-conflict band is empty in the loop's DSS.** The twin DSS times activities with fixed technical and booked times, so P90 equals P50 and FR-CD-03's band finds nothing. Widening the band, or adding a margin, adds near-conflicts but sees no more of the occurring conflicts in time.
- **Monte Carlo near-conflicts do not help either.** #232's samples spread around the P50, but the short-notice overlaps are not among the trajectories they draw. At 20 %, D2 rises only because hundreds of extra near-conflicts resolve: that would game the KPI, not detect earlier.
- **A detector bug was hiding a third train.** On automatic block (KTV-VZM), the headway check compared only the first two trains by start time in the segment. A third train closer than the line-clear time behind the second was reported only once the first two had left, which is as its overlap began. Each follower is now held to the headway behind the train ahead of it. That is 10 more of the occurring conflicts seen in time.
- **What remains is beyond the DSS's knowledge:**
  - **Trains standing past their departure** (stabled freight, trains held for a crossing). DS-4 predicts them to leave "now" at every tick, so any train about to pass forms an overlap that begins as it is reported. The ground-truth check then counts it as occurred, because the standing train is waiting.
  - **Trains that have just entered the section** (about 10 of the misses). DS-4 predicts the trains in the section only: a train is unknown before its entry.
  - **The same pair further along the line** (the second short-notice column): a following conflict that moves from one block to the next under a new key.

## The first-tick rule

A run that starts mid-day finds conflicts already under way, or due in less than the required lead. No loop could have acted on them. They are an artefact of the evaluation window (`scenarios.loop_for`), not a loop failure.

**Rule.** A conflict first reported at the loop's first tick with less than the required lead is *in progress at the first tick* (`conflict_kpi.in_progress_at_start`).

- **D1 and D2** leave it out (`ConflictLog.kpis(from_s=..., required_lead_s=...)`). It is counted apart as `D2_in_progress_at_start` in the evaluation export.
- **The D2 breakdown** counts it apart too (`in_progress_at_start`, its own column) and leaves it out of *Occurred*. It is no longer in *too late*, whose split is now recurrences and short notice.

## Before and after

`python -m raildss_orchestrator evaluate <families> --arm BL-0 --arm BL-2 --span-min 30 --seeds 1`, #220's deterministic setting, `main` (3890f0f) against this branch. The runs were split between 2 codespaces (4-core, `opt.parallel.workers` 3) and WSL.

BL-2 per family (before → after). D2 after leaves out the conflicts in progress at the first tick; before, they were in D2 and in *too late*.

| Family | D2 (%) | D1 (min) | H1 | Occurred | Short notice | Recurrences | In progress at first tick | A5 (train-min) |
|---|---|---|---|---|---|---|---|---|
| SCN-02 | 76.74 → 75.81 | 44.7 → 32.6 | 0 → 0 | 10 → 15 | 4 → 7 | 0 → 0 | 0 → 0 | 18,321.0 → 18,656.2 |
| SCN-03 | 65.38 → 65.38 | 32.0 → 31.0 | 10 → 10 | 27 → 27 | 5 → 6 | 2 → 1 | 5 → 5 | 26,921.4 → 26,921.4 |
| SCN-04 | 52.27 → 53.49 | 28.4 → 29.6 | 10 → 10 | 21 → 20 | 5 → 5 | 0 → 0 | 2 → 2 | 19,796.7 → 19,796.7 |
| SCN-05 | 66.33 → 70.83 | 41.3 → 41.1 | 8 → 8 | 33 → 28 | 5 → 4 | 0 → 0 | 5 → 6 | 19,714.1 → 19,714.1 |
| SCN-06 | 70.13 → 66.67 | 35.5 → 35.0 | 10 → 12 | 23 → 22 | 11 → 9 | 1 → 0 | 4 → 5 | 21,438.8 → 21,491.1 |
| SCN-07 | 58.73 → 59.68 | 39.8 → 37.8 | 8 → 8 | 26 → 25 | 6 → 4 | 0 → 2 | 3 → 3 | 17,990.0 → 17,507.1 |
| SCN-09 | 35.14 → 43.33 | 21.5 → 26.3 | 10 → 10 | 24 → 17 | 6 → 4 | 1 → 1 | 6 → 7 | 21,938.5 → 21,875.8 |
| SCN-10 | 69.12 → 71.64 | 34.4 → 35.0 | 10 → 8 | 21 → 19 | 4 → 4 | 0 → 0 | 2 → 2 | 20,584.3 → 20,584.3 |
| **8 families** | **61.7 → 63.4** (mean) | 34.7 → 33.6 (mean) | 8.25 → 8.25 (mean) | 185 → 173 | **46 → 43** | 4 → 4 | 27 → 30 | |

- **D2 improves by 1.6 points (mean), and the short-notice count falls from 46 to 43.** Too late without the first-tick conflicts goes from 50 to 47. DSC-04's target is 90 %: the gap is about 27 points.
- **The first-tick rule** takes 30 conflicts out of D2's denominator and out of *too late*. It changes D2 little: most of them would have counted as occurred either way.
- **The headway fix finds conflicts the detector missed.** SCN-02 reports more conflicts (10 → 15 occurred), and some of them short notice: a third train's headway is now seen, but on SCN-02 still within the required lead.
- **The largest cause is now not targeted (54 of 173).** Some conflicts that came too late are now seen in time, but no plan decision acts on them (*not targeted*: 39 → 54). That is the planning side of D2, not detection.
- **DSC-05 is met:** the median D1 lead is 26–45 min in every family (at least 15).
- **DSC-09 is unchanged:**
  - H1 stays above 6 per controller-hour in 7 of the 8 families, as before. SCN-06 goes from 10 to 12 and SCN-10 from 10 to 8; the mean is 8.25 both ways.
  - No floods (H2 = 0).
  - The alert load is the existing one, not this change. #245's library evaluation measures it with #232's P(conflict) gate.
- **Safety:** 0 executed head-on movements and 0 deadlocks in every family, before and after.

**Where it ran.**
- 2 GitHub codespaces (4-core): `main` and this branch, SCN-02, 03, 05, 06 and 07. About 29 core-hours; both deleted.
- WSL: SCN-04 before, and SCN-09 and SCN-10 both ways.

The codespaces stopped once for inactivity and the runs were restarted. SCN-04's `main` run crashed on its codespace (a forked worker killed, as in #232) and ran on WSL. The `main` runs are in [`docs/kpi/short-range/before/`](../kpi/short-range/before/).

The re-published breakdown is [`docs/kpi/d2-unaddressed.md`](../kpi/d2-unaddressed.md).
