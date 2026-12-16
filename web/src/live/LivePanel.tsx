// Live demo controls (issue #301): the clock, the disruption injector, the cards and what happened.

import { useMemo, useState } from "react";
import { hhmm } from "../chart/geometry";
import type { Action, InjectKind, LiveCard } from "./protocol";
import type { LiveState } from "./reducer";

export const SPEEDS = [15, 30, 60, 120, 300];

const KIND_LABELS: Record<InjectKind, string> = {
  signal_failure: "Signal failure (block section)",
  tsr: "Speed restriction (TSR, block section)",
  point_failure: "Point failure (station line out of use)",
  late_train: "Late train (not entered yet)",
};

const STATUS_CLASS: Record<string, string> = {
  open: "st-open",
  "order issued": "st-issued",
  acknowledged: "st-issued",
  executing: "st-exec",
  completed: "st-done",
  diverged: "st-bad",
  rejected: "st-bad",
  superseded: "st-old",
  expired: "st-old",
};

interface Props {
  state: LiveState;
  url: string;
  send: (a: Action) => void;
  onCard: (id: string) => void;
}

/** The inject form's action, or the reason it cannot be sent yet. */
export function injectAction(
  kind: InjectKind,
  f: { block: string; line: string; station: string; lineNo: string; train: string; duration: string; speed: string; delay: string },
): Action | string {
  const num = (s: string) => (s.trim() === "" ? undefined : Number(s));
  if (kind === "late_train") {
    if (!f.train) return "choose a train";
    return { action: "inject", kind, run_id: f.train, delay_min: num(f.delay) };
  }
  if (kind === "point_failure") {
    if (!f.station || !f.lineNo) return "choose a station line";
    return { action: "inject", kind, station: f.station, line_no: Number(f.lineNo), duration_min: num(f.duration) };
  }
  if (!f.block) return "choose a block section";
  return {
    action: "inject",
    kind,
    block_id: f.block,
    line_id: f.line || undefined,
    duration_min: num(f.duration),
    ...(kind === "tsr" ? { speed_kmh: num(f.speed) } : {}),
  };
}

function CardRow({ c, shown, onCard }: { c: LiveCard; shown: boolean; onCard: (id: string) => void }) {
  const p = c.live.conflict.p_conflict;
  return (
    <li className={`live-card ${shown ? "chosen" : ""}`}>
      <button onClick={() => onCard(c.id)} title={c.context}>
        <span className={`st ${STATUS_CLASS[c.live.status] ?? ""}`}>{c.live.status}</span> {c.id} · {hhmm(c.live.created_s)} ·{" "}
        {c.live.kind === "plan_window" ? "plan window" : `${c.live.trains.join(" / ")} at ${c.live.resource}`}
        {p !== undefined && p !== null && <span className="muted"> · P {Math.round(p * 100)} %</span>}
        <span className="muted"> · {c.options.length} option{c.options.length === 1 ? "" : "s"}</span>
      </button>
    </li>
  );
}

