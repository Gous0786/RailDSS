// RailDSS web UI: global chrome, control chart, KPI strip, train queue, alerts and the recommendation card
// (FR-UI-01..03, FR-UI-07..10, FR-HITL-12/13).

import { Suspense, lazy, useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import { grafanaUrl, OSM_ATTRIBUTION, OSM_COPYRIGHT_URL } from "./aboutContent";
import type { PreviewMode } from "./chart/ControlChart";
import { type Window, defaultWindow, describe, hhmm, panWindow, zoomWindow } from "./chart/geometry";
import { AlertsPanel } from "./ops/AlertsPanel";
import { CardPanel, REASONS } from "./ops/CardPanel";
import { ModifyPanel, type ModifyDoc } from "./ops/ModifyPanel";
import type { AuditDoc } from "./audit/audit";
import type { EvalDoc } from "./evaluation/evaluation";
import { KpiStrip } from "./ops/KpiStrip";
import { QueuePanel } from "./ops/QueuePanel";
import { GROUP_WINDOW_S, acknowledge, alertGroups, coveredCount, openCounts } from "./ops/alerts";
import { acceptState, expiresIn } from "./ops/card";
import { optionForKey } from "./ops/contrast";
import { kpis } from "./ops/kpi";
import { defaultDay, hasWhatIf } from "./whatif/whatif";
import { HORIZON_S, NO_FILTER, type QueueFilter, type SortKey, filterRows, queueRows, sortRows } from "./ops/queue";
import type { Alert, ChartData, Priority } from "./types";
import { LiveClient } from "./live/client";
import { LiveModify } from "./live/LiveModify";
import { LivePanel } from "./live/LivePanel";
import { type Action, REJECT_CODES, defaultLiveUrl, liveUrl } from "./live/protocol";
import { INITIAL, followWindow, reduce } from "./live/reducer";

// The chart and the About page load as separate chunks (DR-0001 §3.3 condition 2; issue #89).
const ControlChart = lazy(() => import("./chart/ControlChart").then((m) => ({ default: m.ControlChart })));
const About = lazy(() => import("./About"));
const AuditView = lazy(() => import("./audit/AuditView").then((m) => ({ default: m.AuditView })));
const EvaluationView = lazy(() => import("./evaluation/EvaluationView").then((m) => ({ default: m.EvaluationView })));
const WhatIfView = lazy(() => import("./whatif/WhatIfView").then((m) => ({ default: m.WhatIfView })));
const Mimic = lazy(() => import("./mimic/Mimic").then((m) => ({ default: m.Mimic })));
const GRAFANA = grafanaUrl(import.meta.env as Record<string, string | undefined>);

type Mode = "REPLAY" | "SIM" | "SANDBOX" | "LIVE";
const LIVE_DAY = "Live"; // the Day picker's live source (issue #301)
const LIVE_URL = (import.meta.env.VITE_LIVE_URL as string | undefined) || null;
type Phase = "none" | "card" | "rejecting" | "done";

const SIM_SPEED = 60; // SIM ×60: one simulated minute per second
const NOON_S = 12 * 3600;
const SORTS: SortKey[] = ["eta", "delay", "class", "dir", "train"];

const SHORTCUTS: [string, string][] = [
  ["P", "open the recommendation card"],
  ["1 / 2 / 3", "select an option (or a reject reason)"],
  ["V", "preview: off → before → after"],
  ["Y", "why not: the re-solves of the other precedence (card open)"],
  ["A", "accept the selected option (after the most affected trains are shown)"],
  ["M", "modify (sandbox)"],
  ["R", "reject (then choose a reason 1-5)"],
  ["D", "recommendation details drawer"],
  ["J / K", "next / previous alert"],
  ["Enter", "focus the chart on the alert"],
  ["X", "acknowledge the alert (and its related alerts)"],
  ["S", "queue: cycle the sort column"],
  ["F", "queue: flagged trains only"],
  ["Esc", "close / cancel"],
  ["← / →", "pan 15 min (Shift: 1 h)"],
  ["+ / −", "zoom in / out"],
  ["N", "jump to now"],
  ["Space", "play / pause the replay (SIM ×60)"],
  ["L", "audit and replay: log, timeline scrubbing, recommendation cards as shown"],
  ["E", "management KPIs by arm and scenario (evaluation export; sample data until the runner writes one)"],
  ["W", "disruption and what-if view (scenario exports): incidents, variants on the chart, plan comparison"],
  ["G", "schematic mimic ↔ control chart (layout and occupancy at the time cursor)"],
  ["I", "about, attributions and licences"],
  ["?", "show / hide this help"],
];

function useIstClock(): string {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const id = setInterval(() => setNow(new Date()), 1000);
    return () => clearInterval(id);
  }, []);
  return now.toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false });
}

