"use client";

import { useState } from "react";

/** A run held for a BOSS code change, answered inline with a reason: go on with the new code
 *  ("accept") or move the run to the running release ("migrate"). The reason is kept on the
 *  run's record; the console never uses browser prompts. */
export function CodeHoldForm({ ask, busy, onAnswer, onCancel }: {
  ask: "accept" | "migrate";
  busy?: boolean | string | null;
  onAnswer: (choice: "accept" | "migrate", reason: string) => void;
  onCancel: () => void;
}) {
  const [why, setWhy] = useState("");
  return (
    <form className="dw-retry-panel" data-testid="dw-code-hold-form"
          onSubmit={(e) => {
            e.preventDefault();
            if (why.trim()) onAnswer(ask, why.trim());
          }}>
      <label>
        {ask === "accept"
          ? "What did you review? The rest of the run will use the new code."
          : "Why move this run to the running BOSS release?"}
        <input type="text" value={why} autoFocus required data-testid="dw-code-hold-reason"
               placeholder="kept on the run's record" onChange={(e) => setWhy(e.target.value)} />
      </label>
      <div className="dw-retry-actions">
        <button type="submit" className="cap-btn primary" disabled={!!busy || !why.trim()}
                data-testid="dw-code-hold-confirm">
          {ask === "accept" ? "Resume on the new code" : "Move to the running code"}
        </button>
        <button type="button" className="linklike" onClick={onCancel}>Cancel</button>
      </div>
    </form>
  );
}
