// The live demo's messages (issue #301), schema version 1 of `src/raildss_orchestrator/live.py` (#300).
// Times are seconds since the start of the day; distances km from KTV.

import type { Alert, ChartData, Disruption, Option, Point, Preview } from "../types";

export const SCHEMA = 1;

/** The reject reason codes of FR-HITL-05, in the order of the card's reasons (REASONS). */
export const REJECT_CODES = ["UNSAFE_LOCAL", "CREW_LOCO", "PRIORITY_INSTRUCTION", "DATA_WRONG", "OTHER"] as const;

export type InjectKind = "signal_failure" | "point_failure" | "tsr" | "late_train";

export interface InjectOptions {
  kinds: InjectKind[];
  defaults: { duration_min: number; speed_kmh: number; delay_min: number };
  blocks: { id: string; from: string; to: string; direction: string; lines: string[] }[];
  stations: { code: string; lines: number[] }[];
  trains: { id: string; name: string; entry_s: number }[];
}

export interface SessionInfo {
  day: string;
  from_s: number;
  to_s: number;
  tick_s: number;
  now_s: number;
  speed: number;
  paused: boolean;
  ended: boolean;
  planner: string;
  reject_reasons: string[];
  inject: InjectOptions;
}

/** The lifecycle side of an option: its recommendation, status, orders and follow-up. */
export interface OptionLive {
  rec_id: string;
  status: string; // PRESENTED | ORDER_ISSUED | ACKNOWLEDGED | EXECUTING | COMPLETED | DIVERGED | REJECTED | ...
  authored_by: string;
  valid_until_s: number;
  warn: string[];
  fail: string[];
  kpi_delta: Record<string, number>;
  orders: { order_id: string; text: string; status: string; reason_code: string | null }[];
  follow_up: string | null;
  holds: { run_id: string; station: string; until_s: number }[];
}

export interface CardLive {
  status: string; // open | order issued | acknowledged | executing | completed | diverged | rejected | superseded | expired
  created_s: number;
  cycle: number;
  kind: "decision" | "plan_window" | string;
  trains: string[];
  resource: string;
  conflict: { type?: number; priority?: string; time_s?: number; p_conflict?: number | null };
}

export type LiveOption = Option & { live: OptionLive };
export type LiveCard = Omit<Preview, "options"> & { options: LiveOption[]; live: CardLive };

export interface Hello {
  type: "hello";
  schema: number;
  session: SessionInfo;
  doc: ChartData & { live?: boolean };
}

export interface LiveEvent {
  time_s: number;
  kind: string;
  text: string;
}

export type Kpis = Record<string, number | null>;

export interface Tick {
  type: "tick";
  seq: number;
  now_s: number;
  speed: number;
  paused: boolean;
  paused_for?: string | null; // the card the clock paused for: a new decision waits for the controller
  waiting?: string[]; // every new decision's card not decided yet (the clock waits for each in turn)
  ended: boolean;
  points: Record<string, Point[]>;
  replace: Record<string, Point[]>;
  positions: Record<string, { km: number; status: string; station: string; block: string | null }>;
  alerts: Alert[];
  cards: LiveCard[];
  kpis: Kpis;
  disruptions: Disruption[];
  events: LiveEvent[];
  occupancy?: { resources: string[]; intervals: [number, number, number, number | null][] };
  cycle: { cycle: number; triggers: string[]; conflicts: number; released: number; wall_s: number } | null;
}

export interface Result {
  type: "result";
  action: string;
  ok: boolean;
  detail: string;
  [key: string]: unknown;
}

export interface ErrorMsg {
  type: "error";
  detail: string;
}

export type ServerMessage = Hello | Tick | Result | ErrorMsg;

export type Action =
  | { action: "accept"; rec_id: string; reason?: string }
  | { action: "reject"; rec_id?: string; card_id?: string; reason_code: string; note?: string }
  | { action: "modify"; rec_id: string; run_id: string; station: string; until_s: number }
  | {
      action: "inject";
      kind: InjectKind;
      block_id?: string;
      line_id?: string;
      station?: string;
      line_no?: number;
      run_id?: string;
      duration_min?: number;
      speed_kmh?: number;
      delay_min?: number;
      start_in_min?: number;
    }
  | { action: "pause" }
  | { action: "resume" }
  | { action: "speed"; speed: number };

/** The server's WebSocket for a page: `?live=ws://...`, else the page's own host (`serve --static`). */
export function liveUrl(search: string, location: { protocol: string; host: string }): string | null {
  const param = new URLSearchParams(search).get("live");
  if (param === null) return null;
  if (param && /^wss?:\/\//.test(param)) return param;
  return defaultLiveUrl(location);
}

export function defaultLiveUrl(location: { protocol: string; host: string }): string {
  return `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`;
}

/** Parse a frame; null for anything that is not a known message. */
export function parse(text: string): ServerMessage | null {
  try {
    const m = JSON.parse(text) as { type?: string };
    return m && (m.type === "hello" || m.type === "tick" || m.type === "result" || m.type === "error") ? (m as ServerMessage) : null;
  } catch {
    return null;
  }
}
