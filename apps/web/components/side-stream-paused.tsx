"use client";

import { Play } from "@phosphor-icons/react";

/**
 * A log panel whose stream another panel took (lib/long-lived.ts openSideStream: one side stream
 * per tab). It says so, and Resume takes the stream back — never a frozen log that still looks
 * live.
 */
export function SideStreamPaused({ onResume, testId = "side-stream-paused" }: {
  onResume: () => void;
  testId?: string;
}) {
  return (
    <span className="side-stream-paused" data-testid={testId} role="status"
          style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
      <span>Paused · another log is streaming</span>
      <button type="button" className="cap-btn" onClick={onResume} data-testid={`${testId}-resume`}
              title="Stream this log here; the other one pauses">
        <Play size={14} weight="bold" aria-hidden />
        Resume
      </button>
    </span>
  );
}
