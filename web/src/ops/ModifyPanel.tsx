// The modify sandbox (FR-HITL-04) with infeasibility explanations (FR-OPT-16, issue #236): each modification
// set checked by the optimiser on the day's window, its verdict and the plain-English explanation; an
// infeasible one names the conflicting changes and frozen decisions. The checks are precomputed by
// `python -m raildss_orchestrator modify-check` into data/modify-<day>.json.

export type ModificationKind = "hold" | "depart_by" | "use_line" | "avoid_line" | "precede" | "exit_by" | "frozen";

export interface Modification {
  kind: ModificationKind;
  run_id: string;
  station: string | null;
  line_no: number | null;
  time_s: number | null;
  other_run_id: string | null;
  text: string;
}

export interface ModificationCheck {
  title: string;
  modifications: Modification[];
  feasible: boolean | null;
  conflict: string[];
  explanation: string;
  objective: number | null;
  wall_s: number;
}

export interface ModifyDoc {
  day: string;
  window: { from_h: number; to_h: number };
  station: string;
  generated_by: string;
  checks: ModificationCheck[];
}

export function verdict(c: ModificationCheck): "feasible" | "infeasible" | "undecided" {
  return c.feasible === true ? "feasible" : c.feasible === false ? "infeasible" : "undecided";
}

export function ModifyPanel({ doc, error }: { doc: ModifyDoc | null; error: string }) {
  return (
    <section className="modify-panel" aria-label="Modify sandbox">
      <h3>Modify (sandbox)</h3>
      {error && <p className="muted">{error}</p>}
      {doc && (
        <>
          <p className="muted">
            Changes checked by the optimiser on {doc.day} {doc.window.from_h}-{doc.window.to_h} h at {doc.station}. An
            infeasible change names what it conflicts with (FR-OPT-16).
          </p>
          {doc.checks.map((c) => (
            <div key={c.title} className={`modify-check ${verdict(c)}`}>
              <p>
                <b>{c.title}</b> <span className={`badge ${verdict(c)}`}>{verdict(c)}</span>
              </p>
              <ul>
                {c.modifications.map((m) => (
                  <li key={m.text}>{m.text}</li>
                ))}
              </ul>
              <p className="explanation">{c.explanation}</p>
            </div>
          ))}
        </>
      )}
    </section>
  );
}
