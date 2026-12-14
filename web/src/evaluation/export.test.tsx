// The management view reads the committed evaluation export: library v1 through the harness (issue #170).

import { renderToString } from "react-dom/server";
import { describe, expect, it } from "vitest";
import raw from "../../public/data/evaluation.json?raw";
import { EvaluationView } from "./EvaluationView";
import { ALL, type EvalDoc, armsIn, commonScenarios, dscChecks, isSample, scenarios } from "./evaluation";

const doc = JSON.parse(raw) as EvalDoc;

describe("the committed export (library v1)", () => {
  it("is a real export of the library v1 scenarios with the arms of the M3 budget", () => {
    expect(isSample(doc)).toBe(false);
    expect(doc.run.scenario_set).toBe("library-v1");
    const ids = scenarios(doc).map((s) => s.id);
    expect(ids.length).toBeGreaterThanOrEqual(20);
    expect(ids).toContain("SCN-01");
    expect(ids).toContain("SCN-24");
    // issue #245: the M3 evaluation budget does not evaluate BL-3 (the degraded predictor)
    expect(armsIn(doc, "SCN-05")).toEqual(["BL-0", "BL-1", "BL-2", "BL-5"]);
    expect(commonScenarios(doc).length).toBeGreaterThanOrEqual(20); // every loop arm on each scenario
  });

  it("gives the acceptance checks over the library", () => {
    const checks = dscChecks(doc, ALL);
    expect(checks.find((c) => c.dsc === "DSC-01")).toBeDefined();
  });

  it("renders without the sample banner, with the scenarios in the selector", () => {
    const html = renderToString(<EvaluationView doc={doc} error="" onClose={() => {}} />);
    expect(html).not.toContain("SAMPLE DATA");
    expect(html).toContain("library-v1");
    expect(html).toContain("DN line blocked CPP-SGDM"); // SCN-05 in the scenario selector
  });
});
