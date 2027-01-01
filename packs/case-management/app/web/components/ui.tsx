"use client";
/** Small shared pieces: states, badges, the dialog. Short labels; the detail lives in a tooltip. */
import { useEffect, useId, useRef, type ReactNode } from "react";

import type { RiskBand } from "../lib/api/types";
import { useApp } from "../lib/app-context";
import { fmtRemaining, fmtTime, utcTitle } from "../lib/format";
import { slaLevel } from "../lib/rules";

export function Loading({ what }: { what: string }) {
  return <div className="cm-status-box" role="status" aria-live="polite">Loading {what}…</div>;
}

export function Failed({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="cm-status-box cm-status-error" role="alert">
      <span>{message}</span>
      {onRetry && <button type="button" className="cm-btn" onClick={onRetry}>Retry</button>}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="cm-status-box cm-status-empty">{children}</div>;
}

/** A tooltip that a keyboard and a screen reader reach too (not `title` alone). */
export function Tip({ text, children }: { text: string; children: ReactNode }) {
  const id = useId();
  return (
    <span className="cm-tip" tabIndex={0} aria-describedby={id}>
      {children}
      <span role="tooltip" id={id} className="cm-tip-body">{text}</span>
    </span>
  );
}

const BAND_TEXT: Record<RiskBand, string> = { low: "Low", medium: "Med", high: "High", critical: "Crit" };

export function BandBadge({ band, score }: { band: RiskBand; score?: number }) {
  return (
    <span className={`cm-badge cm-band-${band}`} aria-label={`Risk ${band}${score != null ? `, score ${score}` : ""}`}>
      {BAND_TEXT[band]}{score != null ? ` ${score}` : ""}
    </span>
  );
}

export function SlaBadge({ start, due, breached }: { start: string; due: string; breached?: boolean }) {
  const { now, config } = useApp();
  const level = slaLevel(start, due, now(), config.sla_warn_at_pct, breached);
  const word = level === "breached" ? "Breached" : level === "warn" ? "At risk" : "On time";
  return (
    <span className={`cm-badge cm-sla-${level}`} title={`${word}. Due ${utcTitle(due)}`}
      aria-label={`SLA ${word}, ${fmtRemaining(due, now())}`}>
      <span aria-hidden="true">{level === "breached" ? "●" : level === "warn" ? "◐" : "○"}</span>{" "}
      {fmtRemaining(due, now())}
    </span>
  );
}

export function Time({ iso }: { iso: string }) {
  const { config } = useApp();
  return <time dateTime={iso} title={utcTitle(iso)}>{fmtTime(iso, config.timezone)}</time>;
}

export function Dialog(props: { title: string; onClose: () => void; children: ReactNode; wide?: boolean }) {
  const ref = useRef<HTMLDivElement>(null);
  const titleId = useId();
  useEffect(() => {
    const back = document.activeElement as HTMLElement | null;
    const first = ref.current?.querySelector<HTMLElement>("input, select, textarea, button:not([data-close])");
    (first ?? ref.current)?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") props.onClose();
      if (e.key === "Tab" && ref.current) {
        const f = [...ref.current.querySelectorAll<HTMLElement>("button, input, select, textarea, a[href]")]
          .filter((x) => !x.hasAttribute("disabled"));
        if (!f.length) return;
        const [a, z] = [f[0], f[f.length - 1]];
        if (e.shiftKey && document.activeElement === a) { e.preventDefault(); z.focus(); }
        else if (!e.shiftKey && document.activeElement === z) { e.preventDefault(); a.focus(); }
      }
    };
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("keydown", onKey); back?.focus?.(); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return (
    <div className="cm-scrim">
      <div ref={ref} className={`cm-dialog${props.wide ? " cm-dialog-wide" : ""}`} role="dialog"
        aria-modal="true" aria-labelledby={titleId} tabIndex={-1}>
        <header className="cm-dialog-head">
          <h2 id={titleId}>{props.title}</h2>
          <button type="button" className="cm-icon-btn" data-close aria-label="Close" onClick={props.onClose}>×</button>
        </header>
        {props.children}
      </div>
    </div>
  );
}
