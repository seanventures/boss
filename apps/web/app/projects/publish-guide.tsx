"use client";

/**
 * PUBLISH TO A PERSONAL GITHUB ACCOUNT, GUIDED (first-run blocker, 2027-01). When no credential
 * BOSS holds may create the repository (a GitHub App cannot create in a personal account), the
 * Publish sheet shows this instead of a dead end:
 *
 *   1. "Create <repo> on GitHub" opens github.com's new-repository page prefilled (owner, name,
 *      private), then "I created it, continue";
 *   2. if the App can't see it (installed on selected repositories only), the exact fix: a link to
 *      the installation's configure page and one line ("add <repo> to BOSS's access"). The panel
 *      asks again when the person comes back to the tab (for 10 minutes), or on "Check now" —
 *      no timer;
 *   3. the moment BOSS reaches it, the sheet publishes into it on its own (onReady).
 *
 * Every answer is the engine's (GET …/github-repository/guide); nothing is remembered server-side.
 */
import React, { useCallback, useEffect, useRef, useState } from "react";
import { ArrowSquareOut, Check, CircleNotch, Info } from "@phosphor-icons/react";

import { GUIDE_WAITS, localFirstApi, type PublishGuide } from "../../lib/local-first";

/** How long the panel keeps re-checking on return to the tab; after that only "Check now" asks. */
export const GUIDE_WAIT_MS = 10 * 60 * 1000;

export function PublishGuidePanel({ projectId, owner, repo, priv, startCreated = false, onReady }: {
  projectId: string; owner: string; repo: string; priv: boolean;
  /** true: the repo should already exist (the push found no access, or "Existing empty repo"). */
  startCreated?: boolean;
  /** BOSS reaches the repo: publish into it (create=false). Called once. */
  onReady: () => void;
}) {
  const [created, setCreated] = useState(startCreated);
  const [guide, setGuide] = useState<PublishGuide | null>(null);
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fired = useRef(false);
  const ask = useCallback((signal?: AbortSignal) => {
    setAsking(true);
    return localFirstApi.guide(projectId, { owner, repo, private: priv, created }, signal)
      .then((g) => { if (!signal?.aborted) { setGuide(g); setError(null); } })
      .catch((e: unknown) => { if (!signal?.aborted) setError(e instanceof Error ? e.message : String(e)); })
      .finally(() => { if (!signal?.aborted) setAsking(false); });
  }, [projectId, owner, repo, priv, created]);
  useEffect(() => {
    const ctl = new AbortController();
    void ask(ctl.signal);
    return () => ctl.abort();
  }, [ask]);
  // Waiting on GitHub: NO TIMER (the console's polling sites only go down). The person fixes it
  // on github.com in another tab; coming back to this one (focus, or the tab shown again) asks
  // again, for up to GUIDE_WAIT_MS while the sheet is open and waiting. Then "Check now" asks.
  const waiting = !!guide && GUIDE_WAITS.has(guide.state);
  const [expired, setExpired] = useState(false);
  useEffect(() => {
    if (!waiting) return undefined;
    const ctl = new AbortController();
    const since = Date.now();
    setExpired(false);
    const again = () => {
      if (document.visibilityState === "hidden") return;
      if (Date.now() - since > GUIDE_WAIT_MS) { setExpired(true); return; }
      void ask(ctl.signal);
    };
    window.addEventListener("focus", again);
    document.addEventListener("visibilitychange", again);
    return () => { ctl.abort(); window.removeEventListener("focus", again); document.removeEventListener("visibilitychange", again); };
    // `ask` changes with `created` only; a new answer in the same wait keeps its clock.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [waiting, created]);
  useEffect(() => {
    if (guide?.state === "ready" && !fired.current) { fired.current = true; onReady(); }
  }, [guide, onReady]);

  if (!guide) {
    return <div className="pub-guide" data-testid="publish-guide" data-state="loading" role="status">
      {error ? <span>{`Couldn’t ask GitHub now (${error}).`} <button type="button" className="pub-link" onClick={() => void ask()}>Ask again</button></span>
        : <span className="pub-faint"><CircleNotch size={12} className="pub-spin" aria-hidden /> Finding the next step…</span>}
    </div>;
  }
  const external = { target: "_blank", rel: "noreferrer" } as const;
  return (
    <div className="pub-guide" data-testid="publish-guide" data-state={guide.state} role="status" aria-live="polite">
      <p className="pub-guide-words" data-testid="publish-guide-words">{guide.words}</p>
      {guide.state === "create_by_hand" ? (
        <ol className="pub-guide-steps">
          <li><a className="pub-guide-btn" data-testid="publish-guide-create" href={guide.new_repo_url ?? "#"} {...external}>
            Create {repo} on GitHub <ArrowSquareOut size={12} aria-hidden /></a>
            <small>Opens GitHub with the name and {priv ? "private" : "public"} filled in. Leave it empty: no README.</small></li>
          <li><button type="button" className="pub-guide-btn" data-kind="primary" data-testid="publish-guide-created"
                      onClick={() => setCreated(true)}><Check size={12} weight="bold" aria-hidden /> I created it, continue</button></li>
        </ol>
      ) : null}
      {(guide.state === "needs_access" || guide.state === "needs_install" || guide.state === "read_only") ? (
        <>
          {guide.instruction ? <p className="pub-guide-do" data-testid="publish-guide-instruction">{guide.instruction}</p> : null}
          <div className="pub-guide-row">
            {guide.fix_url ? <a className="pub-guide-btn" data-kind="primary" data-testid="publish-guide-fix" href={guide.fix_url} {...external}>
              {guide.state === "needs_install" ? "Install BOSS on GitHub" : "Open BOSS’s access on GitHub"} <ArrowSquareOut size={12} aria-hidden /></a> : null}
            <button type="button" className="pub-link" data-testid="publish-guide-check" disabled={asking} onClick={() => void ask()}>Check now</button>
          </div>
          <small className="pub-faint" data-testid="publish-guide-waiting">
            {asking ? <CircleNotch size={11} className="pub-spin" aria-hidden /> : null}
            {expired ? " Press Check now when you’ve saved it on GitHub."
              : ` When you come back to this tab, BOSS checks again and publishes as soon as it can see ${repo}.`}</small>
        </>
      ) : null}
      {(guide.state === "needs_token" || guide.state === "blocked") ? (
        <div className="pub-guide-row">
          {guide.instruction ? <span className="pub-guide-do">{guide.instruction}</span> : null}
          <a className="pub-link" data-testid="publish-guide-setup" href="?area=setup&focus=repository">Setup ›</a>
        </div>
      ) : null}
      {guide.state === "ready" ? <small className="pub-faint" data-testid="publish-guide-ready"><CircleNotch size={11} className="pub-spin" aria-hidden /> Publishing into {guide.full_name}…</small> : null}
      {guide.tip && guide.state !== "ready" ? <small className="pub-guide-tip" data-testid="publish-guide-tip"><Info size={11} aria-hidden /> {guide.tip}</small> : null}
    </div>
  );
}
