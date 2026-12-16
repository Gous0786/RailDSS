# RailDSS

**RailDSS** is AI-powered **decision support for Indian Railways section controllers**, with a
section-level digital twin.

- **Advisory and non-SIL.** It detects conflicts and recommends verified precedence, crossing and
  recovery options. The controller accepts, modifies or rejects them.
- **Not a safety layer.** Interlocking and Kavach remain the safety layer, and RailDSS never sets
  routes.

The demo section is **Kottavalasa Jn (KTV) – Palasa (PSA)**, East Coast Railway, Waltair division:
176.83 km and 22 stations. KTV–VZM is 3-line automatic block; VZM–PSA is double-line absolute block.
It is built from a real COA, WTT and freight dataset committed under `data/raw/ktv-psa/`. The
published network is **`KTV-PSA-2025-08-r2`**.

**Documentation:**
- [docs/README.md](docs/README.md): index of decision records, KPI reports, calibration, scenarios and reviews.
- [docs/architecture.md](docs/architecture.md): pipeline, package map, import boundaries and data flow.
- [docs/roadmap.md](docs/roadmap.md): milestones M0-M6 with status, the M3 goals, critical path and exit criteria.

The requirements live in the **RailDSS Software Specification** (v2.0, a project artefact).

## Status

- **M0 (KTV-PSA ETL and foundations): done.** See DR-0002.
- **M1 (baseline loop): done, with recorded deviations.** See [DR-0008](docs/decisions/0008-m1-exit-review.md).
  - The twin runs real days.
  - Scenario library v0 has 10 scenarios.
  - The closed-loop replay runs with greedy (and optional CP-SAT) recommendations through gates G0-G3,
    the HITL lifecycle and the executor.
  - The mutation catch is 100 %, and TLA+ finds 0 violations.
  - The UI has the control chart, mimic, queue, alerts and cards.
  - Audit and replay work.
- **M2 (optimiser MVP demo): done, with deviations.** See [DR-0010](docs/decisions/0010-m2-exit-review.md)
  and the criteria in [docs/kpi/dsc-m2.md](docs/kpi/dsc-m2.md).
  - CP-SAT rolling horizon as the DSS planner (freeze, stability, line choice, single-line working),
    contrasting options, disruption options (re-cross, short-terminate, contingent ETR plans), boundary
    acceptance windows.
  - Freight LightGBM run-time model; scenario library v1 (22 executable scenarios, the 27 real days);
    comparison arms BL-0/1/2/3/5; what-if and management views; alert manager.
  - Met: DSC-03, 05, 07, 08, 09, 12, 20; time-to-quality curves published.
  - Deviations accepted: DSC-06 Tier 1 and disruption P95 (Tier 2 met), DSC-10 passenger timing, DSC-23
    P50 MAE, the A5 termination penalty (DR-0009); fast runs need Linux (the forked twin).
- **M3 (uncertainty and disruptions): done, with deviations.** See [DR-0012](docs/decisions/0012-m3-exit-review.md)
  and [docs/kpi/dsc-m3.md](docs/kpi/dsc-m3.md).
  - Met: DSC-13 (passenger prediction), DSC-16 (P(conflict) alerts), DSC-19 (Monte Carlo G3); Z3 G4,
    infeasibility explanations, the MILP cross-check and the DISPLIB benchmark.
  - Met also: M3-SC-5 (no regression; DSC-07 40 / 40 on the quiet machine), DSC-06 Tier 2 (30.0 s) and
    the disruption first plan with Monte Carlo (25.3 s).
  - Not met: the DSS-against-greedy benefit (DSC-01, 02, 04, 21, 22, 24), DSC-06 Tier 1 (19.8 s against
    10 s), M3-SC-1, 2 and 3.
  - Deviations accepted: a 2-seed / 1-seed evaluation budget, the multi-day replay not re-run, the full
    08-10 h demo replay not finished, DSC-06 Tier 1, DSC-11.
