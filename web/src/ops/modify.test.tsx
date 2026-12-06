// The modify sandbox shows the optimiser's checks of seeded modifications, an infeasible one with the
// conflicting set it names (FR-OPT-16, issue #236).

import { renderToString } from "react-dom/server";
import { describe, expect, it } from "vitest";
import raw from "../../public/data/modify-2025-08-20.json?raw";
import { ModifyPanel, type ModifyDoc, verdict } from "./ModifyPanel";

const doc = JSON.parse(raw) as ModifyDoc;

describe("modify sandbox", () => {
  it("has feasible and infeasible checks of at least five kinds", () => {
    const infeasible = doc.checks.filter((c) => verdict(c) === "infeasible");
    expect(doc.checks.some((c) => verdict(c) === "feasible")).toBe(true);
    const kinds = new Set(infeasible.flatMap((c) => c.modifications.map((m) => m.kind)));
    expect(kinds.size).toBeGreaterThanOrEqual(5);
    for (const c of infeasible) {
      expect(c.conflict.length).toBeGreaterThan(0);
      for (const t of c.conflict) expect(c.explanation).toContain(t);
    }
  });

  it("renders each check with its verdict and explanation", () => {
    const html = renderToString(<ModifyPanel doc={doc} error="" />);
    expect(html).toContain("Modify (sandbox)");
    for (const c of doc.checks) {
      expect(html).toContain(c.title);
      expect(html).toContain(verdict(c));
    }
    expect(renderToString(<ModifyPanel doc={null} error="No modification checks" />)).toContain("No modification checks");
  });
});
