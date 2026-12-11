// Contrasting options on the card and the 'why not' answers (issue #174): an export with three options of one
// decision (two precedences), keyboard selection 1/2/3, and the card and drawer rendered from it.

import { renderToString } from "react-dom/server";
import { describe, expect, it } from "vitest";
import raw from "../../public/data/2025-08-20.json?raw";
import type { ChartData, Impact, Option, Preview, WhyNot } from "../types";
import { CardPanel } from "./CardPanel";
import { pConflictText, pct, robustnessLine, groupOrders, orderCount, orderSummary } from "./card";
import { AlertsPanel } from "./AlertsPanel";
import {
  MAX_OPTIONS,
  contrastNote,
  contrastRows,
  optionForKey,
  precedences,
  whyNotList,
  whyNotState,
  whyNotText,
} from "./contrast";

const impact = (id: string, delta_s: number): Impact => ({
  id,
  name: id,
  class: "passenger",
  weight: 3,
  delta_s,
  exit_before_s: 0,
  exit_after_s: delta_s,
});

const option = (id: string, first: string | null, orders: string[], delta_min: number, impacts: Impact[], status: "PASS" | "FAIL" = "PASS"): Option => ({
  id,
  title: `${first ?? "hold"} first, option ${id}`,
  orders,
  trains: {},
  impacts,
  weighted_delay_delta_min: delta_min,
  verification: { status, gate: "G2", violations: status === "PASS" ? 0 : 1, warnings: 0, rules: [] },
  explanation: { why: `why ${id}`, why_not: `why not ${id}`, weights: { passenger: 3 }, hard_rules: [] },
  confidence: null,
  assumptions: [],
  first,
});

const A = option("A", "12503", ["SM/NWP: hold 20842 until 10:02", "SM/KBM: hold 20842 until 10:16"], -4.5, [impact("20842", 600), impact("12503", -900)]);
const B = option("B", "20842", ["SM/NWP: hold 12503 until 10:05"], 3.2, [impact("12503", 420)]);
const C = option("C", "12503", ["SM/NWP: hold 20842 until 10:02", "SM/KBM: hold 20842 until 10:16"], -4.5, [impact("20842", 600)], "FAIL");
const WHY: WhyNot[] = [
  { first: "20842", resource: "KBM~NWP", verified: true, reversed: true, cost_min: 7.7, fail: [], answer: "" },
  { first: "20830", resource: "KBM~NWP", verified: false, reversed: true, cost_min: null, fail: ["VER-XNG-01", "VER-HDW-02"], answer: "" },
  { first: "12503", resource: "KBM~NWP", verified: true, reversed: false, cost_min: 0, fail: [], answer: "" },
];

function exportOf(options: Option[], extra: Partial<Preview> = {}): ChartData {
  const base = JSON.parse(raw) as ChartData;
  return {
    ...base,
    preview: { ...base.preview, id: "R-3", demo: false, options, ...extra },
  };
}

const THREE = exportOf([A, B, C], {
  decision: { trains: ["12503", "20842"], resource: "KBM~NWP", options: 3, precedences: 2 },
  why_not: WHY,
});

describe("keyboard selection 1/2/3", () => {
  it("selects an option only while the card is open and the option exists", () => {
    expect(optionForKey("1", true, 3)).toBe(0);
    expect(optionForKey("2", true, 3)).toBe(1);
    expect(optionForKey("3", true, 3)).toBe(2);
    expect(optionForKey("3", true, 2)).toBeNull(); // no third option
    expect(optionForKey("2", true, 1)).toBeNull(); // a decision with one option
    expect(optionForKey("1", false, 3)).toBeNull(); // the card is closed
    expect(optionForKey("4", true, 3)).toBeNull();
    expect(optionForKey("a", true, 3)).toBeNull();
    expect(MAX_OPTIONS).toBe(3);
  });
});