- **Known limits** (DR-0012):
  - **The DSS does not yet beat greedy:** DSC-01, 02, 04, 21, 22 and 24 are not met (A5 0.5 % below greedy).
    Only the orders the loop issues reach the ground truth; the realised gain tracks the predicted one only
    weakly (Spearman 0.24), and the largest cause of unaddressed conflicts is that no plan decision targets
    them.
  - **The DSS is no worse than doing nothing on every disruption family.** On the 2025-08-20 demo replay it is
    still behind, by less: with the M3 planner (#243), CP-SAT over 08:00-09:00 gives A5 31,516 against BL-0
    30,513 (+3.3 %), and the contrast run over 08:00-08:30 is level (30,449, -0.2 %). The 08:00-10:00 run
    with the M3 planner did not finish, so M3-SC-1's demo part is not shown on the full window.
  - DSC-11 (SME face validity) is not run: there is no SME panel.
  - Passenger timing: 31.9 % of spans within 1 min of their own booked time (per-leg ceiling about 52 %,
    DR-0005), accepted as a documented limitation (DR-0009).
  - No passenger actuals: passenger KPIs are quoted against BL-0 only (FV-03).

## Quick start

Needs [uv](https://docs.astral.sh/uv/) and, for the web UI, Node.js 20+.

```bash
uv python install 3.12 && uv sync      # Python 3.12 and every dependency
npm --prefix web ci                    # web UI dependencies
npm --prefix web run dev -- --host 127.0.0.1 --port 5173   # web UI on http://127.0.0.1:5173
```

`npm --prefix web start` also works, but it re-installs and opens a browser (`--open`); `run dev` is the
command to use from a terminal or a remote session.

**Run the replay, scenarios and evaluation in Linux (WSL 2 on Windows).** The forked twin uses `os.fork`;
on Windows every twin run replays from midnight and is 5-10× slower (DR-0010 D5). In WSL, keep the checkout
on the Linux filesystem (for example `~/raildss`), run `uv sync` there, and use the same `uv run ...`
commands. The web UI, the checks and the tests run on either.

## One-command runs

| What | Command |
|---|---|
| Twin: one real day under BL-0 | `uv run python -m raildss_twin run --date 2025-08-20` |
| Closed-loop replay demo (DSS against BL-0, 08:00-10:00) | `uv run python -m raildss_orchestrator replay --report docs/kpi/replay-ktv-psa-2025-08-20.md` |
| Disruption scenarios: twin hashes | `uv run python -m raildss_twin scenario run` |
| Disruption scenarios: KPIs under BL-0 and the loop | `uv run python -m raildss_orchestrator scenarios --report docs/kpi/scenarios-v0.md` |
| Web UI (control chart; `G` mimic; queue, alerts, cards; `L` audit) | `npm --prefix web run dev -- --host 127.0.0.1 --port 5173` (http://127.0.0.1:5173) |
| Live interactive demo: trains on an accelerated clock, live alerts and cards, accept / reject / modify into the twin, injected disruptions ([docs/demo/live-demo.md](docs/demo/live-demo.md), #300) | `uv run python -m raildss_orchestrator serve --day 2025-08-20 --from 08:00 --speed 60` (`live-check` runs a scripted session against it) |
| Export a day for the web UI | `uv run python -m raildss_twin chart --date 2025-08-20` |
| Modification checks for the modify sandbox (`M` on a card): seeded changes, each solved and, when infeasible, explained (FR-OPT-16, #236) | `uv run python -m raildss_orchestrator modify-check --date 2025-08-20` (`web/public/data/modify-2025-08-20.json`) |
| M2 demo success criteria (DSC-01..12, 20..24) from the committed evidence | `uv run python -m raildss_orchestrator dsc-report --write` (`docs/kpi/dsc-m2.md`) |
| Evaluation of library v1 (BL-0/1/2/3/5) over 5 seeds with deterministic CP-SAT (#220), in batches, then the management view's export | `uv run python -m raildss_orchestrator evaluate SCN-02 SCN-03 --span-min 30` (`--seeds N`, `--first-seed K` to add seeds, `--wall-clock` to drop determinism), then `evaluate --merge web/public/data/evaluation.json` |
| Running-time calibration (DSC-10) | `uv run python -m raildss_twin calibrate` (`--write` updates the report) |
| Data checks (DQ, publication, KPI reference, manifests) | `uv run python -m raildss_etl dq --check && uv run raildss network publish --check && uv run python -m raildss_etl kpi-reference --check && uv run python tools/manifest.py --check` |

## Setup (development)

Requires [uv](https://docs.astral.sh/uv/) and, for local infrastructure, Docker.

```bash
uv python install 3.12
uv sync                       # creates .venv with dev tools
uv run pre-commit install     # optional: run checks on commit
```

## Checks (same as CI)

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run lint-imports           # import boundaries (verifier independence, NFR-MNT-02)
uv run pytest -n auto -m "not slow"   # the fast suite, in parallel (includes the dataset manifest check)
uv run pytest -n auto                 # everything, in parallel (the slow whole-day twin, loop and scenario tests too)
```

Licence gate (NFR-LIC-02), run in CI on runtime dependencies only:

```bash
uv pip install pip-licenses
uv run --no-sync pip-licenses --format=json --with-system > licences.json
uv run --no-sync python tools/check_licences.py licences.json
```

It fails on BSL, ELv2, SSPL, Prosperity, GPL or AGPL. LGPL and unknown licences are reported for review.

## Local infrastructure

```bash
cp .env.example .env          # set POSTGRES_PASSWORD and the KAFKA_*_PASSWORD values; .env is git-ignored
docker compose up -d db kafka
uv run python -m raildss_common kafka apply   # topics + ACLs from config/kafka/topics.yaml (idempotent; as admin)
uv run python -m raildss_common kafka check   # DQ-12: DSS principals cannot reach gt.*
```

Kafka clients authenticate with SASL/PLAIN as one of `admin`, `twin`, `evaluation` or `dss`
(`RAILDSS_KAFKA_USERNAME` / `RAILDSS_KAFKA_PASSWORD`). Every message uses the versioned event
envelope (`schemas/events/envelope-1.0.schema.json`, spec §6.2); see `raildss_common.envelope`
and `raildss_common.bus`. Kafka integration tests: `RAILDSS_TEST_KAFKA_BOOTSTRAP=localhost:9092 uv run pytest -m kafka`.

| Service | Image | Port |
|---|---|---|
| `db` | `timescale/timescaledb-ha:pg17.11-ts2.31.0` (PostgreSQL 17 + TimescaleDB + PostGIS) | 5432 |
| `kafka` | `apache/kafka:4.4.0` (KRaft, single node) | 9092 |

## Package layout

| Package | Purpose | Spec |
|---|---|---|
| `raildss_common` | Event envelope, Kafka bus, topic catalogue and ACL lint | §6.2, issue #19 |
| `raildss_schema` | Canonical data model (micro, meso and macro); strict typing; DDL and store | §6.1, issue #4 |
| `raildss_params` | Parameter register: every rule value is configuration with a source | C-05, App. B, issue #3 |
| `raildss_etl` | KTV-PSA ETL, DQ, validator, network publication (`raildss` command), rolling-stock templates, KPI reference | §6.6, issues #5-#18, #63, #66 |
| `raildss_twin` | Digital twin: calibration, simulator, observation model, injector, station masters, G3 sandbox, scenarios, chart and mimic export | §3.3, issues #13-#16, #20, #51-#53, #59, #87 |
| `raildss_dss` | DSS services DS-1 to DS-5 (ingestion, state, prediction, conflict detection) and the KPI engine. **Must not import** the twin | §4, FR-TWIN-14 |
| `raildss_optimiser` | Greedy rolling dispatcher and warm-started CP-SAT | §8.4, issues #75, #76 |
| `raildss_verifier` | Gates G0-G2, rule catalogue, offline auditor. **Must not import** the optimiser, twin or ETL | §9, NFR-MNT-02 |
| `raildss_hitl` | Recommendation lifecycle (TLA+-checked) and executor | §3.8, issues #82, #83 |
| `raildss_orchestrator` | Rolling decision loop, closed-loop replay, scenario report, audit replay | DS-9, issues #84, #90, #57 |
| `raildss_audit` | Hash-chained audit log | FR-AUD-01, issue #85 |

The import boundaries are enforced by import-linter; see [docs/architecture.md](docs/architecture.md).

Other folders: `tools/` (licence gate, dataset manifest), `tests/`, `data/` (see below).

## Data

| Folder | Contents | Rules |
|---|---|---|
| `data/raw/ktv-psa/` | The 14 KTV–PSA CSV files exactly as supplied, plus `PROVENANCE.md` and `MANIFEST.sha256` | **Read-only input.** Never edited; all cleaning happens in the ETL (spec C-13). Stored byte-for-byte (`.gitattributes`: `data/** -text`) |
| `data/derived/ktv-psa/` | `psa_station_lines_derived.csv` (Palasa line identities and **estimated** CSR from research report 06), the derived alignment, gradients and curves, and the running-time calibration outputs | Estimates and derived data; see the provenance card |
| `data/published/` | Network publications: `KTV-PSA-2025-08-r2` (current, with `train_run` and the rolling-stock tables) and `KTV-PSA-2025-08` (previous, kept unchanged) | A content change needs a new label (DR-0006) |
| `data/external/osm-dem/` | Provenance card for the OpenStreetMap and Copernicus DEM gap-fill inputs (issue #14) | Attribution text must be copied wherever these data are distributed or shown |
| `data/interim/` | ETL intermediate output | Git-ignored, rebuilt from `data/raw` |

Verify integrity at any time:

```bash
uv run python tools/manifest.py --check
```

If the raw extract is ever replaced deliberately, regenerate its manifest with
`tools/manifest.py --write data/raw/ktv-psa --force` in a reviewed PR.

## Parameter register (issue #3)

Every rule value and threshold lives in `config/parameters.yaml`, with a source and a status
(V / DATA / EST / U / SA / DUMMY). Code reads values only through `raildss_params`:

```python
from raildss_params import get, value

value("abs.subblock_spacing_km.ktv_vzm")  # 1.0 (DUMMY, see docs/params/dummy-values.md)
get("station_line.csr.psa").bounds  # low / high for an estimated value
```

```bash
uv run python -m raildss_params lint                    # register lint
uv run python -m raildss_params dummy-report --write    # regenerate docs/params/dummy-values.md
uv run python tools/lint_literals.py                    # no literal rule values in src/
```

Structural constants that are not rule values (e.g. an EPSG code) go in
`config/literal_allowlist.txt` with a reason, and are reviewed in the PR.

## Canonical schema (issue #4)

`raildss_schema.entities` defines the M0 entities as Pydantic models. Every entity carries the
version stamps and a `raw` field for unmapped source columns. Datetimes are stored in UTC.
The SQL migrations (`migrations/`) and JSON Schemas (`schemas/`) are **generated** from the models:

```bash
uv run python -m raildss_schema generate      # after changing a model
uv run python -m raildss_schema check         # CI: fails if generated files are stale
uv run python -m raildss_schema migrate up --url postgresql://raildss:<pw>@localhost:5432/raildss
RAILDSS_TEST_DB_URL=postgresql://... uv run pytest -m db   # DB round-trip tests
```

## KTV-PSA ETL (issues #5, #6)

`config/mapping/ktv_psa.yaml` maps every column of the 14 source files to a canonical field, to `raw`
(kept, unused) or to `ignore` (dropped, with a reason). The ETL reads file paths, cleaning policy, date
formats and expected row counts from it. A Markdown view for review: `docs/etl/mapping-ktv-psa.md`.

```bash
uv run python -m raildss_etl mapping-check         # mapping vs dataset headers and schema
uv run python -m raildss_etl mapping-doc --write   # regenerate the Markdown view
uv run python -m raildss_etl stage1                # load & clean -> data/interim/ktv-psa/*.parquet
uv run python -m raildss_etl geo-fetch              # cache + verify the OSM and GLO-30 inputs (issue #14)
uv run python -m raildss_etl gradients             # synthetic gradients and curves -> data/derived/ktv-psa
uv run python -m raildss_etl dq --check              # whole ETL in memory -> DQ report; fails on drift from docs/etl/dq baseline
uv run python -m raildss_etl kpi-reference --check  # historical freight KPIs (FR-KPI-11, BL-5) vs docs/kpi; --write to refresh
```

Stage 1 drops spreadsheet-export columns, blank and repeated-header rows and exact duplicates, parses
the three date formats (year 99 -> 2099), localises freight timestamps to IST, splits WTT seconds into
day offset + time of day, and writes `stage1_report.json`. It never writes inside `data/raw/`.

## Network publication (issue #18)

`raildss network publish` runs the whole ETL, validates the network (DQ-10: crossing stations have
loops with CSR > 0, block sections have a system and a length, routes are consistent, references and
version stamps) and writes `data/published/KTV-PSA-2025-08-r2/`: one JSON file per canonical entity,
`network.json` (versions, counts per layer, **network hash**), a provenance card and a manifest. It
refuses to publish while the validator reports an error. Re-run it (and `dq --update-baseline`)
after changing inputs or `config/parameters.yaml`; CI fails on any difference. The network hash covers
the network content only, so a register edit keeps it; a content change under an existing
`network_version` is refused and needs a new `network.version` (DR-0006).

```bash
uv run raildss network publish --check              # CI gate: rebuild and compare byte for byte
uv run raildss network show KTV-PSA-2025-08-r2         # version stamps and record count per entity
uv run raildss network load KTV-PSA-2025-08-r2 --db-url postgresql://...   # PostgreSQL + PostGIS
```

## Twin skeleton: one real day (issue #20)

`python -m raildss_twin run` simulates one day on the published network under policy BL-0 (booked order,
first come first served, nearest free permitted line). A SimPy meso model: COA block lines on VZM-PSA
and synthetic sub-blocks on KTV-VZM are unit resources, station lines too, reception and despatch only
along Connections edges, running times from the calibration of issue #16, dwell from the WTT. The input
is the WTT for a date plus the freight `DayInstance` of that day. It emits `gt.*` events (evaluation
only) and reports deadlocks with their location instead of hiding them.

```bash
uv run python -m raildss_twin run --date 2025-08-20                  # headless, about 20 s
uv run python -m raildss_twin run --date 2025-08-20 --seed 7 --trace-out trace.jsonl
uv run python -m raildss_twin run --speed 60 --until-h 1 --kafka     # x60 clock, stream gt.* to Kafka
uv run python -m raildss_twin run --speed 30 --control               # then type: pause | resume | speed 60
```

The trace hash is a SHA-256 over the emitted events in order; the same plans and seed give the same hash.
M1 added the following:
- seeded perturbations (`--perturb`);
- the observation model (`obs.*` under profiles D0-D3, `--profile`);
- the disruption injector;
- the station-master agents.

Passenger runs come from the published `train_run`, and the rolling stock from the published templates.

`python -m raildss_twin displib --from-h 0 --to-h 2` converts a window of the day into the solver-facing,
DISPLIB-style IR (operations, resources, release times, delay objective); see `docs/twin/displib-ir.md`.
No DISPLIB instance or verifier is used or committed (licence unstated).

## Ingestion and data quality (issue #70)

`python -m raildss_dss ingest` is DS-1. It validates every `obs.*` / `ops.*` record (invalid ones go to
the dead-letter topic), drops duplicate `event_id`s and orders events on event time with a watermark
per source. Events more than `ingest.late_threshold_min` behind are kept but flagged `late`. It raises
a P4 "data stale" alert when a source misses `ingest.heartbeat_missed_limit` heartbeats, flags trains
with no fix for `state.stale_threshold_min`, and prints per-source metrics.

```bash
uv run python -m raildss_twin run --until-h 2 --profile D2 --trace-out trace.jsonl
uv run python -m raildss_dss ingest --trace trace.jsonl              # replay a twin trace
uv run python -m raildss_dss ingest --kafka --speed 60               # live, as the dss principal
```

`python -m raildss_dss state --trace trace.jsonl --every-min 10` replays the same trace through DS-3 state
estimation (issue #71). Each train gets its resource (station or block), km, speed, delay and fix age,
and is flagged stale (position unknown, never extrapolated) after `state.stale_threshold_min`. It prints
the snapshot `S_t` versions and hashes; `--out snap.json` writes the last snapshot.

`python -m raildss_dss predict-eval --write` trains the DS-4 process-time tables (freight P10/P50/P90
per block, direction and loaded/empty) on the first `pred.train_days` days of the freight log. It then
scores ETA accuracy on the held-out days against persistence and schedule baselines, at
`pred.eval_horizons_min`, and writes `docs/dss/eta-evaluation.md` (issue #72).
`raildss_dss.predict.Predictor` propagates ETA/ETD P50 and P90 from a state snapshot under a plan's
orderings.

`python -m raildss_dss conflicts --trace trace.jsonl --at-h 2` runs DS-5 conflict detection (issue #73)
at a time of a replayed trace, using state, prediction and resource occupations over `cd.horizon_min`.
It reports types 1-4, 6 and 7 with priority, lead time, the P90 near-conflict band and
`NO_FEASIBLE_RESOLUTION`. `raildss_dss.conflicts.StabilityTracker` reports alert stability.

## Web UI: control chart (issue #86)

A React app in `web/` shows the COA-style time-distance control chart of a twin day on KTV-PSA:
stations and loops on the distance axis, the twin's actual train lines (solid), the WTT (faint), the
"now" line, and a recommendation preview with a before/after toggle. Run it with (needs Node.js 20+):

```bash
npm --prefix web ci                                        # once
npm --prefix web run dev -- --host 127.0.0.1 --port 5173   # Vite on http://127.0.0.1:5173
```

`npm --prefix web start` does the same but re-installs first and opens a browser (`vite --open`).

The chart reads `web/public/data/<day>.json`, which comes from a twin replay. The data for 2025-08-20
is committed. Export another day with:

```bash
uv run python -m raildss_twin chart --date 2025-08-12
```

`G` (or the Mimic button) switches to the **schematic mimic** (issue #87, FR-UI-06). It is a
straight-line SVG generated from the published layout: main lines, loops with their usable length,
block sections split into automatic sub-blocks, and signals. It shows the twin run's occupancy and
train icons (number, direction and delay colour) at the time cursor. It is supervisory only, with no
route setting.

It is keyboard-first: press `?` for the shortcuts. `P` opens the recommendation, `1`/`2`/`3` selects an
option, `V` toggles preview off / before / after, `A` accepts, `M` modifies (sandbox), `R` rejects
with a reason, and `Esc` closes. Other keys: `←`/`→` pan, `+`/`−` zoom, `N` jumps to now, `Space`
plays the replay. With the mouse, the wheel zooms, dragging pans and a click selects a train.

The recommendation in the data is a **DEMO**: it holds one freight train at its entry, replayed in
the twin, until the optimiser produces real recommendations. Accept, modify and reject only write to
the on-screen decision log. The chart is an in-house D3 + Canvas component (`d3-scale`, ISC), the
DR-0001 §3.4 fallback. `npm --prefix web run licences` is the npm licence gate and
`npm --prefix web run licences:report` also writes `web/licences.json` (CI uploads it as an artifact).

Packaging and attributions (issue #89): the chart and the About page are separate chunks
(`npm --prefix web run check-chunks` after a build). The **About** button (or `I`) shows the OSM and
Copernicus attributions, the production dependencies with their licences and the Grafana note; the chart
carries a corner "© OpenStreetMap contributors" link (DR-0001 §5.3). Production dependencies are pinned
exactly. To show a "Health ↗" link to Grafana (an unmodified, separate service, DR-0001 §4), start the UI with
`VITE_GRAFANA_URL=http://localhost:3000 npm --prefix web run dev -- --host 127.0.0.1 --port 5173`.

## Greedy priority dispatcher (issue #75)

`python -m raildss_optimiser greedy --at-h 8` plans the next `cd.horizon_min` of a twin day from 08:00. It
serves every queue by `policy.weights` (relief trains first, ties to the earliest arrival), chooses
lines (own direction before MID), and checks the plan with gate G2. `--close DUSI~PDU/UP@8.5-9.5`
closes a line for single-line working and `--exit-closed PSA@8.5-9` closes a boundary exit (trains
are held at the last block station). `--conflicts` runs the DSS chain (DS-1 to DS-5) up to that time
and prints a recommendation for every detected conflict. `RollingDispatcher` re-plans on
`opt.replan_triggers` and at least every `opt.replan_max_interval_min`, keeping decisions inside
`opt.freeze_window_min`.

## Closed-loop replay of a real day (issues #84, #90)

`python -m raildss_orchestrator replay --report docs/kpi/replay-ktv-psa-2025-08-20.md` is the M1 demo:
the twin plays 20 Aug 2025 (WTT plus the real freight day) from 08:00 to 10:00, the DSS chain
(DS-1 to DS-5) reads its observed feeds, and every re-plan (on triggers and at least every 5 min, OD-25)
builds greedy options, checks them with gates G0-G3 and releases only verified ones into the
recommendation lifecycle. The evaluation policy accepts the best option, the executor issues its control
orders and the station masters acknowledge them; the day is then re-simulated under those orders. The
report compares the KPIs of the DSS arm with BL-0 (same seed, same demand) and lists what the loop did.
`--from-h/--to-h` set the window, `--cpsat` adds warm-started CP-SAT options, `--planner cpsat` makes CP-SAT the primary planner with freeze and stability (issue #152), `--close SEG/LINE@FROM-TO`
adds a closure and `--out run.json` keeps the full log. `python -m raildss_orchestrator run` is the same
loop without the report. See `docs/dss/orchestrator.md`. The result of the committed run is in
`docs/kpi/replay-ktv-psa-2025-08-20.md`.

The committed report (greedy options, 08:00-10:00, last regenerated for #161) has 117 of 117 candidate
plans verified (G0-G3), 58 recommendations accepted and 75 control orders issued. The DSS ends **behind**
BL-0 on the day's A5 (32,457 against 30,513 train-min, +6.4 %), although its P90 exit delay is lower (65.1
against 84.9 min). A run on 2026-12-04 in WSL with the current `main` gave the same picture: 108 of 121 plans
verified, 55 accepted, 71 orders, A5 33,359 against 30,513 (+9 %), P90 exit delay -8.7 min, 30 fewer
unplanned stops, freight detention +22 h. Making the DSS no worse than BL-0 here is an M3 exit criterion
([roadmap](docs/roadmap.md)). With the M3 planner (issue #243, WSL 2026-12-14; the committed variant reports),
CP-SAT as the primary planner over 08:00-09:00 has 155 of 176 candidate plans verified, 65 orders and A5
31,516 against 30,513 train-min (+3.3 %, [report](docs/kpi/replay-cpsat-ktv-psa-2025-08-20.md)); the greedy
contrast run over 08:00-08:30 has 26 of 26 verified, 26 orders and A5 30,449 against 30,513 (-0.2 %,
[report](docs/kpi/replay-contrast-ktv-psa-2025-08-20.md)). The 08:00-10:00 report above is the older
greedy run. Run it in WSL: on Windows it replays from midnight and is much slower. The
greedy plan is a pure function of the day and its directives, so an unchanged world reproduces the
decisions of earlier plans. Frozen decisions (commit window, started, accepted orders) are therefore only
checked (VER-FRZ-01). They are imposed as holds only when the world changes (a closure or a closed exit),
because a hold sends a train that was queueing to the back of its queue (issue #127). It is still one 2-hour demo window, not a benefit claim.

## Disruption and what-if view (issue #172)

`python -m raildss_orchestrator whatif SCN-05 [--arm BL-1 --arm DSS] [--span-min 60]` exports a disruption
scenario for the web UI as `web/public/data/SCN-05.json` (listed in `index.json`, so it appears in the Day
selector): the chart document of the day under BL-0 with the scenario's disruptions, plus one **what-if
variant** per arm of the decision loop (BL-1: greedy, DSS: CP-SAT) replayed over the whole day, with the lines
of the trains it changes, the impact per train, the rule auditor over the replay and the arm's KPIs against the
baseline. An arm takes one loop run (about 25 min); arms can be exported one at a time into the same file. In
the web app, **What-if** (or `W`) opens the view: the incident list and detail (type, cause, location, start,
real end, ETR with its uncertainty and source, lines affected, linked trains, owner), the variant to draw on
the chart against the baseline, and the plan comparison table. It is always a sandbox: it reads an export and
never changes anything live. The mimic shows the baseline run only. The committed export is SCN-05 (a DN line
blocked between CPP and SGDM, 60-minute loop window around it): in that window the greedy loop changes no train
line and the CP-SAT loop changes five, with a slightly higher weighted delay (+72 train-min of 8830) and 0.25 h
less freight detention.

## Management KPI view (issue #173)

**Management** (or `E`) in the web app shows the KPIs per arm (BL-0 no action, BL-1 greedy, BL-2 / DSS, BL-3
noisy predictor, BL-5 history) and per scenario from an **evaluation export**, with the difference from BL-0, the
absolute targets of DSC-04, 05 and 09 and the acceptance criteria of the DSS arm. The export format is defined in
[`docs/kpi/evaluation-export.md`](docs/kpi/evaluation-export.md) and `docs/kpi/evaluation.schema.json` (one document
per run with run metadata and one row per scenario and arm); the evaluation runner (#168) is to produce it as
`web/public/data/evaluation.json`. The committed file is the evaluation of library v1 (issue #170: every
executable scenario under BL-0, BL-1, BL-2, BL-3 and BL-5, each in its own window; `docs/kpi/evaluation/`, merged by
`evaluate --merge`), read with the criteria in [`docs/kpi/dsc-m2.md`](docs/kpi/dsc-m2.md); a hand-made **sample**
(`web/src/evaluation/sample.evaluation.json`, `run.sample: true`) makes the view show a SAMPLE DATA banner in its
tests, and `tests/docs/test_evaluation_schema.py` validates both and keeps the KPI names in step with the code.

## Contrasting options on the card (issue #174)

The recommendation card lists up to three options of the decision with their contrast (weighted delay against the
baseline, trains later and earlier, verifier, and the train each serves first), and the drawer (`D`) puts them side by
side with the orders only each has. `1` / `2` / `3` still select an option; **`Y`** shows the 'why not' answers: for the
decision, the loop's re-solve with the other precedence (issue #154): possible and verified with its cost in passenger
delay-minutes against the best plan, not possible (the rules that forbid it), or the order the best plan already has.
The card reads optional fields of the chart export: `Option.first` (the train it serves first), `Preview.decision` (the
loop's `DecisionRecord`: trains, resource, options, precedences) and `Preview.why_not` (its `ContrastRecord` list);
`raildss_orchestrator.whatif.contrast_fields(cycle)` maps a planning cycle to them. A decision with one precedence, one
option or no re-solve is shown as that ("One option only: nothing to contrast", "No re-solve in this export"); the
committed exports do not carry loop decisions yet, so the tests use a hand-made export of three options and
`web/src/ops/contrast.test.tsx` renders the card and the drawer from it.

## Multi-day replay (issue #169, FV-06)

`python -m raildss_orchestrator multiday run --day 2025-08-12 --arm BL-1` (or `BL-2`) runs the decision loop of one
arm over a 6 h window (06:00-12:00) of one real day and compares the day with BL-0; each run writes
`docs/kpi/multi-day/<day>.<arm>.json` (BL-1 takes 40-60 min, the CP-SAT BL-2 90-110 min, so a run is one day and
one arm, in parallel). `multiday report --export web/public/data/evaluation.json` writes
[`docs/kpi/multi-day-replay.md`](docs/kpi/multi-day-replay.md) (per day, the differences and their spread over five
real days: 2025-08-05, 12, 15, 20 and 22) and the evaluation export the management view reads. Result: the weighted
delay falls against BL-0 on 4 of 5 days with either arm (the exception, 2025-08-12, is the day with the lowest BL-0
delay); BL-2 does not beat BL-1 on A5 in this sample (mean +126 train-min, better on 2 days of 5) and its alert load
is higher.

## Alert manager (DS-14, issue #209)

The detector raised an alert for every conflict of every re-plan: 47 to 54 per controller-hour and 66 to 81 floods a
day on the nominal days (issue #163), against the DSC-09 targets of 6 and 0. `raildss_dss.alert_manager` turns them
into what the controller is shown (`ManagedAlertLog`, used by the loop and by `alert-load`). Its thresholds are the
register parameter `alert.manager`:

- **P1 is always shown**, never grouped, deduplicated, suppressed or rate-limited.
- **Deduplicate:** a conflict reported again within `dedup_min` (30) of the last tick it was reported is a repeat.
- **Suppress:** a conflict of a train under a released recommendation in force is answered by its card (the loop passes
  the covered trains; `suppress_covered`).
- **Group:** a conflict joins the open cluster it shares a train or a resource with, and a cluster is open
  `group_window_min` (45) from when it opened, so a busy section cannot chain one group over the day.
- **Rate-limit:** at most `rate_limit` (4 in 10 min) notifications other than P1; the rest are counted in one digest
  `digest_min` (10) after the first of them.

On the whole nominal days ([`docs/kpi/alert-load-nominal.md`](docs/kpi/alert-load-nominal.md), no planner, so nothing
is suppressed as covered): SCN-01 has 3437 raw alerts (143 per controller-hour, 54 flood events) and 123 shown (**5.12
per hour, 0 floods**); SCN-22 has 3285 raw (137 per hour, 34 floods) and 107 shown (**4.46 per hour, 0 floods**). The raw
counts are higher than #163's because the twin changed since (freight now halts at stations). The window and rate limit
were set on these two days, so they meet the target by tuning; whether a controller accepts a 45-minute cluster is a
question for an SME. In the web queue the alerts are grouped with the same rule (`ui.alert_group_window_min` of the
export, default 45), a P1 stands alone, and the alerts a recommendation already covers are counted, not listed.
`python -m raildss_orchestrator alert-load` re-measures it.

## Audit and replay (issue #85)

`python -m raildss_orchestrator run --from-h 8 --to-h 9 --audit-dir audit` records the loop in an
append-only, hash-chained audit log (`raildss_audit`, one chain per section and day, the head anchored
daily): every alert and conflict, every planning cycle (`plan_run`: context, state hash and version, register,
network and rule-catalogue versions, seed, solver settings, all candidates with their G0-G3 results), every
option shown for a decision with its explanation text, every decision (accept, reject with a reason code, or
the declared evaluation policy, with the time to decision and the KPI delta), every control order and
acknowledgement, and every outcome. Controllers appear only as pseudonyms; `AuditLog.config_change` records
policy, rule-catalogue, threshold and user changes with before, after and approvers (FR-AUD-07).

- `python -m raildss_audit verify --dir audit` checks the chain (a changed, deleted, inserted or reordered
  record, or a truncated day, fails); `query` filters by kind, train, time window, controller, incident and
  recommendation; `export --out web/public/data/audit.json` feeds the web UI.
- `python -m raildss_orchestrator audit-replay --audit-dir audit --rec REC-0001` replays a recommendation
  from its record and compares the canonical JSON byte for byte: the greedy plan is recomputed, a CP-SAT plan
  is re-verified by the G3 sandbox replay (it is not solved again, G1 is carried from the record), and the
  recommended orders are derived again. `audit-replay --audit-dir audit --sample 20 [--seed N]` is the
  DSC-12 check: it replays a seeded sample of 20 recommendations of the chain (the recommendations of one
  planning cycle share one replay of the cycle) and exits 0 only if all 20 reproduce exactly (a chain with
  fewer than 20 recommendations replays them all and reports DSC-12 as not met).
- Web UI: `L` (or the Audit button) opens the audit and replay view: filterable log, a timeline scrubber that
  moves the chart to that time under the REPLAY banner, and each recommendation card as it was shown. The
  committed `web/public/data/audit.json` is a short demo run.

## Scenario library v0 (issues #21, #57)

`python -m raildss_twin scenario run [SCN-05 ...]` plays the scenarios of `scenarios/v0` in the twin and
checks each `gt.*` trace hash. All ten are executable: the disruption ones (SCN-02 late premium train,
SCN-03 speed restriction, SCN-05 and SCN-20 single-line working, SCN-06 loop out of use) run with the
disruption injector, which applies the scripted incident to the ground truth and announces it on
`ops.disruptions`; CI runs all ten. `python -m raildss_orchestrator scenarios --report
docs/kpi/scenarios-v0.md` reports each scenario's KPIs under BL-0 and, for the two line-block scenarios, the
decision loop against BL-0 under the same closure.

**Library v1** (issue #165): `python -m raildss_twin scenario check|index|run` now covers the v0 ten plus
the fourteen definitions in `scenarios/v1` (SCN-04, 07-11, 14, 15, 17-19, 21, 23, 24): 24 scenarios, indexed by
family in [`scenarios/v1/INDEX.md`](scenarios/v1/INDEX.md). **All 24 run in the twin and carry their `gt.*` hash**
(CI runs every one): the line-block, signal, loco, OHE and crew scenarios through the injector, SCN-11 by
inserting an unplanned special train (an extra plan with an entry time only, mail/express class), SCN-23 by
closing the exit of the boundary's station for a seeded window (a directive: a train whose last station is KTV
stands at the station before it until the window ends) and SCN-24 by sizing the PSA lines at the register's low
bound (loops 673 m, mains 678 m, `scenario.sensitivity_world`) on the day of SCN-16; SCN-01 and SCN-16 run under the
same sensitivity. `--library v0` keeps the v0 view.

## Licence

RailDSS code is licensed under the [Apache License 2.0](LICENSE). The KTV–PSA dataset under
`data/` is used as supplied by the project owner; see its provenance cards.
Third-party notices (OpenStreetMap, Copernicus DEM) are in [NOTICE](NOTICE); licence decisions
for third-party components are recorded in [docs/decisions/](docs/decisions/README.md).