export function LivePanel({ state, url, send, onCard }: Props) {
  const inj = state.session?.inject;
  const [kind, setKind] = useState<InjectKind>("signal_failure");
  const [form, setForm] = useState({ block: "", line: "", station: "", lineNo: "", train: "", duration: "", speed: "", delay: "" });
  const [msg, setMsg] = useState("");
  const [injecting, setInjecting] = useState(false);
  const set = (k: keyof typeof form) => (e: { target: { value: string } }) => setForm((f) => ({ ...f, [k]: e.target.value }));
  const block = inj?.blocks.find((b) => b.id === form.block);
  const station = inj?.stations.find((s) => s.code === form.station);
  const pending = useMemo(() => (inj?.trains ?? []).filter((t) => t.entry_s > state.now), [inj, state.now]);
  const shown = state.data?.preview.id;
  const k = state.kpis;

  const inject = () => {
    const a = injectAction(kind, form);
    if (typeof a === "string") return setMsg(a);
    setMsg("");
    send(a);
  };

  return (
    <section className="live" aria-label="Live demo">
      <h3>
        Live{" "}
        <span className={state.connected ? "pass" : "fail"} title={url}>
          ● {state.connected ? "connected" : "disconnected"}
        </span>
      </h3>
      {state.error && <p className="error-line">{state.error}</p>}
      {state.pausedFor && (
        <p className="live-wait">
          ⏸ The clock waits for you: {state.pausedFor} is a new recommendation
          {state.waiting.length > 1 ? ` (${state.waiting.length} waiting)` : ""}. Open it (click it below or press <kbd>P</kbd>), then accept (
          <kbd>A</kbd>) or reject (<kbd>R</kbd>); the clock runs on once none is left. <b>Start</b> runs it on now.
        </p>
      )}
      <p className="live-clock">
        <button onClick={() => send({ action: state.paused ? "resume" : "pause" })} disabled={!state.connected}>
          {state.paused ? "▶ Start" : "⏸ Pause"}
        </button>{" "}
        <label>
          speed ×
          <select value={SPEEDS.includes(state.speed) ? state.speed : ""} onChange={(e) => send({ action: "speed", speed: Number(e.target.value) })} aria-label="Speed" disabled={!state.connected}>
            {!SPEEDS.includes(state.speed) && <option value="">{state.speed}</option>}
            {SPEEDS.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </label>{" "}
        <span className="muted">
          sim {hhmm(state.now)}
          {state.ended ? " · session ended" : ""} · planner {state.session?.planner ?? "-"}
        </span>
      </p>
      <p className="muted">
        {k.trains_running ?? 0} trains running · mean delay {k.mean_delay_min ?? 0} min · {k.conflicts ?? 0} conflicts predicted · {k.cards_open ?? 0} cards open ·{" "}
        {k.orders_issued ?? 0} orders ({k.orders_acknowledged ?? 0} acknowledged) · {k.accepted ?? 0} accepted, {k.rejected ?? 0} rejected · {k.completed ?? 0} completed, {k.diverged ?? 0} diverged
        {k.last_cycle_wall_s !== undefined && k.last_cycle_wall_s !== null ? ` · last plan ${k.last_cycle_wall_s} s` : ""}
      </p>

      <button className="inject-toggle" onClick={() => setInjecting((v) => !v)} aria-expanded={injecting}>
        {injecting ? "▾" : "▸"} Inject disruption
      </button>
      {injecting && (
        <div className="inject">
          <p>
            <select value={kind} onChange={(e) => setKind(e.target.value as InjectKind)} aria-label="Disruption kind">
              {(inj?.kinds ?? []).map((x) => (
                <option key={x} value={x}>
                  {KIND_LABELS[x] ?? x}
                </option>
              ))}
            </select>
          </p>
          {(kind === "signal_failure" || kind === "tsr") && (
            <p>
              <select value={form.block} onChange={set("block")} aria-label="Block section">
                <option value="">block section…</option>
                {(inj?.blocks ?? []).map((b) => (
                  <option key={b.id} value={b.id}>
                    {b.id} ({b.direction})
                  </option>
                ))}
              </select>{" "}
              <select value={form.line} onChange={set("line")} aria-label="Line">
                <option value="">all lines</option>
                {(block?.lines ?? []).map((l) => (
                  <option key={l}>{l}</option>
                ))}
              </select>
              {kind === "tsr" && (
                <input value={form.speed} onChange={set("speed")} placeholder={`${inj?.defaults.speed_kmh ?? ""} km/h`} size={6} aria-label="TSR speed" />
              )}
            </p>
          )}
          {kind === "point_failure" && (
            <p>
              <select value={form.station} onChange={set("station")} aria-label="Station">
                <option value="">station…</option>
                {(inj?.stations ?? []).map((s) => (
                  <option key={s.code}>{s.code}</option>
                ))}
              </select>{" "}
              <select value={form.lineNo} onChange={set("lineNo")} aria-label="Station line">
                <option value="">line…</option>
                {(station?.lines ?? []).map((l) => (
                  <option key={l} value={l}>
                    line {l}
                  </option>
                ))}
              </select>
            </p>
          )}
          {kind === "late_train" ? (
            <p>
              <select value={form.train} onChange={set("train")} aria-label="Train">
                <option value="">train…</option>
                {pending.map((t) => (
                  <option key={t.id} value={t.id}>
                    {t.id} (enters {hhmm(t.entry_s)})
                  </option>
                ))}
              </select>{" "}
              <input value={form.delay} onChange={set("delay")} placeholder={`${inj?.defaults.delay_min ?? ""} min late`} size={8} aria-label="Delay" />
            </p>
          ) : (
            <p>
              <input value={form.duration} onChange={set("duration")} placeholder={`${inj?.defaults.duration_min ?? ""} min`} size={8} aria-label="Duration" />
            </p>
          )}
          <p>
            <button onClick={inject} disabled={!state.connected}>
              Inject
            </button>{" "}
            {msg && <span className="muted">{msg}</span>}
          </p>
        </div>
      )}

      <h4>Cards</h4>
      {state.cards.length === 0 ? (
        <p className="muted">No card yet: the DSS presents one when it plans for a predicted conflict.</p>
      ) : (
        <ul className="live-cards">
          {state.cards.map((c) => (
            <CardRow key={c.id} c={c} shown={c.id === shown} onCard={onCard} />
          ))}
        </ul>
      )}
      <h4>What happened</h4>
      {state.log.length === 0 ? (
        <p className="muted">Nothing yet.</p>
      ) : (
        <ul className="live-log">
          {state.log.slice(0, 12).map((e, i) => (
            <li key={`${state.seq}-${i}`} className={`ev-${e.kind}`}>
              {hhmm(e.time_s)} {e.text}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
