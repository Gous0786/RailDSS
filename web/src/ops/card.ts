// Recommendation card (FR-UI-09, FR-HITL-12, FR-HITL-13, OD-04): what the card shows and when Accept is enabled.

import type { OrderGroup, Option, PlanOrder, Robustness } from "../types";

export const TOP_AFFECTED = 3; // FR-HITL-13

/** The three most affected trains (weighted), shown before Accept is enabled. */
export function topAffected(option: Option) {
  return [...option.impacts].sort((a, b) => b.weight * Math.abs(b.delta_s) - a.weight * Math.abs(a.delta_s)).slice(0, TOP_AFFECTED);
}

/**
 * Accept is enabled once the card shows the most affected trains (information placement, no artificial
 * delay) and the option passed the verifier. A failed option can be modified or rejected, never accepted.
 */
export function acceptState(option: Option, cardShown: boolean, expired = false): { enabled: boolean; reason: string } {
  if (!cardShown) return { enabled: false, reason: "open the card first" };
  if (expired) return { enabled: false, reason: "the recommendation has expired" };
  if (option.verification.status !== "PASS") return { enabled: false, reason: "the verifier did not pass this option" };
  if (topAffected(option).length === 0 && option.impacts.length > 0) return { enabled: false, reason: "no affected trains to show" };
  return { enabled: true, reason: "" };
}

/** Seconds left before the card expires (never negative). */
export function expiresIn(validUntilS: number, now: number): number {
  return Math.max(0, validUntilS - now);
}

/** `mm:ss` countdown, or `h:mm:ss` beyond an hour. */
export function countdown(seconds: number): string {
  const s = Math.round(seconds);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const pad = (n: number) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(s % 60)}` : `${pad(m)}:${pad(s % 60)}`;
}

/** The class weights an explanation lists, only the classes of the affected trains first (OD-04). */
export function weightsUsed(option: Option, all: Record<string, number>): [string, number][] {
  const used = new Set(option.impacts.map((i) => i.class));
  return Object.entries(all).sort((a, b) => Number(used.has(b[0])) - Number(used.has(a[0])) || b[1] - a[1]);
}

export const C2 = "C2_freight_detention_h";

/** The option's change in freight detention (C2, h) against the baseline, beside the weighted delay (#223);
 * null when the option does not carry the KPIs. */
export function detentionDeltaH(option: Option): number | null {
  const k = option.kpis;
  if (!k || k.variant[C2] === undefined || k.baseline[C2] === undefined) return null;
  return k.variant[C2] - k.baseline[C2];
}

/** Signed hours, e.g. `+2.5 h`. */
export function signedH(hours: number): string {
  return `${hours >= 0 ? "+" : "−"}${Math.abs(hours).toFixed(1)} h`;
}

/** The order phrases the exporter writes (`PlanAction.phrase`), for an export that predates `order_groups`. */
const PHRASES: [PlanOrder["kind"], RegExp, string[]][] = [
  ["hold_until", /^SM\/([^:\s]+): hold (.+?) until (\d\d:\d\d)$/, ["station", "train", "until"]],
  ["receive_on_line", /^SM\/([^:\s]+): receive (.+?) on line (\d+)$/, ["station", "train", "line"]],
  ["short_terminate", /^SM\/([^:\s]+): short-terminate (.+?)$/, ["station", "train"]],
  ["cancel", /^Control: cancel (.+?) \(not to enter at (\S+)\)$/, ["train", "station"]],
  ["hold", /^SM\/([^:\s]+): hold (.+?) for (\d+) min before admitting it$/, ["station", "train", "minutes"]],
];

/**
 * The option's orders grouped by train (issue #226): the exporter's `order_groups`, or, for an older export,
 * the flat phrases grouped the same way. The targeted decision's trains come first, the others in the order
 * of their first order; a train's orders keep their order. `targeted` is the trains of the decision.
 */
export function groupOrders(option: Option, targeted: readonly string[] = []): OrderGroup[] {
  if (option.order_groups) return option.order_groups;
  const groups = new Map<string, PlanOrder[]>();
  for (const text of option.orders) {
    let train = text;
    let order: PlanOrder = { text, kind: "other" };
    for (const [kind, re, names] of PHRASES) {
      const m = re.exec(text);
      if (!m) continue;
      const found: Record<string, string> = {};
      names.forEach((n, i) => (found[n] = m[i + 1]));
      train = found.train;
      order = { text, kind, station: found.station, until: found.until, line: found.line, minutes: found.minutes };
      break;
    }
    groups.set(train, [...(groups.get(train) ?? []), order]);
  }
  const first = [...groups.keys()];
  return first
    .map((train) => ({ train, targeted: targeted.includes(train), orders: groups.get(train)! }))
    .sort((a, b) => Number(b.targeted) - Number(a.targeted) || first.indexOf(a.train) - first.indexOf(b.train));
}

/** How many orders the plan has: the export's total (the list can be capped), else the orders listed. */
export function orderCount(option: Option): number {
  return option.orders_total ?? option.orders.length;
}

/** The count line above the grouped orders, e.g. `12 orders for 5 trains (8 listed)`. */
export function orderSummary(option: Option, groups: readonly OrderGroup[] = groupOrders(option)): string {
  const total = orderCount(option);
  const listed = groups.reduce((n, g) => n + g.orders.length, 0);
  const noun = (n: number, w: string) => `${n} ${w}${n === 1 ? "" : "s"}`;
  return `${noun(total, "order")} for ${noun(groups.length, "train")}${listed < total ? ` (${listed} listed)` : ""}`;
}

/** `83 %` for a probability (0-1); `< 1 %` for a non-zero one that rounds to nothing. */
export function pct(p: number): string {
  const v = Math.round(p * 100);
  return v === 0 && p > 0 ? "< 1 %" : `${v} %`;
}

/**
 * The robustness line of an option (issue #234): P(hard violation), P(deadlock) and the A5 spread (P10-P90,
 * train-min) over the Monte Carlo replays; null when the plan was not replayed under noise.
 */
export function robustnessLine(option: Option): string | null {
  const r: Robustness | null | undefined = option.robustness;
  if (!r) return null;
  const range = `${Math.round(r.weighted_p10)}-${Math.round(r.weighted_p90)}`;
  return `Monte Carlo (${r.n} replays): P(hard violation) ${pct(r.p_hard)} · P(deadlock) ${pct(r.p_deadlock)} · A5 spread P10-P90 ${range} train-min`;
}

/** P(conflict) of an alert as shown in the list, e.g. `P(conflict) 83 %`; null for an alert without one. */
export function pConflictText(a: { p_conflict?: number }): string | null {
  return a.p_conflict === undefined ? null : `P(conflict) ${pct(a.p_conflict)}`;
}

/** Signed minutes for an impact, e.g. `+15.5 min`. */
export function signedMin(seconds: number): string {
  const m = seconds / 60;
  return `${m >= 0 ? "+" : "−"}${Math.abs(m).toFixed(1)} min`;
}
