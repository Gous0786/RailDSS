# DISPLIB 2025 benchmark subset (issue #238, BM-1)

**Source:** DISPLIB, the train dispatching benchmark library, https://displib.github.io (SINTEF Digital:
B. Luteberget, G. Sartor). Downloaded on 2026-12-06 from the site's links:

| Archive | SHA-256 |
|---|---|
| `displib_problems_2025-09-17.zip` (112 problems) | `8ff213830b1486d0309a7c40fa25c67d150702f500c7509022797493a7772fb8` |
| `displib_solutions_2025-09-17.zip` (best known solutions, updated 2025-09-17) | `e34e6a52bccd4806b57c0f2450557366f0b5c70f74784e47534488af6c29d03d` |
| `displib_instances_testing.zip` (5 test instances and 3 solutions) | `006c1d32566039c766073e9ae942f20e04c8ec8a891156f7e0d7e1db0773e0f5` |

**Subset kept:**

- `testing/`: the five test instances and the three solutions of the test set, unchanged.
- `problems/<name>.json`: the 25 smallest problems by operation count (up to about 1,400 operations). They cover `nor1_critical` (SINTEF, Norway), `smi_close` and `smi_headway` (Siemens Mobility Italy), `swi_1` (SBB, Switzerland) and `nor3`. The files are unchanged.
- `problems/<name>.best.json`: the published best known solution of each, unchanged. The original file name, which carries the solver team's tag (for example `_wub` or `_openbus`), is recorded in `best_known.json`.
- `best_known.json`: each problem's best known objective and the solution file it comes from.

Used by `python -m raildss_orchestrator benchmark displib` (`docs/optimiser/displib-benchmark.md`). The
files are committed as published; RailDSS is a college learning prototype.
