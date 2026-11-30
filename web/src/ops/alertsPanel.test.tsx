// The alert queue shows grouped alerts and how many a released recommendation covers (alert manager DS-14, issue #209).

import { renderToString } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { Alert } from "../types";
import { AlertsPanel } from "./AlertsPanel";
import { alertGroups, coveredCount } from "./alerts";

const mk = (id: string, priority: Alert["priority"], trains: string[], time_s: number, recommendation: string | null = null): Alert => ({
  id, priority, type: "conflict", trains, location: "ALM~KUK", km: 20, time_s, lead_min: 0, recommendation, state: "open", raised_by: "test", detail: `alert ${id}`,
});
const alerts = [mk("a", "P2", ["T1"], 100), mk("b", "P2", ["T1", "T2"], 200), mk("c", "P2", ["T9"], 300, "R-1"), mk("p", "P1", ["T7"], 400)];
const plain = (html: string) => html.replaceAll("<!-- -->", "");

describe("the alert queue", () => {
  it("shows groups with their size, the P1 on its own and the covered count", () => {
    const html = plain(
      renderToString(
        <AlertsPanel
          groups={alertGroups(alerts, "P3", new Set())}
          covered={coveredCount(alerts, "P3")}
          now={500}
          acked={new Set()}
          cursor={0}
          minPriority="P3"
          onMinPriority={() => {}}
          onFocus={() => {}}
          onAck={() => {}}
          onCursor={() => {}}
        />,
      ),
    );
    expect(html).toContain("2 groups of 3 alerts"); // {a, b} and the P1; c is covered
    expect(html).toContain("1 covered by a released recommendation");
    expect(html).toContain("+1 grouped");
    expect(html).not.toContain("alert c");
  });

  it("says nothing about coverage when there is none", () => {
    const html = plain(renderToString(<AlertsPanel groups={[]} now={0} acked={new Set()} cursor={0} minPriority="P3" onMinPriority={() => {}} onFocus={() => {}} onAck={() => {}} onCursor={() => {}} />));
    expect(html).toContain("No open alerts.");
    expect(html).not.toContain("covered by");
  });
});
