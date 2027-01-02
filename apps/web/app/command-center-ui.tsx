"use client";

import { isHydrated } from "../lib/hydration-state";
import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";

import {
  TZ_COOKIE,
  hasPart,
  parseCommandCenterView,
  statusOf,
  useCommandCenterView,
  viewerZone,
  type CommandCenterView,
  type MotionMode,
} from "../lib/command-center-view";
import { useCcApps } from "../lib/command-center-apps";
import type { ViewSeed } from "../lib/command-center-view-server";
import { useConsoleLive } from "../lib/console-live";
import type { AttentionItem } from "../lib/agents-live-board";
import { splitAttention } from "./agents/live-board";
import { ago, reducedMotion, useNow } from "./agents/live-util";
import { FlightCard, HealthCard, NeedsCard } from "./command-center/cards";
import { AgentsAtWorkCard, useAmbientToday } from "./command-center/agents-at-work";
import { Go, Proof, TeamGrid, proofOf } from "./command-center/hero";
import { PulseRow } from "./command-center/pulse";
import { AppsShelf, GALLERY_PARAM, TemplatesShelf } from "./command-center/rails";
import { ComposerShownContext } from "../lib/composer-shown";
import { ConnectorsShelf } from "./command-center/connectors-shelf";
import { HostAdviceBanner, useHostAdvice } from "./host-advice";
import { EnvironmentBanners, useEnvironmentBlockers } from "../components/environment-wait";
import { InfraCriticalCardView } from "./infra/infra-critical-card";
import { useInfraIncident, withInfraStatus } from "../lib/infra-storage";
import { OnboardingHelpRows } from "./onboarding-help-card";
import { HelpPopover } from "./command-center/help-popover";
import { HeadroomChip } from "./command-center/headroom-chip";
import { ResourcesChip, useSystemResources } from "./system-resources-ui";
import { nextAction } from "./command-center/next-action";
import { announcePainted } from "../lib/area-painted";
import { ReturningBrief } from "./command-center/returning-brief";
import { PX_PATHS, parseSummary, usePxRead, type ProjectsSummary } from "../lib/project-experience";
import { FirstRun } from "./projects/first-run";

/**
 * Existing Command Center records lead with the next useful action. The same composer stays
 * mounted; Needs you, In flight, Health, app results, templates and team details remain.
 * No readiness, completion, spend or execution authority is created by this presentation.
 * Reads and motion retain the shared polling, visibility and console Live rules.
 */

function useVisible(): boolean {
  const [visible, setVisible] = useState(true);
  useEffect(() => {
    const read = () => setVisible(document.visibilityState !== "hidden");
    read();
    document.addEventListener("visibilitychange", read);
    return () => document.removeEventListener("visibilitychange", read);
  }, []);
  return visible;
}

/** How much the page may move. Exported for the tests. */
/** The team section's line in plain words (stranger test r2: "36 configured roles, 0 observed
 *  working" read like a log). */
export function teamSummary(agents: number, working: number, reachable: boolean, ambientRunning = 0): string {
  const team = `Team: ${agents} agent${agents === 1 ? "" : "s"}`;
  if (!reachable) return `${team} · activity unavailable`;
  if (working > 0) return `${team} · ${working} working now`;
  if (ambientRunning > 0) return `${team} · ${ambientRunning} background ${ambientRunning === 1 ? "loop" : "loops"} running`;
  return `${team} · none working now`;
}

export function motionOf({ paused, hidden, reachable, hostCritical, reduced, infraIncident = false }: {
  paused: boolean; hidden: boolean; reachable: boolean; hostCritical: boolean; reduced: boolean;
  /** A storage incident is open (BOSSAPP-1156): the page's own motion stops so the strip's pulse is the one thing that moves. */
  infraIncident?: boolean;
}): MotionMode {
  if (paused || hidden || !reachable || hostCritical || infraIncident) return "none";
  return reduced ? "reduced" : "full";
}

/** Needs you's order. Pure: the refusal at the door first, then decisions, then what stopped
 *  today (split at the viewer's midnight, `today.hours[24].start`, the server's), then the
 *  doctor's recent findings, then setup. Stopped work from before today is one line. */
