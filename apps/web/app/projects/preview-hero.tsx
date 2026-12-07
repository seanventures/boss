"use client";

/**
 * THE PREVIEW HERO (BOSSAPP-1575, wireframes W1/W1b): the project's app, live, at the top of its
 * Overview. "Is the app up?" is answered by the app itself in a frame.
 *
 *   [Your app] RUNNING                                            [Restart] [Open]
 *   ┌──────────── the running preview, framed (its own origin) ────────────┐
 *   └───────────────────────────────────────────────────────────────────────┘
 *   preview · <app> · Shows <version>          Log · Recreate · Staging ↗
 *
 * Nothing here is a new path to the preview:
 *   - Open / Start preview / Recreate: work-preview.tsx's WorkPreviewButton (the Your app card's
 *     one open: startPreviewAction with consent and step-up, then a new tab);
 *   - Restart: Infra's own `POST /v1/infra/previews/{id}/restart` (infra-actions restartPreview);
 *   - Log: Infra's preview log drawer (preview-log.tsx), streamed while it runs.
 * The frame shows the preview's own origin, never the console's: middleware.ts allows framing
 * exactly that origin (previewFrameSources), and the frame is sandboxed besides.
 */
import React, { useState } from "react";
import { AppWindow, ArrowClockwise, Globe, Play, Scroll } from "@phosphor-icons/react";

import { GatedButton } from "../../components/gated";
import { browserHref } from "../../lib/browser-links";
import { parsePreviewRow } from "../../lib/infra-view";
import { opensDirectly, type YourApp } from "../../lib/your-app";
import { restartPreview } from "../infra/infra-actions";
import { PreviewLogDrawer } from "../infra/preview-log";
import { notifyChanged } from "../changed";
import { Ico, Tag } from "./kit";
import { WorkPreviewButton } from "./work-preview";
import type { PxCtx } from "./project-page";

const STATE_WORD: Record<YourApp["state"], string> = {
  running: "Running", starting: "Starting", asleep: "Asleep", stopped: "Not running", failed: "Didn't start", none: "Not running",
};
const STATE_TONE: Record<YourApp["state"], "green" | "teal" | "idle" | "amber"> = {
  running: "green", starting: "teal", asleep: "idle", stopped: "idle", failed: "amber", none: "idle",
};

/** The frame shows the app only while it serves; asleep, stopped or never started: Start. */
export function framesApp(app: YourApp): boolean {
  return opensDirectly(app) && app.state === "running";
}

export function PreviewHero({ ctx, app }: { ctx: PxCtx; app: YourApp }) {
  const [log, setLog] = useState(false);
  const [restarting, setRestarting] = useState(false);
  const [said, setSaid] = useState("");
  const live = framesApp(app);
  const restart = async () => {
    if (!app.preview_id || restarting) return;
    setRestarting(true); setSaid("");
    try {
      const r = await restartPreview(ctx.projectId, app.preview_id, ctx.actor);
      setSaid(r.ok ? "Restarting… about a minute." : `Couldn't restart it: ${r.error}`);
      if (r.ok) { notifyChanged("previews"); ctx.refreshOverview?.(); }
    } catch (e) {
      setSaid(`Couldn't restart it: ${e instanceof Error ? e.message : String(e)}`);
    } finally { setRestarting(false); }
  };
  const row = app.preview_id ? parsePreviewRow({
    id: app.preview_id, run_id: app.run_id, app: app.name, state: app.state === "running" || app.state === "starting" ? app.state : "stopped",
    word: STATE_WORD[app.state], tone: app.state === "running" ? "green" : "grey",
  }) : null;
  return (
    <section className="px-card px-pv-hero" aria-labelledby="px-ov-app" data-testid="px-ov-app" data-state={app.state}>
      <div className="px-card-h">
        <Ico icon={AppWindow} c="teal" />
        <h2 id="px-ov-app">Your app</h2>
        <Tag tone={STATE_TONE[app.state]} title={app.words || undefined}>{STATE_WORD[app.state]}</Tag>
        <span className="px-spacer" />
        {app.preview_id && (app.state === "running" || app.state === "starting") ? (
          <GatedButton permission="preview:manage" projectId={ctx.projectId} className="px-btn" data-size="s" data-testid="px-hero-restart"
                       disabled={restarting} title="Start it again with the same build. What the app saved is kept." onClick={() => void restart()}>
            <ArrowClockwise size={12} weight="bold" aria-hidden /> {restarting ? "Restarting…" : "Restart"}</GatedButton>
        ) : null}
        <WorkPreviewButton app={app} projectId={ctx.projectId} actor={ctx.actor} testid="px-hero-open" onStarted={ctx.refreshOverview}
                           why={live ? "Open the app in a new tab" : app.recreate ? "Start it again from the same build (about a minute)" : "Start the preview (about a minute)"} />
      </div>
      <div className="px-hero-frame" data-live={live ? "" : undefined}>
        {live ? (
          <iframe src={browserHref(app.href)} title={`${app.name} — the running preview`} data-testid="px-hero-frame"
                  sandbox="allow-scripts allow-forms allow-popups allow-same-origin allow-modals allow-downloads"
                  referrerPolicy="no-referrer" loading="lazy" />
        ) : (
          <div className="px-hero-empty" data-testid="px-hero-empty">
            <Play size={22} weight="fill" aria-hidden />
            <b>{app.state === "starting" ? "Starting your app…" : app.state === "asleep" ? "Your app is asleep" : "No preview running"}</b>
            <small className="px-faint">{app.state === "starting" ? "About a minute. It shows here when it serves."
              : `Starts ${app.name} from ${app.version_label || "its latest build"}. About a minute.`}</small>
            {app.state !== "starting" ? (
              <WorkPreviewButton app={app} projectId={ctx.projectId} actor={ctx.actor} testid="px-hero-start" onStarted={ctx.refreshOverview} className="px-btn" />
            ) : null}
          </div>
        )}
      </div>
      <div className="px-row px-wrap px-hero-foot">
        <small className="px-faint px-mono px-ell" data-testid="px-hero-version" title={app.words || undefined}>
          preview · {app.name}{app.version_label ? ` · ${app.version_label}` : ""}</small>
        <span className="px-spacer" />
        {app.preview_id ? (
          <button type="button" className="px-more px-linkbtn" data-testid="px-hero-log" title="The preview's own log" onClick={() => setLog(true)}>
            <Scroll size={11} aria-hidden /> Log</button>
        ) : null}
        {live && app.recreate ? (
          <WorkPreviewButton app={app} projectId={ctx.projectId} actor={ctx.actor} testid="px-hero-recreate" className="px-more px-linkbtn" />
        ) : null}
        {app.live_url ? (
          <a className="px-more" href={app.live_url} target="_blank" rel="noreferrer noopener" data-testid="px-hero-staging" title="The deployed app">
            <Globe size={11} aria-hidden /> Staging ↗</a>
        ) : null}
      </div>
      {said ? <small className="px-faint" role="status" data-testid="px-hero-said">{said}</small> : null}
      {log && app.preview_id ? <PreviewLogDrawer previewId={app.preview_id} row={row} onClose={() => setLog(false)} /> : null}
    </section>
  );
}
