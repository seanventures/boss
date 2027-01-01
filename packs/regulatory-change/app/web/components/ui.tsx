"use client";
/** Small shared pieces: load states, status badges, the tooltip. Short labels; detail in a tooltip. */
import { useId, type ReactNode } from "react";

import type { AttestationStatus, RowStatus } from "../lib/api/types";
import { ATT_STATUS, ROW_STATUS } from "../lib/format";

export function Loading({ what }: { what: string }) {
  return <div className="ra-state" role="status" aria-live="polite">Loading {what}…</div>;
}

export function Failed({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="ra-state ra-state-error" role="alert">
      <span>{message}</span>
      {onRetry && <button type="button" className="ra-btn" onClick={onRetry}>Retry</button>}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="ra-state ra-state-empty">{children}</div>;
}

/** A tooltip a keyboard and a screen reader reach too (not `title` alone). */
export function Tip({ text, children }: { text: string; children: ReactNode }) {
  const id = useId();
  return (
    <span className="ra-tip" tabIndex={0} aria-describedby={id}>
      {children}
      <span role="tooltip" id={id} className="ra-tip-body">{text}</span>
    </span>
  );
}

export function StatusBadge({ status }: { status: RowStatus }) {
  const s = ROW_STATUS[status];
  return <span className={`ra-badge ra-s-${status}`} title={s.tip} aria-label={`${s.label}: ${s.tip}`}>{s.label}</span>;
}

export function AttBadge({ status }: { status: AttestationStatus }) {
  return <span className={`ra-badge ra-a-${status}`}>{ATT_STATUS[status]}</span>;
}

export function Heading({ children, id }: { children: ReactNode; id?: string }) {
  // Focus lands here when a view opens (the shell moves it), so screen readers hear the change.
  return <h1 className="ra-h1" id={id} tabIndex={-1}>{children}</h1>;
}