describe("the contrast of the options", () => {
  it("gives each option its cost, who it serves first and the orders only it has", () => {
    const rows = contrastRows([A, B, C]);
    expect(rows.map((r) => r.key)).toEqual([1, 2, 3]);
    expect(rows[0]).toMatchObject({ id: "A", delta_min: -4.5, later: 1, earlier: 1, verifier: "PASS", first: "12503" });
    expect(rows[1]).toMatchObject({ id: "B", delta_min: 3.2, later: 1, earlier: 0, first: "20842" });
    expect(rows[1].onlyHere).toEqual(["SM/NWP: hold 12503 until 10:05"]);
    expect(rows[0].onlyHere).toEqual([]); // C has the same orders as A
    expect(rows[0].sameAs).toBe("C");
    expect(rows[2]).toMatchObject({ verifier: "FAIL", sameAs: "A" });
  });

  it("shows at most three options and tolerates options without who-goes-first", () => {
    const many = [A, B, C, { ...B, id: "D" }];
    expect(contrastRows(many)).toHaveLength(3);
    const plain = contrastRows([{ ...A, first: undefined }, { ...B, first: undefined }]);
    expect(plain.every((r) => r.first === null)).toBe(true);
  });

  it("counts the precedences, from the decision record or the options", () => {
    expect(precedences([A, B, C])).toBe(2);
    expect(precedences([A, C])).toBe(1);
    expect(precedences([{ ...A, first: undefined }])).toBeNull();
    expect(contrastNote(THREE.preview)).toBe("3 options, 2 different precedences: they differ in who goes first.");
    expect(contrastNote(exportOf([A, C]).preview)).toContain("one precedence: they differ in timing");
    expect(contrastNote(exportOf([A]).preview)).toBe("One option only: nothing to contrast.");
    expect(contrastNote(exportOf([{ ...A, first: null }, { ...B, first: null }]).preview)).toBe("2 options.");
  });
});

describe("why not", () => {
  it("lists the re-solves of the export and phrases each answer", () => {
    const list = whyNotList(THREE.preview);
    expect(list).toHaveLength(3);
    expect(whyNotList(THREE.preview, "20842")).toHaveLength(1);
    expect(whyNotList(exportOf([A]).preview)).toEqual([]); // no re-solve: tolerated
    expect(whyNotText(WHY[0])).toBe("20842 first at KBM~NWP: possible and verified, +7.7 weighted delay-min against the best plan");
    expect(whyNotText(WHY[1])).toBe("20830 first at KBM~NWP: not possible (VER-XNG-01, VER-HDW-02)");
    expect(whyNotText(WHY[2])).toBe("12503 first at KBM~NWP: the best plan keeps this order already");
    expect(WHY.map(whyNotState)).toEqual(["possible", "impossible", "same"]);
    expect(whyNotText({ ...WHY[0], cost_min: -1.25 })).toContain("−1.3 weighted delay-min"); // a cheaper other order
  });
});

// the server render puts comment markers between text nodes: drop them to read the text
const plain = (html: string) => html.replaceAll("<!-- -->", "");

const card = (data: ChartData, over: Partial<{ optionIdx: number; whyNot: boolean; drawer: boolean; phase: "none" | "card" }> = {}) =>
  plain(
    renderToString(
    <CardPanel
      data={data}
      option={data.preview.options[over.optionIdx ?? 0] ?? null}
      optionIdx={over.optionIdx ?? 0}
      phase={over.phase ?? "card"}
      now={36000}
      preview="after"
      drawer={over.drawer ?? false}
      whyNot={over.whyNot ?? false}
    />,
    ),
  );

