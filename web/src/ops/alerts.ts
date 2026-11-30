// Alerts and conflicts panel (FR-UI-08): the alert manager's view (DS-14, issue #209): grouped, P1 always shown,
// alerts already answered by a recommendation left out and counted.

import type { Alert, Priority } from "../types";

const RANK: Record<Priority, number> = { P1: 0, P2: 1, P3: 2, P4: 3 };
// alert.manager.group_window_min of the register: a group is open this long from when it opened. An export may carry
// its own value (ui.alert_group_window_min).
export const GROUP_WINDOW_S = 45 * 60;

export interface AlertGroup {
  parent: Alert; // the most urgent, earliest alert of the group
  children: Alert[];
  open: number; // alerts of the group not yet acknowledged
}

/** An alert the manager does not show: not P1, and a released recommendation already answers it. */
export function covered(a: Alert): boolean {
  return a.priority !== "P1" && a.recommendation !== null;
}

/** How many of the alerts at or above `minPriority` a recommendation already covers (they stay off the queue). */
export function coveredCount(alerts: Alert[], minPriority: Priority): number {
  return alerts.filter((a) => RANK[a.priority] <= RANK[minPriority] && covered(a)).length;
}

interface Open {
  alerts: Alert[];
  opened: number;
  trains: Set<string>;
  places: Set<string>;
}

/**
 * Alerts at or above `minPriority`, as groups: P1 first, then by time. A P1 is never grouped. Any other alert joins
 * the open group it shares a train or a place with; a group is open `windowS` from when it opened, however many
 * alerts join, so a busy section cannot chain one group over the day. Acknowledged ones stay, marked.
 */
export function alertGroups(
  alerts: Alert[],
  minPriority: Priority,
  acked: ReadonlySet<string>,
  windowS: number = GROUP_WINDOW_S,
): AlertGroup[] {
  const shown = alerts.filter((a) => RANK[a.priority] <= RANK[minPriority] && !covered(a));
  const groups: Alert[][] = [];
  let open: Open[] = [];
  for (const a of [...shown].sort((x, y) => x.time_s - y.time_s)) {
    if (a.priority === "P1") {
      groups.push([a]);
      continue;
    }
    open = open.filter((g) => a.time_s - g.opened <= windowS);
    const g = open.find((o) => a.trains.some((t) => o.trains.has(t)) || o.places.has(a.location));
    if (g) {
      g.alerts.push(a);
      a.trains.forEach((t) => g.trains.add(t));
      g.places.add(a.location);
    } else {
      const fresh = { alerts: [a], opened: a.time_s, trains: new Set(a.trains), places: new Set([a.location]) };
      open.push(fresh);
      groups.push(fresh.alerts);
    }
  }
  return groups
    .map((g) => {
      const sorted = [...g].sort((a, b) => RANK[a.priority] - RANK[b.priority] || a.time_s - b.time_s);
      return { parent: sorted[0], children: sorted.slice(1), open: g.filter((a) => !acked.has(a.id)).length };
    })
    .sort((a, b) => RANK[a.parent.priority] - RANK[b.parent.priority] || a.parent.time_s - b.parent.time_s);
}

/** Minutes from `now` to the alert (negative: it was raised that long ago). */
export function leadMin(a: Alert, now: number): number {
  return (a.time_s - now) / 60;
}

/** Acknowledge an alert, or every alert of its group with one action. */
export function acknowledge(acked: ReadonlySet<string>, g: AlertGroup): Set<string> {
  return new Set([...acked, g.parent.id, ...g.children.map((c) => c.id)]);
}

/** Counts by priority of the alerts that are open (raised by `now`, not acknowledged). */
export function openCounts(alerts: Alert[], now: number, acked: ReadonlySet<string>): Record<Priority, number> {
  const out: Record<Priority, number> = { P1: 0, P2: 0, P3: 0, P4: 0 };
  for (const a of alerts) if (a.time_s <= now && !acked.has(a.id)) out[a.priority] += 1;
  return out;
}
