"use client";

/** A run held because BOSS changed the code it started on (moved out of delivery-workflows-ui.tsx,
 *  which must stay small enough to read: tests/delivery-workflows.test.tsx). */
import React from "react";
import { PauseCircle } from "@phosphor-icons/react";

export type CodeHold = {
  sentence?: string;
  running?: string;
  started_on?: string;
  decision_id?: string;
  changes?: { handler: string; from_version?: number | null; to_version?: number; steps?: string[] }[];
};

/** The hold on the run's page: what changed, from which release to which, and where to answer. */
export function CodeHoldNotice({ hold }: { hold: CodeHold }) {
  return (
    <div className="dw-blocked dw-stopped" data-testid="dw-code-hold" role="status">
      <p>
        <PauseCircle size={14} aria-hidden /> {hold.sentence
          ?? "Held: BOSS changed the code this run started on. Nothing has run on the new code."}
      </p>
      {hold.changes?.length ? (
        <ul className="dw-code-hold-changes">
          {hold.changes.map((c) => (
            <li key={c.handler} data-testid={`dw-code-hold-${c.handler}`}>
              {c.handler}: v{c.from_version ?? "?"} → v{c.to_version ?? "?"}
              {c.steps?.length ? ` (${c.steps.join(", ")})` : ""}
            </li>
          ))}
        </ul>
      ) : null}
      {hold.started_on || hold.running ? (
        <p className="detail">Started on {hold.started_on ?? "an earlier release"}; running {hold.running ?? "a newer release"}.</p>
      ) : null}
    </div>
  );
}
