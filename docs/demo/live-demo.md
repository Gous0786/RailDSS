# Live interactive demo (issues #300, #301)

The live demo runs the twin, the DSS chain and the rolling decision loop in one process and serves them over a
WebSocket. Trains move on an accelerated clock, the DSS raises alerts and presents recommendation cards as it
plans, and the controller's accept, reject and modify go through the HITL lifecycle and executor into the
twin: an accepted hold is acknowledged by the station master and the train waits. Disruptions injected from
the UI go through the twin's injector, and the DSS re-plans for them. No Kafka is needed.

## Run it

```sh
uv run python -m raildss_orchestrator serve --day 2025-08-20 --from 08:00 --hours 4 --speed 60
```

- `--speed`: simulated seconds per wall second (60: one simulated minute a second). A planning cycle takes a
  few seconds of wall time, so the clock waits for it; the speed control in the UI goes up to
  `live.demo.max_speed`.
- `--planner cpsat --time-limit-s 5`: CP-SAT as the primary planner on a short budget (greedy is the default,
  so a 2-core machine keeps up).
- `--static web/dist`: also serve the built web UI on the same port (`npm --prefix web run build`), so one
  forwarded port is enough. `--host 0.0.0.0` to serve beyond the machine.
- `--audit-dir audit`: record the tamper-evident audit trail as the headless runs do.

Check a running server with a scripted session (it waits for a card, accepts its first option and waits for
the station master's acknowledgement):

```sh
uv run python -m raildss_orchestrator live-check ws://127.0.0.1:8765/ws --accept
curl -s http://127.0.0.1:8765/state | head -c 400
```

## What it shows and does

- **Train positions**: the twin's ground truth, one line point per state period, sent as the clock moves.
- **Alerts**: what the alert manager shows the controller (DS-5 conflicts, grouped and rate-limited, with the
  Monte Carlo P(conflict)), and the executor's alerts (a declined order).
- **Cards**: one per decision and planning cycle, in the export's `preview` shape. Each option carries its
  lifecycle status (PRESENTED, ORDER_ISSUED, ACKNOWLEDGED, EXECUTING, COMPLETED or DIVERGED, REJECTED,
  SUPERSEDED, EXPIRED), its orders and how they were followed up.
- **Accept**: the pre-execution check (G0 against the state at accept time; the option's G1-G3 verdicts come
  from the cycle that released it, at most a re-plan interval old), the control orders, the station masters'
  acknowledgement (`hitl.sm_ack_latency_s`), and the twin re-run under the orders in force.
- **Reject**: with a reason code (FR-HITL-05).
- **Modify**: hold one train of an option until another time. The change is checked by the optimiser
  (FR-OPT-16, CP-SAT with named assumptions) and, when it is not infeasible, presented as the controller's
  option of the same decision, which supersedes the original; the controller then accepts it.
- **Inject a disruption**: a signal failure or a TSR on a block section, a point failure (a station line out of
  use), or a late train (one that has not entered yet). The incident starts now (or `start_in_min` later),
  lasts `live.demo.inject_duration_min` unless given, and is announced to the plans at once.
- **Pause, resume, speed**.

The demo's settings are `live.demo` in the parameter register: the clock step, the replan throttle (a trigger
re-plans no sooner than `replan_min_interval_min` after the last plan, so a small machine keeps up), and the
register overrides that trim the cycle's extras (one 'why not' re-solve per cycle, fewer Monte Carlo G3
replays). Evaluation runs never read them.

## Messages

The schema (version 1) is in the docstring of `src/raildss_orchestrator/live.py`: `hello` (the session and a
chart document), `tick` (new points, positions, alerts, cards, KPIs, disruptions, events), `result` (the outcome
of an action) and `error`; the client sends `{"action": ...}`.