export default function App() {
  const [days, setDays] = useState<string[]>([]);
  const [wsUrl, setWsUrl] = useState<string | null>(() => liveUrl(window.location.search, window.location));
  const [day, setDay] = useState<string>(() => (wsUrl ? LIVE_DAY : ""));
  const [staticData, setData] = useState<ChartData | null>(null);
  const [error, setError] = useState<string>("");
  const [staticNow, setNow] = useState(NOON_S);
  const [live, dispatch] = useReducer(reduce, INITIAL);
  const client = useRef<LiveClient | null>(null);
  const liveOn = wsUrl !== null;
  const data = liveOn ? live.data : staticData;
  const now = liveOn ? live.now : staticNow;
  const send = useCallback((a: Action) => client.current?.send(a), []);
  const [view, setView] = useState<Window>(defaultWindow(NOON_S));
  const [playing, setPlaying] = useState(false);
  const [sandbox, setSandbox] = useState(false);
  const [modifyDoc, setModifyDoc] = useState<ModifyDoc | null>(null);
  const [modifyError, setModifyError] = useState("");
  const [phase, setPhase] = useState<Phase>("none");
  const [optionIdx, setOptionIdx] = useState(0);
  const [preview, setPreview] = useState<PreviewMode>("off");
  const [selected, setSelected] = useState<string | null>(null);
  const [help, setHelp] = useState(false);
  const [about, setAbout] = useState(false);
  const [audit, setAudit] = useState(false);
  const [mimic, setMimic] = useState(false);
  const [whatIf, setWhatIf] = useState(false);
  const [evaluation, setEvaluation] = useState(false);
  const [evalDoc, setEvalDoc] = useState<EvalDoc | null>(null);
  const [evalError, setEvalError] = useState("");
  const [variant, setVariant] = useState(-1); // what-if: index of the option drawn, -1 the baseline alone
  const [variantMode, setVariantMode] = useState<PreviewMode>("off");
  const [auditDoc, setAuditDoc] = useState<AuditDoc | null>(null);
  const [auditError, setAuditError] = useState("");
  const [drawer, setDrawer] = useState(false);
  const [whyNot, setWhyNot] = useState(false);
  const [log, setLog] = useState<string[]>([]);
  const [acked, setAcked] = useState<ReadonlySet<string>>(new Set());
  const [cursor, setCursor] = useState(0);
  const [minPriority, setMinPriority] = useState<Priority>("P2");
  const [sort, setSort] = useState<SortKey>("eta");
  const [desc, setDesc] = useState(false);
  const [filter, setFilter] = useState<QueueFilter>(NO_FILTER);
  const ist = useIstClock();

  useEffect(() => {
    fetch("data/index.json")
      .then((r) => r.json())
      .then((idx: { days: string[] }) => {
        setDays(idx.days);
        setDay((d) => d || defaultDay(idx.days));
      })
      .catch(() => {
        if (!liveOn) setError("No chart data. Run: uv run python -m raildss_twin chart --date 2025-08-20");
      });
  }, [liveOn]);

  useEffect(() => {
    if (!wsUrl) return;
    const c = new LiveClient(wsUrl, dispatch);
    client.current = c;
    c.connect();
    return () => {
      c.close();
      client.current = null;
    };
  }, [wsUrl]);

  useEffect(() => {
    if (liveOn && live.data) setView((w) => followWindow(w, live.now)); // the chart follows the live clock
  }, [liveOn, live.now, live.data !== null]);

  const pickDay = useCallback((d: string) => {
    setDay(d);
    if (d === LIVE_DAY) setWsUrl((u) => u ?? LIVE_URL ?? defaultLiveUrl(window.location));
    else setWsUrl(null);
  }, []);

  useEffect(() => {
    if (!day || day === LIVE_DAY) return;
    setData(null);
    setAcked(new Set());
    setWhatIf(false);
    setVariant(-1);
    setVariantMode("off");
    fetch(`data/${day}.json`)
      .then((r) => r.json())
      .then((d: ChartData) => setData(d))
      .catch(() => setError(`Could not load data/${day}.json`));
  }, [day]);

  useEffect(() => {
    if (!evaluation || evalDoc) return;
    fetch("data/evaluation.json")
      .then((r) => r.json())
      .then((d: EvalDoc) => setEvalDoc(d))
      .catch(() => setEvalError("No evaluation export. See docs/kpi/evaluation-export.md (web/public/data/evaluation.json)."));
  }, [evaluation, evalDoc]);

  useEffect(() => {
    if (!sandbox || !day || modifyDoc?.day === day) return;
    fetch(`data/modify-${day}.json`)
      .then((r) => r.json())
      .then((d: ModifyDoc) => setModifyDoc(d))
      .catch(() => setModifyError(`No modification checks for ${day}. Run: uv run python -m raildss_orchestrator modify-check --date ${day}`));
  }, [sandbox, day, modifyDoc]);

  useEffect(() => {
    if (!audit || auditDoc) return;
    fetch("data/audit.json")
      .then((r) => r.json())
      .then((d: AuditDoc) => setAuditDoc(d))
      .catch(() => setAuditError("No audit log. Run: uv run python -m raildss_orchestrator run --from-h 8 --to-h 9 --audit-dir audit, then raildss_audit export --dir audit --out web/public/data/audit.json"));
  }, [audit, auditDoc]);

  useEffect(() => {
    if (!playing) return;
    const id = setInterval(() => setNow((t) => t + SIM_SPEED / 4), 250);
    return () => clearInterval(id);
  }, [playing]);

  const option = data && phase !== "none" ? (data.preview.options[optionIdx] ?? null) : null;
  // the what-if view draws its variant on the chart; otherwise the recommendation card does
  const chartOption = whatIf ? (data?.preview.options[variant] ?? null) : option;
  const chartMode: PreviewMode = whatIf ? (variant >= 0 ? variantMode : "off") : preview;
  const mode: Mode = liveOn ? "LIVE" : sandbox || whatIf ? "SANDBOX" : playing ? "SIM" : "REPLAY";
  const note = useCallback((text: string) => setLog((l) => [`${hhmm(now)}  ${text}`, ...l].slice(0, 6)), [now]);

  const groups = useMemo(
    () =>
      data
        ? alertGroups(
            data.alerts.filter((a) => a.time_s <= now),
            minPriority,
            acked,
            (data.ui.alert_group_window_min ?? GROUP_WINDOW_S / 60) * 60,
          )
        : [],
    [data, now, minPriority, acked],
  );
  const coveredAlerts = useMemo(
    () => (data ? coveredCount(data.alerts.filter((a) => a.time_s <= now), minPriority) : 0),
    [data, now, minPriority],
  );
  const counts = useMemo(() => (data ? openCounts(data.alerts, now, acked) : { P1: 0, P2: 0, P3: 0, P4: 0 }), [data, now, acked]);
  const allRows = useMemo(() => (data ? queueRows(data, now, HORIZON_S, acked) : []), [data, now, acked]);
  const rows = useMemo(() => filterRows(sortRows(allRows, sort, desc), filter), [allRows, sort, desc, filter]);
  const expired = data ? expiresIn(data.preview.valid_until_s, now) === 0 : false;
  const pending = phase === "none" || phase === "card" || phase === "rejecting" ? (expired ? 0 : 1) : 0;
  const strip = useMemo(() => (data ? kpis(data, now, pending) : []), [data, now, pending]);
  const classes = useMemo(() => [...new Set((data?.trains ?? []).map((t) => t.class))], [data]);
  const replayRange = useMemo<[number, number]>(() => {
    if (!data) return [0, 0];
    let start = Infinity;
    let end = -Infinity;
    const include = (time: number) => {
      start = Math.min(start, time);
      end = Math.max(end, time);
    };
    for (const train of data.trains) {
      for (const [time] of train.actual) include(time);
      for (const [time] of train.booked) include(time);
    }
    for (const alert of data.alerts) include(alert.time_s);
    for (const disruption of data.disruptions ?? []) {
      include(disruption.start_s);
      include(disruption.end_s);
    }
    include(data.preview.valid_until_s);
    return Number.isFinite(start) ? [start, end] : [0, 0];
  }, [data]);
  const day_counts = useMemo(() => {
    if (!data) return { pax: 0, frt: 0 };
    return {
      pax: data.trains.filter((t) => t.kind === "passenger").length,
      frt: data.trains.filter((t) => t.kind === "freight").length,
    };
  }, [data]);

  const closeCard = useCallback(() => {
    setPhase("none");
    setPreview("off");
    setDrawer(false);
    setWhyNot(false);
  }, []);

  const focusAlert = useCallback((a: Alert) => {
    setSelected(a.trains[0] ?? null);
    setView(defaultWindow(a.time_s));
  }, []);

  const clickSort = useCallback(
    (k: SortKey) => {
      if (k === sort) setDesc((d) => !d);
      else {
        setSort(k);
        setDesc(false);
      }
    },
    [sort],
  );

  const onKey = useCallback(
    (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement)?.tagName;
      if (!data || tag === "SELECT" || tag === "INPUT" || tag === "TEXTAREA") {
        if (e.key === "Escape" && (e.target as HTMLElement)?.blur) (e.target as HTMLElement).blur();
        return;
      }
      const k = e.key;
      const opts = data.preview.options;
      if (phase === "rejecting" && /^[1-5]$/.test(k)) {
        if (liveOn) {
          dispatch({ type: "select", card: data.preview.id });
          const code = REJECT_CODES[Number(k) - 1];
          send({ action: "reject", card_id: data.preview.id, reason_code: code, note: code === "OTHER" ? "other (live demo)" : undefined });
        }
        note(`Rejected ${data.preview.id} – reason: ${REASONS[Number(k) - 1]}`);
        setPhase("done");
        setPreview("off");
        return;
      }
      if (k === "Escape") {
        if (evaluation) setEvaluation(false);
        else if (whatIf) setWhatIf(false);
        else if (audit) setAudit(false);
        else if (about) setAbout(false);
        else if (help) setHelp(false);
        else if (drawer) setDrawer(false);
        else if (sandbox) setSandbox(false);
        else closeCard();
        return;
      }
      if (k === "?") return setHelp((h) => !h);
      if (k === "l" || k === "L") return setAudit((a) => !a);
      if (k === "e" || k === "E") return setEvaluation((v) => !v);
      if ((k === "w" || k === "W") && hasWhatIf(data)) return setWhatIf((v) => !v);
      if (k === "g" || k === "G") return setMimic((v) => !v);
      if (k === "i" || k === "I") return setAbout((a) => !a);
      if (k === "p" || k === "P") {
        if (liveOn) {
          // the card the clock waits for once the one shown is decided; else keep the one shown
          const next = live.pausedFor && data.preview.live?.status !== "open" ? live.pausedFor : data.preview.id;
          if (next !== "LIVE-NONE") dispatch({ type: "select", card: next });
          setOptionIdx(0);
        }
        setPhase("card");
        setPreview("after");
        return;
      }
      const picked = optionForKey(k, phase === "card", opts.length);
      if (picked !== null) {
        setOptionIdx(picked);
        return;
      }
      if ((k === "y" || k === "Y") && phase !== "none") return setWhyNot((v) => !v);
      if ((k === "v" || k === "V") && phase !== "none") {
        setPreview((m) => (m === "off" ? "before" : m === "before" ? "after" : "off"));
        return;
      }
      if ((k === "d" || k === "D") && phase !== "none") return setDrawer((d) => !d);
      if (phase === "card" && (k === "a" || k === "A")) {
        const ok = acceptState(opts[optionIdx], true, expired);
        if (!ok.enabled) return note(`Accept is disabled: ${ok.reason}`);
        const st = opts[optionIdx].live?.status;
        if (liveOn && st !== "PRESENTED") return note(`Accept is disabled: the option is ${st ?? "not live"}`);
        if (liveOn) {
          dispatch({ type: "select", card: data.preview.id }); // the card stays to show the outcome
          send({ action: "accept", rec_id: opts[optionIdx].id });
        }
        note(`Accepted ${data.preview.id} option ${opts[optionIdx].id}: ${opts[optionIdx].orders.join("; ")}${liveOn ? " (orders sent)" : " (demo, no orders sent)"}`);
        setPhase("done");
        setPreview("off");
        return;
      }
      if (phase === "card" && (k === "m" || k === "M")) {
        setSandbox(true);
        note(`Modify ${data.preview.id} option ${opts[optionIdx].id}: sandbox opened with the optimiser's modification checks (FR-OPT-16)`);
        return;
      }
      if (phase === "card" && (k === "r" || k === "R")) {
        setPhase("rejecting");
        return;
      }
      if (k === "j" || k === "J") return setCursor((c) => Math.min(Math.max(groups.length - 1, 0), c + 1));
      if (k === "k" || k === "K") return setCursor((c) => Math.max(0, c - 1));
      if (k === "x" || k === "X") {
        const g = groups[cursor];
        if (g) {
          setAcked((a) => acknowledge(a, g));
          note(`Acknowledged ${g.parent.id}${g.children.length ? ` and ${g.children.length} related` : ""}`);
        }
        return;
      }
      if (k === "Enter") {
        const g = groups[cursor];
        if (g) focusAlert(g.parent);
        return;
      }
      if (k === "s" || k === "S") {
        setSort((s) => SORTS[(SORTS.indexOf(s) + 1) % SORTS.length]);
        setDesc(false);
        return;
      }
      if (k === "f" || k === "F") return setFilter((f) => ({ ...f, flaggedOnly: !f.flaggedOnly }));
      if (k === "ArrowLeft" || k === "ArrowRight") {
        const step = (e.shiftKey ? 3600 : 900) * (k === "ArrowLeft" ? -1 : 1);
        setView((w) => panWindow(w, step));
        return;
      }
      if (k === "+" || k === "=") return setView((w) => zoomWindow(w, 1 / 1.5, (w.start + w.end) / 2));
      if (k === "-" || k === "_") return setView((w) => zoomWindow(w, 1.5, (w.start + w.end) / 2));
      if (k === "n" || k === "N") return setView(defaultWindow(now));
      if (k === " ") {
        e.preventDefault();
        if (liveOn) send({ action: live.paused ? "resume" : "pause" });
        else setPlaying((p) => !p);
      }
    },
    [data, phase, help, about, audit, whatIf, evaluation, drawer, sandbox, optionIdx, now, expired, groups, cursor, note, closeCard, focusAlert, liveOn, live.paused, live.pausedFor, send],
  );

  useEffect(() => {
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onKey]);

  return (
    <div className={`app mode-${mode.toLowerCase()}`}>
      <header className="chrome">
        <span className={`banner banner-${mode.toLowerCase()}`} title="Mode (FR-UI-01)">
          {mode === "LIVE"
            ? `● LIVE ×${live.speed}${live.pausedFor ? ` · paused for ${live.pausedFor}` : live.paused ? " (paused)" : ""}`
            : mode === "REPLAY"
              ? "⏵ REPLAY"
              : mode === "SIM"
                ? `⏩ SIM ×${SIM_SPEED}`
                : "✎ SANDBOX"}
        </span>
        <span>
          IST <b>{ist}</b>
        </span>
        <span>
          sim <b>{hhmm(now)}</b> {day}
        </span>
        <span className="fresh" title="Data freshness">
          ● twin ground truth
        </span>
        <span className={`alerts ${counts.P1 > 0 ? "p1" : ""}`} title="Open alerts P1/P2/P3">
          P1 {counts.P1} · P2 {counts.P2} · P3 {counts.P3}
        </span>
        <span className="grow" />
        <span>KTV–PSA · controller (demo)</span>
        <select value={day} onChange={(e) => pickDay(e.target.value)} aria-label="Day">
          {days.map((d) => (
            <option key={d}>{d}</option>
          ))}
          <option value={LIVE_DAY}>Live (twin + DSS)</option>
        </select>
        {GRAFANA && (
          <a href={GRAFANA} target="_blank" rel="noreferrer" title="System health and analyst time series (Grafana)">
            Health ↗
          </a>
        )}
        <button onClick={() => setMimic((v) => !v)} aria-label="Schematic mimic" aria-pressed={mimic}>
          {mimic ? "Chart" : "Mimic"}
        </button>
        <button onClick={() => setEvaluation((v) => !v)} aria-label="Management KPIs" aria-pressed={evaluation}>
          Management
        </button>
        {hasWhatIf(data) && (
          <button onClick={() => setWhatIf((v) => !v)} aria-label="Disruption and what-if" aria-pressed={whatIf}>
            What-if
          </button>
        )}
        <button onClick={() => setAudit((a) => !a)} aria-label="Audit and replay">
          Audit
        </button>
        <button onClick={() => setAbout((a) => !a)} aria-label="About and attributions">
          About
        </button>
        <button onClick={() => setHelp((h) => !h)} aria-label="Keyboard shortcuts">
          ?
        </button>
      </header>

      {data && <KpiStrip items={strip} />}

      <main className="body">
        {error && <div className="error">{error}</div>}
        {!data && !error && <div className="loading">{liveOn ? `Connecting to the live demo at ${wsUrl}… ${live.error}` : `Loading ${day}…`}</div>}
        {data && (
          <div className="main">
            <div className="chart-wrap">
              {mimic && (
                <Suspense fallback={<div className="loading">Loading mimic…</div>}>
                  <Mimic data={data} now={now} />
                </Suspense>
              )}
              <Suspense fallback={<div className="loading">Loading chart…</div>}>
                {!mimic && <ControlChart
                  data={data}
                  window={view}
                  now={now}
                  option={chartOption}
                  mode={chartMode}
                  selected={selected}
                  onWindow={setView}
                  onSelect={setSelected}
                />}
              </Suspense>
              <a className="map-attribution" href={OSM_COPYRIGHT_URL} target="_blank" rel="noreferrer">
                {OSM_ATTRIBUTION}
              </a>
            </div>
            <QueuePanel
              rows={rows}
              total={allRows.length}
              sort={sort}
              desc={desc}
              filter={filter}
              classes={classes}
              selected={selected}
              onSort={clickSort}
              onFilter={setFilter}
              onSelect={(id) => {
                setSelected(id);
                const t = data.trains.find((x) => x.id === id);
                if (t && t.actual.length > 0) setView(defaultWindow(Math.max(t.actual[0][0], now)));
              }}
            />
          </div>
        )}
        {data && (
          <aside className="side">
            <AlertsPanel
              groups={groups}
              covered={coveredAlerts}
              now={now}
              acked={acked}
              cursor={cursor}
              minPriority={minPriority}
              onMinPriority={setMinPriority}
              onFocus={focusAlert}
              onAck={(g) => setAcked((a) => acknowledge(a, g))}
              onCursor={setCursor}
            />
            {data.preview.options.length > 0 ? (
              <CardPanel
                data={data}
                option={option}
                optionIdx={optionIdx}
                phase={phase}
                now={now}
                preview={preview}
                drawer={drawer}
                whyNot={whyNot}
                onKey={(key) => window.dispatchEvent(new KeyboardEvent("keydown", { key }))}
              />
            ) : (
              <section className="card closed" aria-label="Recommendation card">
                <h3>Recommendation</h3>
                <p className="muted">{data.preview.context}</p>
              </section>
            )}
            {liveOn && (
              <LivePanel
                state={live}
                url={wsUrl ?? ""}
                send={send}
                onCard={(id) => {
                  dispatch({ type: "select", card: id });
                  setOptionIdx(0);
                  setPhase("card");
                  setPreview("after");
                }}
              />
            )}
            {sandbox && liveOn && <LiveModify option={option} now={now} send={send} onClose={() => setSandbox(false)} />}
            {sandbox && !liveOn && <ModifyPanel doc={modifyDoc} error={modifyError} />}
            <section>
              <h3>Day</h3>
              <p>
                {data.trains.length} trains ({day_counts.pax} passenger, {day_counts.frt} freight) · {data.stations.length}{" "}
                stations · network {data.network_version}
              </p>
              <p className="muted">
                Solid: twin (actual) · faint: WTT · dashed cyan: proposed. Twin run {data.completed ? "complete" : "incomplete"}.
                Alerts are what the twin observed (ground truth), not DSS output.
              </p>
              {selected && <p className="sel">Selected: {describe(data.trains.find((t) => t.id === selected)!)}</p>}
            </section>
            <section>
              <h3>Decision log</h3>
              {log.length === 0 ? <p className="muted">No decisions yet.</p> : log.map((l) => <p key={l}>{l}</p>)}
            </section>
          </aside>
        )}
        {evaluation && (
          <Suspense fallback={null}>
            <EvaluationView doc={evalDoc} error={evalError} onClose={() => setEvaluation(false)} />
          </Suspense>
        )}
        {whatIf && data && (
          <Suspense fallback={null}>
            <WhatIfView
              data={data}
              variant={variant}
              onVariant={(i) => {
                setVariant(i);
                setVariantMode(i >= 0 ? "after" : "off");
              }}
              mode={variant >= 0 ? variantMode : "off"}
              onMode={setVariantMode}
              now={now}
              onClose={() => setWhatIf(false)}
            />
          </Suspense>
        )}
        {audit && (
          <Suspense fallback={null}>
            <AuditView
              doc={auditDoc}
              error={auditError}
              now={now}
              replayRange={replayRange}
              onScrub={(t) => {
                setNow(t);
                setView(defaultWindow(t));
              }}
              onClose={() => setAudit(false)}
            />
          </Suspense>
        )}
        {about && (
          <Suspense fallback={null}>
            <About grafana={GRAFANA} onClose={() => setAbout(false)} />
          </Suspense>
        )}
        {help && (
          <div className="help" role="dialog" aria-label="Keyboard shortcuts">
            <h3>Keyboard shortcuts</h3>
            <table>
              <tbody>
                {SHORTCUTS.map(([k, d]) => (
                  <tr key={k}>
                    <td>
                      <kbd>{k}</kbd>
                    </td>
                    <td>{d}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <p className="muted">Mouse: wheel zooms, drag pans, click selects a train.</p>
          </div>
        )}
      </main>
    </div>
  );
}
