// The live mode's state (issue #301): the chart document kept current from the server's messages, so the
// static views (chart, mimic, queue, alerts, KPI strip, card) draw it unchanged.

import type { Window } from "../chart/geometry";
import type { ChartData, Preview, Train } from "../types";
import type { Kpis, LiveCard, LiveEvent, Result, ServerMessage, SessionInfo } from "./protocol";

export const LOG_KEPT = 40; // events listed in the live log

export interface LiveState {
  connected: boolean;
  session: SessionInfo | null;
  data: ChartData | null;
  now: number;
  speed: number;
  paused: boolean;
  pausedFor: string | null; // the card the clock paused for (live.demo.pause_on_new_decision)
  waiting: string[]; // the new decisions' cards not decided yet
  ended: boolean;
  seq: number;
  cards: LiveCard[];
  selected: string | null; // card id shown on the card panel; null: the newest open one
  kpis: Kpis;
  log: LiveEvent[];
  last: Result | null; // the last action's outcome
  error: string;
}

export const INITIAL: LiveState = {
  connected: false,
  session: null,
  data: null,
  now: 0,
  speed: 0,
  paused: false,
  pausedFor: null,
  waiting: [],
  ended: false,
  seq: 0,
  cards: [],
  selected: null,
  kpis: {},
  log: [],
  last: null,
  error: "",
};

export type LiveInput =
  | ServerMessage
  | { type: "open" }
  | { type: "closed"; reason: string }
  | { type: "select"; card: string | null };

export const EMPTY_PREVIEW: Preview = {
  id: "LIVE-NONE",
  demo: false,
  context: "No recommendation open: the DSS presents one when it plans for a conflict.",
  options: [],
  valid_until_s: 0,
};

const OPEN = "open";

/** The card the panel shows: the one selected while it is listed, else the one the clock waits for, else the
 * newest open card, else the newest. */
export function shownCard(cards: readonly LiveCard[], selected: string | null, pausedFor: string | null = null): LiveCard | null {
  for (const id of [selected, pausedFor]) {
    const c = id ? cards.find((x) => x.id === id) : undefined;
    if (c) return c;
  }
  return cards.find((c) => c.live.status === OPEN) ?? cards[0] ?? null;
}

/** A train's actual line with the new points appended (a new object only when it changes). */
function extend(t: Train, points: [number, number][] | undefined, replace: [number, number][] | undefined): Train {
  if (replace !== undefined) return { ...t, actual: replace, ...delays(t, replace) };
  if (!points || points.length === 0) return t;
  const actual = [...t.actual, ...points];
  return { ...t, actual, ...delays(t, actual) };
}

/** Entry and exit delay of a timetabled train against its booking, as the export computes them. */
function delays(t: Train, actual: [number, number][]): Pick<Train, "entry_delay_s" | "exit_delay_s"> {
  if (t.booked.length === 0 || actual.length === 0) return { entry_delay_s: null, exit_delay_s: null };
  return { entry_delay_s: actual[0][0] - t.booked[0][0], exit_delay_s: actual[actual.length - 1][0] - t.booked[t.booked.length - 1][0] };
}

function withCard(data: ChartData, cards: readonly LiveCard[], selected: string | null, pausedFor: string | null = null): ChartData {
  const card = shownCard(cards, selected, pausedFor);
  return { ...data, preview: (card as unknown as Preview) ?? EMPTY_PREVIEW };
}

export function reduce(state: LiveState, msg: LiveInput): LiveState {
  switch (msg.type) {
    case "open":
      return { ...state, connected: true, error: "" };
    case "closed":
      return { ...state, connected: false, error: msg.reason };
    case "select":
      return { ...state, selected: msg.card, data: state.data && withCard(state.data, state.cards, msg.card, state.pausedFor) };
    case "error":
      return { ...state, error: msg.detail };
    case "result":
      return {
        ...state,
        last: msg,
        log: [{ time_s: state.now, kind: msg.ok ? "result" : "refused", text: `${msg.action}: ${msg.detail}` }, ...state.log].slice(0, LOG_KEPT),
      };
    case "hello": {
      const doc = msg.doc;
      const cards = state.cards;
      return {
        ...state,
        connected: true,
        error: "",
        session: msg.session,
        now: msg.session.now_s,
        speed: msg.session.speed,
        paused: msg.session.paused,
        ended: msg.session.ended,
        data: withCard({ ...doc, preview: doc.preview?.options?.length ? doc.preview : EMPTY_PREVIEW }, cards, state.selected),
      };
    }
    case "tick": {
      if (msg.seq <= state.seq && state.data) return state; // a repeat (the state sent on connect)
      let data = state.data;
      if (data) {
        const trains = data.trains.map((t) => extend(t, msg.points[t.id] as [number, number][] | undefined, msg.replace[t.id] as [number, number][] | undefined));
        const mimic = data.mimic && msg.occupancy ? { ...data.mimic, occupancy: msg.occupancy } : data.mimic;
        data = withCard({ ...data, trains, alerts: msg.alerts, disruptions: msg.disruptions, mimic }, msg.cards, state.selected, msg.paused_for ?? null);
      }
      const log = msg.events.length ? [...[...msg.events].reverse(), ...state.log].slice(0, LOG_KEPT) : state.log;
      return {
        ...state,
        data,
        seq: msg.seq,
        now: msg.now_s,
        speed: msg.speed,
        paused: msg.paused,
        pausedFor: msg.paused_for ?? null,
        waiting: msg.waiting ?? [],
        ended: msg.ended,
        cards: msg.cards,
        kpis: msg.kpis,
        log,
      };
    }
  }
}

export const FOLLOW_AT = 0.75; // the chart slides on once now passes this share of its window
export const FOLLOW_TO = 0.35; // and puts now here

/** The chart window following the live clock: slid on (same span) once now leaves its first three quarters. */
export function followWindow(w: Window, now: number): Window {
  const span = w.end - w.start;
  if (now >= w.start && now <= w.start + FOLLOW_AT * span) return w;
  const start = now - FOLLOW_TO * span;
  return { start, end: start + span };
}

/** The cards waiting for the controller (open), newest first. */
export function openCards(cards: readonly LiveCard[]): LiveCard[] {
  return cards.filter((c) => c.live.status === OPEN);
}
