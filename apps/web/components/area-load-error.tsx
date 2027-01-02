"use client";

/**
 * AN AREA WHOSE READ FAILED SAYS SO, AND OFFERS RETRY (operator, 2027-01-02: the run page "loads
 * forever"). A 4xx, a 5xx, or a read past its deadline (lib/px-cache.ts READ_TIMEOUT_MS) is drawn
 * as this: what went wrong, in one line, and Retry, which reads again. Never a spinner that waits
 * for an answer that is not coming.
 */
import React, { useState } from "react";
import { ArrowClockwise, WarningCircle } from "@phosphor-icons/react";

export function AreaLoadError({ what, error, onRetry, testId = "area-load-error" }: {
  /** What could not be read: "workflows", "this run". */
  what: string;
  error?: string | null;
  onRetry: () => unknown;
  testId?: string;
}) {
  const [retrying, setRetrying] = useState(false);
  return (
    <div role="alert" data-testid={testId} className="area-load-error"
         style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", padding: "12px 14px",
                  border: "1px solid var(--border)", borderRadius: 8, color: "var(--red)" }}>
      <WarningCircle size={16} weight="bold" aria-hidden />
      <span style={{ minWidth: 0, overflowWrap: "anywhere" }}>
        Could not load {what}{error ? `, ${error}` : ""}.
      </span>
      <button type="button" className="wf-btn" data-testid={`${testId}-retry`} disabled={retrying}
              onClick={async () => {
                setRetrying(true);
                try { await onRetry(); } finally { setRetrying(false); }
              }}>
        <ArrowClockwise size={13} aria-hidden /> Retry
      </button>
    </div>
  );
}