export function needsOrder(view: CommandCenterView | null, items: AttentionItem[]):
    { lead: AttentionItem[]; olderStopped: AttentionItem[] } {
  const { stopped, decisions, setup } = splitAttention(items);
  const system = items.filter((a) => a.kind === "system_health");
  const r = view?.budgetRefusal;
  const refusalCard: AttentionItem[] = r && !stopped.some((a) => a.kind === "budget_refused") ? [{
    id: "budget:refusal", kind: "budget_refused", title: r.title, detail: r.detail,
    roleKey: null, actions: [], answers: [], decideInline: false,
    fix: { area: "budget", label: "Raise budget" },
  }] : [];
  const midnight = Date.parse(view?.today.hours[24]?.start ?? "");
  const today = (a: AttentionItem) => !Number.isFinite(midnight) || !a.at || Date.parse(a.at) >= midnight;
  return {
    lead: [...refusalCard, ...decisions, ...stopped.filter(today), ...system, ...setup],
    olderStopped: stopped.filter((a) => !today(a)),
  };
}

/** A first-run help row ("Setup: Connect a repository"): what the first-run screen's steps
 *  already say, so it is not drawn twice while there is no project. */
export function isSetupRow(a: AttentionItem): boolean {
  return a.kind === "readiness";
}

/** Agents on a live run's current step, the same missions In flight draws, so a face glows
 *  exactly while its run moves (independent test: Juno worked, her face sat still). */
export function workingOn(missions: { state: string; hops: { kind: string; roleKey?: string | null; state?: string }[] }[]): Set<string> {
  const out = new Set<string>();
  for (const m of missions) {
    if (m.state !== "running") continue;
    for (let i = m.hops.length - 1; i >= 0; i -= 1) {
      const h = m.hops[i];
      if (h.kind === "hop" && h.roleKey) {
        if (h.state === "working" || h.state === "thinking" || h.state === "speaking") out.add(h.roleKey);
        break;
      }
    }
  }
  return out;
}

/** Agents something waits on you for: the face an approval or plan is attributed to. */
export function waitingOn(items: AttentionItem[]): Set<string> {
  return new Set(items.filter((a) => a.kind === "approval" && a.roleKey).map((a) => a.roleKey as string));
}

export type CommandCenterProps = {
  projectId: string;
  orgId?: string;
  actor: string;
  /** The server's first paint (same view the poll reads), or null when it could not be read. */
  initial: CommandCenterView | null;
  /** The same first paint as the API sent it (page.tsx may not import the parser). */
  initialWire?: unknown;
  /** Why the server could not read it. */
  initialError?: string | null;
  /** The server's first paint, STREAMED (page.tsx never awaits it): the page draws at once, the
   *  view shows when this lands, and the poll starts from it (its ETag: the next read a 304). */
  initialWireP?: Promise<ViewSeed> | null;
  /** The zone the server read in (the `boss_tz` cookie, else UTC). */
  tz?: string;
  viewer?: string | null;
  /** Ask BOSS, laid out as the hero composer (page.tsx mounts it). */
  composer?: React.ReactNode;
  /** What you can do here (the full help card) for the `?` popover. */
  help?: React.ReactNode;
  /** The project page's "What should we add?" card is above (BOSSAPP-810): it is where a task is
   *  typed, so the hero drops its own "Describe your first task" box, Ask BOSS stays, closed. */
  startCard?: boolean;
  /** The Factory's apps as the server read them (wire + ETag), or null. */
  initialApps?: { wire: unknown; etag: string | null } | null;
};

/** A panel fed by the view's part (stable while the part is), or null when the API sent none:
 *  the panel then reads for itself. Before any view, the panel waits for it. */
function useFed(view: CommandCenterView | null, key: "apps" | "ambient" | "blockers" | "resources"): { part: unknown } | null {
  const fed = !view || hasPart(view, key);
  const part = view?.parts[key];
  return useMemo(() => (fed ? { part } : null), [fed, part]);
}

/** The last view this tab read, per project (memory only, this document): a soft navigation back
 *  to the Command Center draws it at once while the poll refreshes it. Bounded. */
const KEPT_VIEWS = new Map<string, CommandCenterView>();
function keepView(projectId: string, view: CommandCenterView): void {
  KEPT_VIEWS.delete(projectId);
  KEPT_VIEWS.set(projectId, view);
  while (KEPT_VIEWS.size > 8) KEPT_VIEWS.delete(KEPT_VIEWS.keys().next().value as string);
}