describe("the card and the drawer", () => {
  it("lists the three options with their contrast and marks the chosen one", () => {
    const html = card(THREE, { optionIdx: 1 });
    for (const text of ["A: 12503 first, option A", "B: 20842 first, option B", "C: 12503 first, option C"]) expect(html).toContain(text);
    expect(html).toContain("3 options, 2 different precedences");
    expect(html).toContain("20842 first");
    expect(html).toContain('class="chosen"');
    expect(html).toContain('<li class="chosen"><b>2</b> B: '); // option 2 is the chosen one
    expect(html.match(/class="chosen"/g)).toHaveLength(1);
    expect(html).toContain("<kbd>Y</kbd>");
    expect(html).not.toContain("<h4>Why not</h4>"); // the answers wait for Y
  });

  it("shows the why-not answers after Y and the side-by-side table in the drawer", () => {
    const open = card(THREE, { whyNot: true });
    expect(open).toContain("<h4>Why not</h4>");
    expect(open).toContain("20842 first at KBM~NWP: possible and verified");
    expect(open).toContain("20830 first at KBM~NWP: not possible");
    const drawer = card(THREE, { drawer: true, optionIdx: 2 });
    expect(drawer).toContain("The options side by side");
    expect(drawer).toContain("Orders only this option has");
    expect(drawer).toContain("same orders as A");
    expect(drawer).toContain("Why not X first?");
  });

  it("tolerates a decision with one precedence and an export without re-solves", () => {
    const one = exportOf([A]);
    const html = card(one, { whyNot: true, drawer: true });
    expect(html).toContain("One option only: nothing to contrast.");
    expect(html).toContain("No re-solve in this export");
    expect(html).not.toContain("The options side by side");
    const sameFirst = card(exportOf([A, C], { why_not: [] }), { whyNot: true });
    expect(sameFirst).toContain("one precedence: they differ in timing");
  });

  it("still renders the committed day export (one demo option, no contrast fields)", () => {
    const base = JSON.parse(raw) as ChartData;
    const html = card(base, { optionIdx: 0 });
    expect(html).toContain("DEMO");
    expect(html).toContain("One option only");
  });

  it("keeps the closed card closed", () => {
    expect(card(THREE, { phase: "none" })).toContain("Press <kbd>P</kbd>");
  });
});

// A plan's orders grouped by train on the card and in the drawer (issue #226).
describe("the orders grouped by train", () => {
  const MANY = option(
    "A",
    "12503",
    ["SM/KBM: hold 20842 until 10:16", "SM/NWP: hold 12503 until 10:02", "SM/NWP: receive 12503 on line 2", "SM/PUN: short-terminate 20830"],
    -4.5,
    [impact("20842", 600)],
  );
  const PLAN = exportOf([{ ...MANY, orders_total: 11 }], { decision: { trains: ["12503"], resource: "KBM~NWP", options: 1, precedences: 1 } });

  it("groups by train with the targeted decision's trains first, and counts the orders", () => {
    const groups = groupOrders(MANY, ["12503"]);
    expect(groups.map((g) => g.train)).toEqual(["12503", "20842", "20830"]); // targeted first, then first-seen
    expect(groups.map((g) => g.targeted)).toEqual([true, false, false]);
    expect(groups[0].orders.map((o) => [o.kind, o.station, o.until ?? o.line])).toEqual([
      ["hold_until", "NWP", "10:02"],
      ["receive_on_line", "NWP", "2"],
    ]);
    expect(orderCount(MANY)).toBe(4);
    expect(orderCount({ ...MANY, orders_total: 11 })).toBe(11);
    expect(orderSummary(MANY)).toBe("4 orders for 3 trains");
    expect(orderSummary({ ...MANY, orders_total: 11 })).toBe("11 orders for 3 trains (4 listed)");
    expect(groupOrders({ ...MANY, orders: [] })).toEqual([]);
  });

  it("uses the exporter's groups when the export has them", () => {
    const groups = [{ train: "X1", targeted: true, orders: [{ text: "t", kind: "other" }] }];
    expect(groupOrders({ ...MANY, order_groups: groups })).toBe(groups);
  });

  it("shows the grouped orders and the count on the card and in the drawer", () => {
    const html = card(PLAN, {});
    expect(html).toContain("11 orders for 3 trains (4 listed)");
    expect(html).toContain('class="order-groups"');
    expect(html).toContain('<li class="targeted"><b>12503</b>');
    expect(html).toContain("NWP: hold until 10:02");
    expect(html).toContain("NWP: receive on line 2");
    expect(html.indexOf("<b>12503</b>")).toBeLessThan(html.indexOf("<b>20842</b>"));
    const drawer = card(PLAN, { drawer: true });
    expect(drawer).toContain("Control orders · 11 orders for 3 trains");
    expect(drawer).toContain("1 order");
  });
});

