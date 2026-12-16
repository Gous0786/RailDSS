// Modify in live mode (issue #301): change a hold of the option; the server checks it (FR-OPT-16) and presents
// it as the controller's option of the same decision.

import { useState } from "react";
import { hhmm } from "../chart/geometry";
import type { Option } from "../types";
import type { Action } from "./protocol";

export const SHIFTS_MIN = [-5, 5, 10, 15];

/** The modify action for a hold of ``option`` shifted by ``minutes``; null when the hold would end before now. */
export function modifyAction(option: Option, hold: { run_id: string; station: string; until_s: number }, minutes: number, now: number): Action | null {
  const until = hold.until_s + minutes * 60;
  if (!option.live || until < now) return null;
  return { action: "modify", rec_id: option.live.rec_id, run_id: hold.run_id, station: hold.station, until_s: until };
}

export function LiveModify({ option, now, send, onClose }: { option: Option | null; now: number; send: (a: Action) => void; onClose: () => void }) {
  const [shift, setShift] = useState(SHIFTS_MIN[1]);
  const holds = option?.live?.holds ?? [];
  return (
    <section className="modify" aria-label="Modify the option">
      <h3>
        Modify {option?.id ?? ""} <span className="muted">(Esc closes)</span>
      </h3>
      {!option?.live || option.live.status !== "PRESENTED" ? (
        <p className="muted">Only an open (presented) option can be modified.</p>
      ) : holds.length === 0 ? (
        <p className="muted">This option has no hold to change (it sets lines only).</p>
      ) : (
        <>
          <p>
            Move a hold by{" "}
            <select value={shift} onChange={(e) => setShift(Number(e.target.value))} aria-label="Shift">
              {SHIFTS_MIN.map((m) => (
                <option key={m} value={m}>
                  {m > 0 ? `+${m}` : m} min
                </option>
              ))}
            </select>
            . The optimiser checks the change; if it can hold, it becomes your option of this decision and you accept it.
          </p>
          <ul>
            {holds.map((h) => {
              const a = modifyAction(option, h, shift, now);
              return (
                <li key={`${h.run_id}@${h.station}`}>
                  {h.run_id} at {h.station}: until {hhmm(h.until_s)} → {hhmm(h.until_s + shift * 60)}{" "}
                  <button disabled={a === null} onClick={() => a && (send(a), onClose())}>
                    Propose
                  </button>
                </li>
              );
            })}
          </ul>
        </>
      )}
    </section>
  );
}