export function CommandCenter({ projectId, orgId, actor, initial: given, initialWire, initialError: givenError = null,
                                initialWireP = null, tz = "UTC", viewer, composer, help, initialApps,
                                startCard = false }: CommandCenterProps) {
  // THE STREAMED FIRST PAINT: until it lands the poll waits (one read, not the server's and the
  // poll's at once); when it does, it is what the page shows and what the poll starts from.
  const [streamed, setStreamed] = useState<ViewSeed | null>(null);
  useEffect(() => {
    if (!initialWireP) return undefined;
    let alive = true;
    initialWireP.then((s) => { if (alive) setStreamed(s); },
                      () => { if (alive) setStreamed({ wire: null, everRan: null, error: null }); });
    return () => { alive = false; };
  }, [initialWireP]);
  const seedOnItsWay = !!initialWireP && streamed === null;
  const initialError = givenError ?? streamed?.error ?? null;
  // THE LAST VIEW FIRST: a Command Center mounting after hydration (a soft navigation back to it)
  // draws the view this tab last read and refreshes it; never before hydration (the server's).
  const [initial] = useState<CommandCenterView | null>(
    () => given ?? (initialWire ? parseCommandCenterView(initialWire) : null)
      ?? (isHydrated() && !initialError ? KEPT_VIEWS.get(projectId) ?? null : null));
  // THE VIEWER'S ZONE: the browser knows it from the first client render (the zone is never
  // drawn, so the server's differing guess is no hydration mismatch), so the view is read in ONE
  // zone, never UTC first and then the viewer's (perf audit 2027-01-01). Remembered in a cookie
  // for the next server paint.
  const [zone] = useState(() => (typeof window === "undefined" ? tz : viewerZone()));
  useEffect(() => {
    if (zone !== tz) {
      try { document.cookie = `${TZ_COOKIE}=${encodeURIComponent(zone)}; path=/; max-age=31536000; samesite=lax`; } catch { /* none */ }
    }
  }, [tz, zone]);
  // A first paint read in another zone still shows at once, but is not the poll's seed: its ETag
  // is another zone's, so the poll reads now rather than a cadence later.
  const [seed] = useState(() => (initial && tz === zone ? initial : null));
  const late = useMemo(() => (streamed?.wire ? parseCommandCenterView(streamed.wire) : null), [streamed]);

  const polled = useCommandCenterView(projectId, seedOnItsWay ? null : zone,
                                      seed ?? (late && tz === zone ? late : null), viewer);
  // THE LAST GOOD VIEW STAYS: a failed read leaves what BOSS last said on screen, dimmed.
  const [view, setView] = useState<CommandCenterView | null>(initial);
  const [readAt, setReadAt] = useState<number | null>(null);
  useEffect(() => {
    if (polled.data) { setView(polled.data); setReadAt(Date.now()); keepView(projectId, polled.data); }
  }, [polled.data, projectId]);
  // The streamed paint is shown unless the poll already answered.
  useEffect(() => { if (late) setView((v) => v ?? late); }, [late]);
  const error = polled.error ?? (view ? null : initialError);
  const reachable = !error && !!view;
  // STILL READING, NOT UNREACHABLE: no view yet and nothing has failed — the server's first paint
  // was time-boxed out (VIEW_FIRST_PAINT_MS) and the poll has not answered. Never "Can't reach
  // BOSS" for a read that is merely on its way.
  const pending = !view && !error;
  // ONE READ FOR THE PAGE (perf audit 2027-01-01): the view carries the panels' parts. Until a
  // view is here the panels wait for it; an API that sends no part leaves that panel to poll.
  const refreshView = polled.refresh;
  const appsFed = useFed(view, "apps");
  const ambientFed = useFed(view, "ambient");
  const resourcesFed = useFed(view, "resources");
  const blockersFed = useFed(view, "blockers");
  const apps = useCcApps(projectId, initialApps ?? (hasPart(initial, "apps") && initial ? { wire: initial.parts.apps, etag: null } : null),
                         useMemo(() => (appsFed ? { part: appsFed.part, refresh: refreshView } : null), [appsFed, refreshView]));
  const ambient = useAmbientToday(projectId, ambientFed);
  const [templatesOpen, setTemplatesOpen] = useState(false);
  // A link to the whole gallery (?templates=all) opens it, so the shelf is drawn for it.
  const [galleryAsked, setGalleryAsked] = useState(false);
  useEffect(() => {
    try { setGalleryAsked(new URL(window.location.href).searchParams.get(GALLERY_PARAM) === "all"); } catch { /* none */ }
  }, []);

  const live = useConsoleLive();
  const visible = useVisible();
  const [reduced, setReduced] = useState(false);
  useEffect(() => { setReduced(reducedMotion()); }, []);
  const hostCritical = !!view?.host.show && view.host.severity === "critical";
  // THE INFRA AGENT'S INCIDENT (BOSSAPP-1156): the critical card above the Now cards, the status
  // line says so (between budget_stopped and host_critical), and the page's motion stops.
  // The view carries it (contract §9); an API without the field yet falls back to the shell's one
  // poll of /incidents/current (useInfraIncident reads the shared provider, never a second poll).
  // The view carries the incident (contract §9): no read of its own unless the API sends none.
  const infra = useInfraIncident(view && view.infraIncident === undefined ? projectId : null);
  const fromView = view?.infraIncident;
  const open = fromView !== undefined ? fromView : infra.incident;
  const infraIncident = open && open.status !== "resolved" ? open : null;
  const motion = motionOf({ paused: !live, hidden: !visible, reachable, hostCritical, reduced, infraIncident: !!infraIncident });
  const host = useHostAdvice(projectId, 60_000, view?.host ?? { show: false });
  // ADMISSION CONTROL (back-pressure): the machine's memory level and what BOSS holds for it.
  const resources = useSystemResources(60_000, resourcesFed);
  // WHAT PARKED WORK WAITS ON (BOSSAPP-1561): one banner per blocker, with since and the fix.
  const blockers = useEnvironmentBlockers(projectId, blockersFed);
  const now = useNow(30_000);

  const status = pending
    ? { key: "loading", text: "Reading what BOSS is doing", tone: "grey" as const, tip: "", paused: !live }
    : withInfraStatus(statusOf(view, reachable, readAt, !live), infraIncident);
  const statusTip = !reachable && error ? `${status.tip}, ${error}` : status.tip;

  const rootRef = useRef<HTMLDivElement>(null);
  // THE LOADING BAR ENDS WHEN THIS IS ON SCREEN: once, when the instance you see has a view.
  const announced = useRef(false);
  useEffect(() => {
    const root = rootRef.current;
    if (announced.current || !view || !root) return undefined;
    const say = () => {
      if (announced.current || root.getClientRects().length === 0) return announced.current;
      announced.current = true;
      announcePainted("overview");
      return true;
    };
    if (say() || typeof ResizeObserver === "undefined") return undefined;
    const watch = new ResizeObserver(() => { if (say()) watch.disconnect(); });
    watch.observe(root);
    return () => watch.disconnect();
  }, [view]);

  // Announced on a change of state, never on a poll.
  const [said, setSaid] = useState("");
  const lastKey = useRef(status.key);
  useEffect(() => {
    if (status.key !== lastKey.current) { lastKey.current = status.key; setSaid(status.text); }
  }, [status.key, status.text]);

  const [helpOpener, setHelpOpener] = useState<HTMLElement | null>(null);
  const helpOpen = helpOpener !== null;
  const helpId = useId();
  const closeHelp = useCallback(() => setHelpOpener(null), []);

  const [gone, setGone] = useState<Set<string>>(new Set());
  useEffect(() => {
    if (!view) return;
    setGone((g) => {
      const ids = new Set(view.attention.map((a) => a.id));
      const next = new Set([...g].filter((id) => ids.has(id)));
      return next.size === g.size ? g : next;
    });
  }, [view]);
  const attention = useMemo(() => (view?.attention ?? []).filter((a) => !gone.has(a.id)), [view, gone]);
  // FIRST RUN REPLACES THE SETUP ROWS (00a-34): with no project yet (the install's untouched
  // bootstrap project is not one), Command Center shows the first-run screen — the same one
  // Projects shows — instead of its own "Finish setup" hero and "Setup:" rows.
  const pxSummary = usePxRead<ProjectsSummary>(PX_PATHS.summary(), parseSummary, { everyMs: 60_000 });
  const noProjects = pxSummary.state === "ready" && !!pxSummary.data && pxSummary.data.items.length === 0;
  const shownAttention = useMemo(() => (noProjects ? attention.filter((a) => !isSetupRow(a)) : attention), [attention, noProjects]);
  const { lead, olderStopped } = needsOrder(view, shownAttention);
  const waiting = useMemo(() => waitingOn(attention), [attention]);
  const working = useMemo(() => new Set<string>(), []);
  const refresh = useCallback(() => { polled.refresh(); if (!appsFed) apps.refresh(); }, [polled, apps, appsFed]);

  const composeRef = useRef<HTMLDetailsElement>(null);
  const [composerOpen, setComposerOpen] = useState(false);
  const startWork = useCallback(() => {
    if (composeRef.current) composeRef.current.open = true;
    setComposerOpen(true);
    const box = document.querySelector<HTMLTextAreaElement>('[data-testid="askboss-input"]');
    box?.scrollIntoView({ block: "center" });
    box?.focus();
  }, []);

  const action = nextAction(view, attention, apps.error ? null : apps.data, reachable, apps.error, pending);
  const sys = { tone: reachable ? "green" : "grey",
                text: reachable ? "BOSS connected" : pending ? "Connecting to BOSS…" : "Can't reach BOSS" };
  const lastWork = view?.pulse?.lastActAt ?? view?.today.lastWorkAt ?? null;
  // WORKING NOW while anything moves (independent test: "last work 22d ago" beside a run
  // that was working): open work on any agent, or a live run that is not stalled.
  const workingNow = !!view && (view.counts.working > 0 || view.missions.some((m) => m.state === "running"));
  const lastWorkWord = workingNow ? "working now" : ago(lastWork, now) ? `last work ${ago(lastWork, now)} ago` : "";
  const firstRun = !!view && !view.today.everRan;
  const appRows = apps.data;
  // NO HISTORY: no app built, no agent step in 14 weeks.
  const fresh = !!view && (view.pulse?.total ?? 0) === 0 && (appRows?.length ?? 0) === 0;
  const proof = proofOf(appRows, view?.counts.agents ?? 0, (view?.teams ?? []).filter((t) => t.members.length).length);

  const nowCards = (
      <div className="cc-now" data-fresh={fresh ? "true" : undefined}>
        <NeedsCard view={view} lead={lead} olderStopped={olderStopped} needsYou={view ? Math.max(0, view.counts.needsYou - (attention.length - shownAttention.length)) : null}
                   projectId={projectId} actor={actor} orgId={orgId} now={now} reachable={reachable} pending={pending}
                   onGone={(id) => setGone((g) => new Set(g).add(id))} onRefresh={refresh} ambient={ambient} />
        <FlightCard view={view} projectId={projectId} actor={actor} orgId={orgId} now={now}
                    onRefresh={refresh} onStart={startWork} />
        <HealthCard view={view} reachable={reachable} orgId={orgId} pending={pending} />
      </div>
  );

  return (
    <div className="cc" ref={rootRef} data-testid="command-center" data-reachable={reachable ? "true" : "false"}
         data-loading={pending ? "true" : undefined} aria-busy={pending || undefined}
         data-stale={reachable || pending ? undefined : "true"} data-motion={motion}>
      {/* The only banner: a critical host, in its own words. */}
      {host.show && host.severity === "critical" ? <HostAdviceBanner advice={host} /> : null}
      <EnvironmentBanners blockers={blockers} />

      {noProjects ? (
        <div className="cc-first-run" data-testid="cc-first-run">
          <FirstRun projectId={projectId} actor={actor} cards={[]} />
        </div>
      ) : null}
      <section className="cc-hero cc-workspace" aria-label="Next action" data-testid="cc-hero" data-next={action.kind}
               hidden={noProjects || undefined}>
        <div className="cc-hero-bg" aria-hidden><div className="cc-aurora" /></div>
        <div className="cc-hero-l">
          <div className="cc-area-name" data-tone={sys.tone} data-key={status.key} data-testid="cc-status" title={statusTip}>
            <span className="cc-dot" data-tone={sys.tone} aria-hidden />
            <span {...(status.key === "unreachable" ? { "data-testid": "cc2-load-error" }
                       : status.key === "loading" ? { "data-testid": "cc2-loading" } : {})}>{sys.text}</span>
            {status.key !== "unreachable" && status.key !== "quiet" ? (
              <><span aria-hidden>·</span><span data-testid="cc-status-text">{status.text}</span></>
            ) : null}
            {lastWorkWord && reachable ? <><span aria-hidden>·</span><span data-testid="cc-last-work">{lastWorkWord}</span></> : null}
            {reachable ? <HeadroomChip view={view?.subscriptions} orgId={orgId} /> : null}
            {reachable ? <ResourcesChip view={resources} orgId={orgId} /> : null}
            {status.paused ? (
              <span className="cc-chip" data-testid="cc-paused" title="Live updates are paused. Press Live in the top bar.">Paused</span>
            ) : null}
            <span className="ag-sr" role="status" aria-live="polite">{said}</span>
            {help ? (
              <div className="cc-help">
                <button type="button" className="cc-help-btn" aria-expanded={helpOpen} aria-haspopup="dialog"
                        aria-controls={helpOpen ? helpId : undefined}
                        aria-label="What you can do here" title="What you can do here" data-testid="cc-help"
                        onClick={(event) => setHelpOpener(helpOpen ? null : event.currentTarget)}>?</button>
                {helpOpener ? <HelpPopover id={helpId} opener={helpOpener} onClose={closeHelp}>{help}</HelpPopover> : null}
              </div>
            ) : null}
          </div>
          {startCard && action.kind === "empty" ? null : <div className="cc-next" data-testid="cc-next-action" data-kind={action.kind}>
            <span className="cc-next-label">{action.kind === "active" ? "Current work" : action.kind === "result" ? "Ready to review" : "Next action"}</span>
            <h1 className="cc-headline" data-user-text>{action.title}</h1>
            <p className="cc-next-detail" data-user-text>{action.detail}</p>
            {action.patch ? <Go className="cc-btn primary" patch={action.patch} orgId={orgId}
              testId="cc-next-go">{action.label}</Go> : action.label ? (
              <button type="button" className="cc-btn primary" data-testid="cc-next-go" onClick={refresh}>{action.label}</button>
            ) : null}
          </div>}
          <details className="cc-compose-disclosure" ref={composeRef} open={!startCard && action.kind === "empty"} data-testid="cc-compose-disclosure"
                   onToggle={(e) => setComposerOpen((e.currentTarget as HTMLDetailsElement).open)}>
            <summary>{startCard ? "Ask BOSS" : action.kind === "empty" ? "Your task" : "Describe another task"}</summary>
          <div className="cc-compose" id="cc-compose">
            {/* Keyed: it is an element the server page made, rendered here among siblings. */}
            <ComposerShownContext.Provider value={composerOpen || (!startCard && action.kind === "empty")}>
              <React.Fragment key="composer">{composer}</React.Fragment>
            </ComposerShownContext.Provider>
            {firstRun ? <OnboardingHelpRows onMore={(opener) => setHelpOpener(opener)} expanded={helpOpen} controls={helpId} /> : null}
          </div>
          </details>
        </div>
      </section>

      <ReturningBrief view={view} projectId={projectId} orgId={orgId} viewer={viewer ?? actor}
                      reachable={reachable} visible={visible} container={rootRef} />
      {infraIncident ? <InfraCriticalCardView incident={infraIncident} projectId={projectId} actor={actor} orgId={orgId} sample={infra.sample} /> : null}
      {nowCards}
      <AgentsAtWorkCard view={ambient} orgId={orgId} />
      <AppsShelf apps={appRows} attention={attention} orgId={orgId} projectId={projectId} actor={actor}
                 openApp={pxSummary.data?.items.find((c) => c.id === projectId)?.app ?? null} />
      <details className="cc-secondary" data-testid="cc-template-details"
               onToggle={(e) => setTemplatesOpen((e.currentTarget as HTMLDetailsElement).open)}>
        <summary title="Ideas start a new app; connectors add a capability such as sign-in or payments to any app">Ideas and connectors</summary>
        {/* BOTH KINDS, GROUPED: the briefs (a whole app) and the app connectors (code templates
            such as login-oauth or Stripe), which were only under New build › From a template. */}
        {/* Read only once opened: a closed section fetches nothing (console latency budget). */}
        {templatesOpen || galleryAsked ? <TemplatesShelf /> : null}
        {templatesOpen ? <ConnectorsShelf projectId={projectId} /> : null}
      </details>
      {view ? (
        <details className="cc-secondary" data-testid="cc-team-details">
          <summary>{teamSummary(view.counts.agents, view.counts.working, reachable, ambient?.counts.running ?? 0)}</summary>
          <p className="cc-secondary-note">What each agent is doing now.</p>
          <Proof n={proof} orgId={orgId} />
          <TeamGrid teams={view.teams} agents={view.agents} waiting={waiting} working={working} orgId={orgId}
                    still={motion !== "full"} />
        </details>
      ) : null}
      {fresh ? null : (
        <PulseRow pulse={view?.pulse ?? null} week={view?.week ?? null} prsOpen={proof ? proof.prs : null}
                  now={now} orgId={orgId} />
      )}
    </div>
  );
}