describe("the orders of a train whose run id has a space", () => {
  it("keeps the freight run id whole", () => {
    const o = option("A", null, ["SM/VZM: hold LMGBVZP 18082025113752 for 10 min before admitting it"], -1, [impact("x", 60)]);
    const groups = groupOrders(o, ["LMGBVZP 18082025113752"]);
    expect(groups).toHaveLength(1);
    expect(groups[0]).toMatchObject({ train: "LMGBVZP 18082025113752", targeted: true });
    expect(groups[0].orders[0]).toMatchObject({ kind: "hold", station: "VZM", minutes: "10" });
  });
});

describe("the committed 2025-08-20 data", () => {
  it("carries the grouped orders and their count", () => {
    const o = (JSON.parse(raw) as ChartData).preview.options[0];
    expect(o.order_groups?.length).toBeGreaterThan(0);
    expect(o.orders_total).toBe(o.order_groups?.reduce((n, g) => n + g.orders.length, 0));
    expect(o.order_groups?.[0].targeted).toBe(true);
    expect(o.order_groups?.[0].orders[0].station).toBeTruthy();
  });
});

// P(conflict) in the alert list and the plan's Monte Carlo robustness on the card (issue #234).
describe("P(conflict) and the Monte Carlo robustness", () => {
  const MC = { n: 50, cycles: 3, p_hard: 0.04, p_deadlock: 0, weighted_p10: 812.4, weighted_p90: 1034.6, weighted_mean: 900 };

  it("formats a probability and the robustness line", () => {
    expect([pct(0.834), pct(1), pct(0), pct(0.004)]).toEqual(["83 %", "100 %", "0 %", "< 1 %"]);
    expect(robustnessLine({ ...A, robustness: MC })).toBe(
      "Monte Carlo (50 replays): P(hard violation) 4 % · P(deadlock) 0 % · A5 spread P10-P90 812-1035 train-min",
    );
    expect(robustnessLine(A)).toBeNull();
    expect(robustnessLine({ ...A, robustness: null })).toBeNull();
    expect(pConflictText({ p_conflict: 0.9 })).toBe("P(conflict) 90 %");
    expect(pConflictText({})).toBeNull();
  });

  it("shows the robustness on the card of the chosen option, and nothing without it", () => {
    const withMc = exportOf([{ ...A, robustness: MC }, B]);
    expect(card(withMc, { optionIdx: 0 })).toContain('data-testid="robustness"');
    expect(card(withMc, { optionIdx: 0 })).toContain("P(deadlock) 0 %");
    expect(card(withMc, { optionIdx: 1 })).not.toContain("robustness");
  });

  it("shows P(conflict) next to a conflict in the alert list", () => {
    const base = (JSON.parse(raw) as ChartData).alerts[0];
    const alert = { ...base, id: "DS5-1", type: "conflict", p_conflict: 0.83, detail: "A / B at KBM~NWP" };
    const group = { parent: alert, children: [], open: 1 };
    const noop = () => undefined;
    const html = renderToString(
      <AlertsPanel groups={[group]} now={0} acked={new Set()} cursor={0} minPriority="P3" onMinPriority={noop} onFocus={noop} onAck={noop} onCursor={noop} />,
    );
    expect(html).toContain("P(conflict) 83 %");
    const plain = renderToString(
      <AlertsPanel groups={[{ ...group, parent: base }]} now={0} acked={new Set()} cursor={0} minPriority="P3" onMinPriority={noop} onFocus={noop} onAck={noop} onCursor={noop} />,
    );
    expect(plain).not.toContain("P(conflict)");
  });
});

describe("the committed SCN-10 what-if export (issue #234)", () => {
  it("carries P(conflict) on its conflict alerts and the plan's Monte Carlo robustness", async () => {
    const scn10 = JSON.parse((await import("../../public/data/SCN-10.json?raw")).default) as ChartData;
    const conflicts = scn10.alerts.filter((a) => a.type === "conflict");
    expect(conflicts.length).toBeGreaterThan(0);
    for (const a of conflicts) expect(a.p_conflict).toBeGreaterThanOrEqual(0);
    const [opt] = scn10.preview.options;
    expect(opt.robustness).toMatchObject({ n: 50, p_hard: 0, p_deadlock: 0 });
    expect(robustnessLine(opt)).toContain("P(hard violation) 0 %");
    expect(card(scn10, {})).toContain("P(deadlock) 0 %");
  });
});
