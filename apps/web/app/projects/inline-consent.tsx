"use client";

/**
 * A START THAT ASKS FOR CONSENT INLINE (2027-01-01). Creating or starting your own work is the
 * consent (identity/consent_by_creation.py), so the API only answers 409 consent_required when
 * someone else's authority is at stake — a member starting a project another person made, on a
 * shared install. Then the question is asked right here, on the card that was pressed: "Let your
 * BOSS team act for you on this project?", the roles (collapsible), "Allow for this run" and
 * "Allow for N days", then the same start once more. "Not now" leaves the Start in place: never a
 * sheet to hunt for, never a dead end. Used by the project page's "Ready to start" cards (Add
 * project's kept start, Easy Mode's kept launch).
 */
import React, { useState } from "react";

import { IdentityError, idPost, refusalSentence } from "../../lib/identity/api";
import { consentFromError, grantBodyFor, type ConsentRequest } from "../../lib/identity/consent";
import { useGuardedCall } from "../../components/identity/identity-provider";

type Duration = ConsentRequest["durations"][number];

export function useInlineConsentStart(send: () => Promise<unknown>, onStarted: () => void) {
  const guarded = useGuardedCall();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [asked, setAsked] = useState<ConsentRequest | null>(null);
  const start = async () => {
    setBusy(true); setError("");
    try {
      await guarded("Start the project.", send);
      onStarted();
    } catch (e) {
      const consent = consentFromError(e);
      if (consent) setAsked(consent);
      else setError(e instanceof IdentityError && e.code === "step_up_cancelled" ? "Not started: you cancelled the check." : refusalSentence(e));
    } finally { setBusy(false); }
  };
  const allow = async (duration: Duration) => {
    if (!asked) return;
    setBusy(true); setError("");
    try {
      await guarded("Let your BOSS team act for you on this project.", async () => {
        await idPost("/v1/identity/me/delegations", grantBodyFor(asked, duration));
        return send();
      });
      setAsked(null);
      onStarted();
    } catch (e) {
      setError(refusalSentence(e));
    } finally { setBusy(false); }
  };
  return { start, allow, asked, busy, error, notNow: () => setAsked(null) };
}

export function InlineConsent({ asked, busy, error, onAllow, onNotNow, testId, icon }: {
  asked: ConsentRequest; busy: boolean; error: string; onAllow: (d: Duration) => void; onNotNow: () => void;
  testId: string; icon?: React.ReactNode;
}) {
  const who = asked.agents.map((a) => a.name).filter(Boolean);
  return (
    <section className="px-card" data-you aria-labelledby={`${testId}-h`} data-testid={testId}>
      <div className="px-card-h">{icon}<h2 id={`${testId}-h`}>Let your BOSS team act for you on this project?</h2></div>
      <details className="px-faint" style={{ margin: "0 0 10px" }} data-testid={`${testId}-roles`}>
        <summary>{who.length === 1 ? who[0] : `${who.length} roles`} will build it with your access, never more than you have</summary>
        <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>{who.map((n) => <li key={n}>{n}</li>)}</ul>
      </details>
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
        {asked.durations.map((d, i) => (
          <button key={d.kind} type="button" className="px-btn" data-kind={i === 0 ? "primary" : undefined} disabled={busy}
                  data-testid={`${testId}-${d.kind}`} onClick={() => onAllow(d)}>
            {busy ? "Starting…" : d.kind === "task" ? "Allow for this run" : `Allow for ${d.days ?? 30} days`}
          </button>
        ))}
        <button type="button" className="px-btn" disabled={busy} data-testid={`${testId}-not-now`} onClick={onNotNow}>Not now</button>
      </div>
      {error ? <p role="alert" className="px-faint" style={{ margin: "8px 0 0" }} data-testid={`${testId}-error`}>{error}</p> : null}
    </section>
  );
}
