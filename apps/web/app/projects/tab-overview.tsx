"use client";

/**
 * OVERVIEW (screen 4, contract §2): the journey, Needs you, four tiles (open work, running, staging
 * health, cost), the captain card, recent work, what's next, try it, this week. Every tile, row
 * and node is a link: in place (a drawer) or to the tab that holds it.
 */
import { needsYouCount } from "../../lib/work-tasks";
import React, { useState } from "react";
import {
  AppWindow, ArrowRight, BookOpen, CaretDown, CaretRight, ChatCircleDots, ClockCounterClockwise, Coins, Globe, HandWaving, Heartbeat, Key, Kanban, Lightbulb,
  Lightning, MapTrifold, Path, PencilSimple, SteeringWheel, Info, GearSix, Bug, Ticket, Sparkle, Warning,
  type Icon,
} from "@phosphor-icons/react";

import { GatedButton } from "../../components/gated";
import { useGuardedCall } from "../../components/identity/identity-provider";
import { enc, idPost, IdentityError, refusalSentence } from "../../lib/identity/api";
import { withConsent } from "../../lib/identity/consent";
import { KIND_WORDS, WORK_ORDER, WORK_WORDS, navigateTo, needsYouCards, pageV2, pxHref, runName, runStatus, waitingSinceWords, runAccept, startOnboarding, workWhen, writePxUrl, type NextItem, type WorkItem } from "../../lib/project-experience";
import { Empty, Face, Flow, HEALTH_WORD, Ico, Journey, PxLink, REC_KIND_WORDS, Ring, Said, Spark, Stations, Tag, Timeline, Cost, CardFailed } from "./kit";
import { notifyChanged } from "../changed";
import { DemoLoginRow } from "./tab-settings";
import { P95_SOURCE, p95Words } from "./tab-deployments";
import { whenLocal } from "../../lib/local-time";
import type { PxCtx } from "./project-page";
import { StartedCards } from "./started-cards";
import { ChangeLink } from "../change-link";
import { changeRef } from "../../lib/repo-links";
import { GitHubWait } from "../../components/github-wait";
import { ExtensionSlots } from "../extension-frame";
import { addFeaturePatch } from "../../lib/compose-links";
import { YourAppCard } from "./your-app";
import { AboutCard } from "./about-app";
import { BuildChip, ChangeButton, LastGoodRunCard } from "./run-cards";
import { PreviewHero } from "./preview-hero";

/** Each Needs-you card's icon, by what it asks. */
/** Where a What's-next item came from, in words and an icon. */
const SOURCE_WORDS: Record<string, { word: string; icon: Icon }> = {
  roadmap: { word: "Roadmap", icon: MapTrifold }, ticket: { word: "Open issue", icon: Ticket }, bug: { word: "Bug", icon: Bug },
  ci: { word: "Failing CI", icon: Warning },
};
const NEXT_KIND_WORDS: Record<string, string> = {
  ...REC_KIND_WORDS,
  feature: "Feature", test_gap: "Test gap", incident_hotspot: "Incident hotspot", alert_gap: "Alert gap", bug: "Bug", ticket: "Ticket", chore: "Chore",
  security: "Security", dependency: "Dependency", performance: "Performance", docs: "Docs",
};

/** What each crew member does, in one word (screen 04's crew row). */
const CREW_VERB: Record<string, string> = {
  product_manager: "Plans", planner: "Plans", engineer: "Builds", software_engineer: "Builds", builder: "Builds", qa: "Tests", qa_engineer: "Tests",
  sre: "Deploys", devops: "Deploys", chief_of_staff: "Ranks", architect: "Designs", chief_architect: "Designs", security: "Secures",
  security_reviewer: "Secures", adversarial_reviewer: "Reviews", reviewer: "Reviews", designer: "Designs", engineering_captain: "Captains",
};

const WORK_TONE: Record<string, string> = { running: "var(--teal)", stalled: "color-mix(in srgb, var(--ink) 45%, var(--surface-3))", needs_you: "var(--ink)", planned: "var(--quiet)", done: "var(--green)", failed: "var(--red)" };

/** Visible staging health reason. A blank reason is nothing. */
export function stagingHealthReasonSentence(reason: string | null | undefined): string | null {
  const trimmed = reason?.trim() ?? "";
  return trimmed ? trimmed : null;
}

/** A sentence over six words is a paragraph; shorter text is a span. */
function StagingHealthReason({ reason }: { reason: string | null | undefined }) {
  const sentence = stagingHealthReasonSentence(reason);
  if (!sentence) return null;
  const long = sentence.split(/\s+/).filter(Boolean).length > 6;
  return long ? <p>{sentence}</p> : <span>{sentence}</span>;
}

/** Beside the staging tile's p95 number: where that number was measured. The long sentence stays on the number's title. */
export function StagingP95Source({ p95_ms, p95_source }: { p95_ms: number | null; p95_source?: string | null }) {
  if (p95_ms === null || p95_ms === undefined) return null;
  const words = p95_source === "app" ? "From the app's requests." : p95_source === "probe" ? "From health probes." : null;
  if (words === null) return null;
  return <span className="px-faint" style={{ fontSize: ".58rem", marginLeft: 6 }} data-testid="px-tile-staging-p95-source">{words}</span>;
}

/** 04-15 the cost delta tag: green when the week costs less than last week, red when more, and
 *  "first week" (idle) when last week cost nothing, so there is no % to show. */
function CostDelta({ pct, first, what }: { pct: number | null; first?: boolean; what: string }) {
  if (pct !== null) return <Tag tone={pct <= 0 ? "green" : "red"} title={what}>{pct > 0 ? "+" : "−"}{Math.abs(pct)}%</Tag>;
  return first ? <Tag tone="idle" title="Nothing was spent last week, so there is no change to show">first week</Tag> : null;
}

function goHref(ctx: PxCtx, href: string, fallback: () => void) {
  // A contract href that names this page's own tab switches in place; anything else navigates.
  try {
    if (href && /^https?:\/\//.test(href)) { window.open(href, "_blank", "noopener,noreferrer"); return; }
    if (href) {
      const p = new URLSearchParams(href.slice(href.indexOf("?") + 1));
      if (p.get("area") === "project" && (!p.get("project_id") || p.get("project_id") === ctx.projectId)) {
        const drawer = p.get("drawer");
        ctx.tab((p.get("tab") as never) ?? "overview", drawer ? { drawer } : {});
        return;
      }
      navigateTo(pxHref(href));
      return;
    }
  } catch { /* fall through */ }
  fallback();
}


function AwaitingConsentCard({ ctx, accept }: { ctx: PxCtx; accept: NonNullable<PxCtx["overview"]["project"]["awaiting_consent"]> }) {
  const guarded = useGuardedCall();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const start = async () => {
    setBusy(true); setError("");
    try {
      await guarded("Start the project.", () => withConsent(() => idPost(accept.href || `/v1/projects/${enc(ctx.projectId)}/factory/resume`, accept.body)));
      ctx.refreshOverview?.();
      ctx.refreshWork();
    } catch (e) {
      setError(e instanceof IdentityError && e.code === "step_up_cancelled" ? "Not started: you cancelled the check."
        : e instanceof IdentityError && e.body.error === "consent_required" ? "Not started: the agents need your consent first."
        : refusalSentence(e));
    } finally { setBusy(false); }
  };
  return (
    <section className="px-card" data-you aria-labelledby="px-ov-consent-h" data-testid="px-ov-awaiting-consent">
      <div className="px-card-h">
        <Ico icon={Key} c="amber" />
        <h2 id="px-ov-consent-h">Waiting for your consent</h2>
        <Tag tone="amber">Easy Mode</Tag>
      </div>
      <p className="px-faint" style={{ margin: "0 0 10px" }}>
        This project was created and waits for your consent to the agents before its build starts.
      </p>
      <GatedButton permission="workflow_run:start" projectId={ctx.projectId} className="px-btn" data-kind="primary"
                   disabled={busy} data-testid="px-ov-consent-start" onClick={() => void start()}>
        {busy ? "Starting…" : "Waiting for your consent — Start"}
      </GatedButton>
      {error ? <p role="alert" className="px-faint" style={{ margin: "8px 0 0" }} data-testid="px-ov-consent-error">{error}</p> : null}
    </section>
  );
}


export function OverviewTab({ ctx }: { ctx: PxCtx }) {
  const ov = ctx.overview;
  const t = ov.tiles;
  // ONE count with the Work tab's badge and its Needs-you group (lib needsYouCards).
  const needCount = needsYouCount(needsYouCards(ov.needs_you, ov.project.stage === "onboarding" ? ctx.onboarding ?? null : null, ctx.work?.items ?? []), ctx.work?.items);
  // EACH CARD LOADS OR FAILS ON ITS OWN (04 states): a card BOSS couldn't read this time says
  // "Couldn't load · Retry" inside itself; every other card still shows.
  const failed = (card: string) => (ov.errors?.[card]
    ? <CardFailed card={card} why={ov.errors[card]} onRetry={ctx.refreshOverview} /> : null);
  // EACH PART ONCE (BOSSAPP-1575): the old page and the new one arrange the same cards.
  const journeyCard = (<>
      {ov.journey.length || ov.errors?.journey ? (
        <section className="px-card" aria-labelledby="px-ov-j">
          <div className="px-card-h"><Ico icon={Path} c="teal" /><h2 id="px-ov-j">Journey</h2>
            <a className="px-more" href="#" title="Each stage opens what happened there" onClick={(e) => { e.preventDefault(); ctx.open("stage", "how"); }}>How it works <Info size={11} /></a></div>
          {failed("journey") ?? <Journey nodes={ov.journey} onOpen={(n) => goHref(ctx, n.href, () => ctx.open("stage", n.key))} />}
        </section>
      ) : null}
  </>);
  const aboutCard = (<>
      {failed("about") ?? (ov.about ? <AboutCard about={ov.about} /> : null)}
  </>);
  const tilesGrid = (<>
      <div className="px-grid px-g4" data-testid="px-tiles">
        <Tile label="Open work" icon={Kanban} c="blue" testid="px-tile-work" onClick={() => goHref(ctx, t.open_work?.href ?? "", () => ctx.tab("work"))}>
          {failed("tile_work") ?? <>
          <span className="px-num">{t.open_work?.count ?? ctx.work?.items.filter((w) => w.state !== "done").length ?? 0}</span>
          {t.open_work ? <WorkBar by={t.open_work.by_state} /> : null}</>}
        </Tile>
        <Tile label="Running" icon={Lightning} c="teal" testid="px-tile-running"
              onClick={() => (t.running?.current?.id ? ctx.open("work", t.running.current.id)
                : t.running?.failed?.id ? ctx.open("work", t.running.failed.id) : goHref(ctx, t.running?.href ?? "", () => ctx.tab("work")))}>
          {failed("tile_running") ?? (t.running?.current ? (
            <div className="px-row">
              <Ring pct={t.running.current.progress[1] ? (100 * t.running.current.progress[0]) / t.running.current.progress[1] : 30} tone="teal"
                    label={`${t.running.current.progress[0]} of ${t.running.current.progress[1]} steps`}>
                {t.running.current.progress[1] ? `${t.running.current.progress[0]}/${t.running.current.progress[1]}` : "…"}</Ring>
              <div style={{ minWidth: 0 }}>
                <div className="px-ell" style={{ color: "var(--teal)", fontWeight: 600 }}>{t.running.current.label}</div>
                <div className="px-row px-faint" style={{ fontSize: ".58rem" }}>
                  {t.running.current.agent ? <Face agent={t.running.current.agent} size={18} state="working" /> : null}
                  <span>{t.running.current.sub || t.running.current.agent?.name}</span></div>
              </div>
            </div>
          ) : t.running?.failed ? (
            // NOTHING RUNNING BECAUSE THE LAST BUILD FAILED: said, in red, with its reason.
            <div style={{ minWidth: 0 }} data-testid="px-tile-running-failed">
              <div className="px-row" style={{ color: "var(--red)", fontWeight: 600 }}><Warning size={13} aria-hidden /> {t.running.failed.word ? `Last: ${t.running.failed.word.toLowerCase()}` : "Last build failed"}</div>
              <div className="px-ell px-faint" style={{ fontSize: ".58rem" }} title={t.running.failed.reason}>{t.running.failed.label} · {t.running.failed.reason}</div>
            </div>
          ) : <span className="px-faint">Nothing running</span>)}
        </Tile>
        <Tile label="Staging" icon={Heartbeat} c="green" testid="px-tile-staging" onClick={() => goHref(ctx, t.staging?.href ?? "", () => ctx.tab("health"))}>
          {failed("tile_staging") ?? (t.staging ? (
            <>
              <div className="px-row">
                <Ring pct={t.staging.uptime_pct ?? 0} tone={t.staging.health === "healthy" ? "green" : t.staging.health === "down" ? "red" : "amber"} label={`Uptime ${t.staging.uptime_pct ?? "unknown"}%`}>
                  {t.staging.uptime_pct ?? "—"}</Ring>
                <div><div style={{ color: `var(--${t.staging.health === "healthy" ? "green" : t.staging.health === "down" ? "red" : t.staging.health === "degraded" ? "amber" : "muted"})`, fontWeight: 600 }}
                           title={t.staging.health_reason || undefined} data-testid="px-tile-staging-health">{HEALTH_WORD[t.staging.health]}</div>
                  <StagingHealthReason reason={t.staging.health_reason} />
                  {t.staging.p95_ms !== null ? <span className="px-mono px-faint" style={{ fontSize: ".58rem" }} title={P95_SOURCE[t.staging.p95_source ?? ""] ?? undefined} data-testid="px-tile-staging-p95">{p95Words(t.staging.p95_ms, t.staging.window)}</span> : null}
                  <StagingP95Source p95_ms={t.staging.p95_ms} p95_source={t.staging.p95_source} /></div>
              </div>
              <Spark series={t.staging.series} tone="green" label="Staging latency, last 24 hours" />
            </>
          ) : <span className="px-faint">Not deployed</span>)}
        </Tile>
        <Tile label="Cost · week" icon={Coins} c="violet" testid="px-tile-cost" onClick={() => goHref(ctx, t.cost_week?.href ?? "?area=budget", () => ctx.tab("settings", { section: "autonomy" }))}>
          {failed("tile_cost") ?? (t.cost_week ? (
            <>
              {t.cost_week.on_subscription ? (
                <>
                  <div className="px-row"><span className="px-num" style={{ color: "var(--teal)" }}>$0</span><Tag tone="green" title="Runs on your model subscription: no money spent this week">On subscription</Tag>
                    <CostDelta pct={t.cost_week.list_delta_pct ?? null} first={t.cost_week.first_week} what="List price against last week" /></div>
                  <Spark series={t.cost_week.list_series ?? []} fill label="List price per day this week" />
                  <small className="px-faint">≈ ${(t.cost_week.list_usd ?? 0).toFixed(2)} at list price{t.cost_week.cap_usd ? ` · 0% of $${t.cost_week.cap_usd} cap` : ""}</small>
                </>
              ) : (
                <>
              <div className="px-row"><span className="px-num" style={{ color: "var(--teal)" }}>${t.cost_week.usd.toFixed(2)}</span>
                <CostDelta pct={t.cost_week.delta_pct} first={t.cost_week.first_week} what="Against last week" /></div>
              <Spark series={t.cost_week.series} fill label="Cost per day this week" />
              {t.cost_week.cap_usd ? <small className="px-faint" data-testid="px-tile-cost-cap">{t.cost_week.cap_pct ?? Math.round((100 * t.cost_week.usd) / t.cost_week.cap_usd)}% of ${t.cost_week.cap_usd} cap</small>
                : <small className="px-faint" data-testid="px-tile-cost-cap">No weekly cap set</small>}
                </>
              )}
            </>
          ) : <span className="px-faint">No spend yet</span>)}
        </Tile>
      </div>
  </>);
  const extensions = (<>
      <ExtensionSlots type="project_panel" projectId={ctx.projectId} cardClass="px-card" titleClass="px-card-h" />
  </>);
  const needsCard = (<>
          <section className="px-card" aria-labelledby="px-ov-ny" data-testid="px-ov-needs">
            {/* NEEDS YOU ONCE PER SCREEN (operator 2026-11-21): the list lives in Work's Needs-you
                group; the Overview says how many and links there — it never repeats the items. */}
            <div className="px-card-h"><Ico icon={HandWaving} /><h2 id="px-ov-ny">Needs you</h2><span className="px-nbadge">{needCount}</span></div>
            {failed("needs_you") ?? (needCount ? (
              <a className="px-ov-needs-link" href={pxHref(`?project_id=${encodeURIComponent(ctx.projectId)}&area=project&tab=work`)} data-testid="px-ov-needs-open"
                 onClick={(e) => { if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return; e.preventDefault(); openNeedsGroup(ctx); }}>
                {needCount === 1 ? "1 item waits" : `${needCount} items wait`} on you <span className="px-faint">· open them in Work</span> <ArrowRight size={11} aria-hidden /></a>
            ) : <Empty icon={HandWaving} tone="green" title="All clear" line="Nothing is waiting on you. Helm asks here when it needs a person." />)}
            {/* EXPIRED BUT STILL ANSWERABLE: never counted, never hidden — one quiet link to
                Approvals' Expired view (the old bar above the tabs carried it on every screen). */}
            {ov.still_answerable ? (
              <a className="px-faint" href={pxHref(ov.still_answerable.href)} data-testid="px-ov-needs-older" style={{ display: "block", marginTop: "0.25rem", fontSize: "var(--fs-meta)" }}
                 title="Their deadline passed with nothing applied; you can still answer them in Approvals">
                {ov.still_answerable.count} older · {waitingSinceWords(ov.still_answerable.since)}</a>
            ) : null}
            {/* WAITING FOR GITHUB (BOSSAPP-922): an FYI, not a card — BOSS pushes it on its own,
                so it is never counted in the badge and has no button. */}
            {(ov.github_waits ?? []).map((g) => (
              <div key={`gw-${g.id}`} className="px-ny px-ny-fyi" data-testid={`px-ov-gw-${g.id}`}>
                <span className="px-ny-ico px-ny-ico-fyi" aria-hidden>i</span>
                <div className="px-ny-b">
                  <button type="button" className="px-wk-t" onClick={() => ctx.open("work", g.id)}>{g.label}</button>
                  <GitHubWait nextAt={g.next_at} compact />
                </div>
              </div>
            ))}
          </section>
  </>);
  const recentCard = (<>
          <section className="px-card" aria-labelledby="px-ov-rw">
            <div className="px-card-h"><Ico icon={Kanban} c="blue" /><h2 id="px-ov-rw">{pageV2(ov) ? "Latest activity" : "Recent work"}</h2>
              <a className="px-more" href="#" onClick={(e) => { e.preventDefault(); ctx.tab("work"); }} data-testid="px-ov-all-work"
                 title="Every piece of work on this project, in the Work tab">All work <ArrowRight size={11} aria-hidden /></a></div>
            {failed("recent_work") ?? (ov.recent_work.length ? (pageV2(ov)
              // W1 ⑤: a timeline — what happened, who, when — with each title whole (P-12).
              ? <ol className="px-act" data-testid="px-ov-activity">{ov.recent_work.map((w) => <ActivityRow key={w.id} w={w} ctx={ctx} />)}</ol>
              : <div>{ov.recent_work.map((w) => <MiniRow key={w.id} w={w} ctx={ctx} />)}</div>)
              : <Empty icon={Kanban} title="No work yet" line="Describe a feature or a bug and the crew takes it from there.">
                  <button type="button" className="px-btn" data-kind="primary" title="Describe a change; BOSS builds it (N)"
                          onClick={() => ctx.newWork ? ctx.newWork() : ctx.tab("work", addFeaturePatch({ projectId: ctx.projectId }))}><PencilSimple size={13} weight="bold" aria-hidden /> {pageV2(ov) ? "Change" : "New work"}</button></Empty>)}
          </section>
  </>);
  const weekCard = (<>
          {ov.week.length || ov.errors?.week ? (
            <section className="px-card px-hide-phone" aria-labelledby="px-ov-wk">
              <div className="px-card-h"><Ico icon={ClockCounterClockwise} c="blue" /><h2 id="px-ov-wk">This week</h2></div>
              {failed("week") ?? <Timeline points={ov.week} testid="px-ov-week" onOpen={(i) => goHref(ctx, ov.week[i].href, () => undefined)} />}
            </section>
          ) : null}
  </>);
  const tryItCard = (<>
          {ov.try_it && (ov.try_it.url || ov.try_it.demo_logins.length || ov.errors?.try_it) ? (
            <section className="px-card" aria-labelledby="px-ov-try" data-testid="px-ov-try">
              <div className="px-card-h"><Ico icon={Key} c="green" /><h2 id="px-ov-try">Try it</h2>
                <a className="px-more" href="#" data-testid="px-ov-try-settings" onClick={(e) => { e.preventDefault(); ctx.tab("settings", { section: "demo_logins" }); }}><GearSix size={11} aria-hidden /> Settings</a></div>
              {failed("try_it")}
              {ov.try_it.url ? (
                <div className="px-row" style={{ fontSize: ".64rem" }}><Globe size={13} aria-hidden /><span className="px-faint" style={{ width: 54 }}>URL</span>
                  <a className="px-mono" href={ov.try_it.url} target="_blank" rel="noreferrer noopener" data-testid="px-ov-try-url">{ov.try_it.url.replace(/^https?:\/\//, "")} ↗</a></div>
              ) : null}
              {ov.try_it.demo_logins.map((d) => <DemoLoginRow key={d.user} projectId={ctx.projectId} login={{ label: d.label, value: d.user, sub: "", reveal: d.reveal, href: "" }} compact />)}
            </section>
          ) : null}
  </>);
  if (pageV2(ov)) {
    return <OverviewHome ctx={ctx} parts={{ journeyCard, aboutCard, tilesGrid, extensions, needsCard, recentCard, weekCard, tryItCard }} />;
  }
  return (
    <div className="px-stack" data-testid="px-overview">
      {/* Right after Create and start (Add a project v2): the first stage, the PRD first. */}
      <StartedCards ctx={ctx} />
      {ov.project.awaiting_consent ? <AwaitingConsentCard ctx={ctx} accept={ov.project.awaiting_consent} /> : null}
      {journeyCard}

      {/* ABOUT THIS APP: what the project is — its spec's summary, criteria and approval. */}
      {aboutCard}

      {/* YOUR APP: the app, always one press away (asleep wakes on Open app). */}
      {ov.app ? <YourAppCard app={ov.app} projectId={ctx.projectId} actor={ctx.actor} onStarted={ctx.refreshOverview} /> : null}

      {tilesGrid}

      {/* Extensions' project panels (boss.extension/v1 ui.slot.register), each in a sandboxed frame. */}
      {extensions}

      <div className="px-split">
        <div className="px-stack">
          {needsCard}

          {recentCard}

          {weekCard}
        </div>

        <div className="px-stack">
          <CaptainCard ctx={ctx} />
          <NextCard ctx={ctx} />
          {tryItCard}
        </div>
      </div>
    </div>
  );
}

function Tile({ label, icon, c, children, onClick, testid }: { label: string; icon: typeof Kanban; c: "blue" | "teal" | "green" | "violet"; children: React.ReactNode; onClick: () => void; testid: string }) {
  return (
    <button type="button" className="px-card" data-link data-testid={testid} onClick={onClick}
            style={{ textAlign: "left", font: "inherit", color: "inherit", display: "flex", flexDirection: "column", gap: 8 }}>
      <span className="px-row"><Ico icon={icon} c={c} /><span className="px-lbl">{label}</span><span className="px-spacer" /><CaretRight size={12} className="px-faint" aria-hidden /></span>
      {children}
    </button>
  );
}

function WorkBar({ by }: { by: Record<string, number> }) {
  const total = Object.values(by).reduce((x, y) => x + y, 0) || 1;
  return (
    <>
      <span className="px-bar" role="img" aria-label={WORK_ORDER.filter((k) => by[k]).map((k) => `${by[k]} ${WORK_WORDS[k]}`).join(", ")}>
        {WORK_ORDER.filter((k) => by[k]).map((k) => <span key={k} style={{ width: `${(100 * by[k]) / total}%`, background: WORK_TONE[k] }} />)}
      </span>
      <span className="px-row px-wrap px-mono" style={{ fontSize: ".56rem", gap: 8 }} aria-hidden>
        {WORK_ORDER.filter((k) => by[k]).map((k) => <span key={k} className="px-row" style={{ gap: 3 }}><span className="px-dot" style={{ background: WORK_TONE[k] }} />{by[k]}</span>)}
      </span>
    </>
  );
}

/** What happened to a piece of work, in a word: THE status Runs says (lib runStatus, P-6), with a
 *  finished change's PR named. */
export function activityWord(w: WorkItem): string {
  if (w.resolved) return w.resolved.words;
  if (w.replaced_by) return "Replaced by a later build";
  const st = runStatus(w);
  if (st.key === "done") return w.links.pr ? `${changeRef(w.links.pr.external_url, w.links.pr.number)} ${w.links.merged_pr ? "merged" : "opened"}` : "Done";
  return st.line;
}

/** W1 ⑤: one line of the timeline — the dot, the work's whole name (two lines at most), then
 *  what happened · who · when. The row opens the same work drawer as before. */
function ActivityRow({ w, ctx }: { w: WorkItem; ctx: PxCtx }) {
  const setup = w.kind === "setup" && w.source === "onboarding";
  const open = () => (setup ? writePxUrl({ drawer: "onboarding" }) : ctx.open("work", w.id));
  const name = runName(w);
  const who = w.agents.map((a) => a.name).slice(0, 2).join(", ");
  return (
    <li className="px-act-row" data-s={w.state} data-testid={`px-ov-work-${w.id}`}>
      <span className="px-dot" data-s={w.replaced_by || w.resolved ? undefined : w.state === "running" ? "now" : w.state === "needs_you" || w.state === "stalled" ? "you" : w.state === "failed" ? "bad" : w.state === "done" ? "done" : undefined} aria-hidden />
      <span className="px-act-b">
        <button type="button" className="px-act-t" title={`${name} — opens the work`} onClick={open} data-testid={`px-ov-activity-open-${w.id}`}>{name}</button>
        <span className="px-act-sub">
          <span data-testid={`px-ov-activity-word-${w.id}`} data-s={w.state} data-status={runStatus(w).key} title={runStatus(w).title}>{activityWord(w)}</span>
          {who ? <span className="px-row" style={{ gap: 4 }} title={`Who: ${w.agents.map((a) => a.name).join(", ")}`}>{w.agents[0] ? <Face agent={w.agents[0]} size={14} /> : null}{who}</span> : null}
          {workWhen(w) ? <span className="px-mono">{workWhen(w)}</span> : null}
          <Cost usd={w.cost_usd} list={w.list_usd} />
        </span>
      </span>
    </li>
  );
}

function MiniRow({ w, ctx }: { w: WorkItem; ctx: PxCtx }) {
  // The onboarding agent's run is a piece of work too (05-27): its own drawer, its own mini flow.
  const setup = w.kind === "setup" && w.source === "onboarding";
  const open = () => (setup ? writePxUrl({ drawer: "onboarding" }) : ctx.open("work", w.id));
  return (
    <div className="px-wk px-ov-wk" data-s={w.state} data-testid={`px-ov-work-${w.id}`} data-replaced={w.replaced_by ? "" : undefined}
         onClick={open}>
      <span className="px-dot" data-s={w.replaced_by || w.resolved ? undefined : w.state === "running" ? "now" : w.state === "needs_you" || w.state === "stalled" ? "you" : w.state === "failed" ? "bad" : w.state === "done" ? "done" : undefined} aria-hidden />
      <span style={{ minWidth: 0 }}>
        <button type="button" className="px-wk-t px-ell" style={{ display: "block", maxWidth: "100%" }} title={w.detail || w.label} onClick={(e) => { e.stopPropagation(); open(); }}>{w.label}</button>
        <span className="px-wk-sub"><span>{w.resolved ? <span className="px-faint" data-testid={`px-ov-resolved-${w.id}`}>{w.resolved.words}</span> : w.replaced_by ? <span className="px-faint" data-testid={`px-ov-replaced-${w.id}`} title={`Replaced by ${w.replaced_by.label || "a later build"}`}>Replaced by a later build</span> : w.state === "failed" ? <b className="px-wk-failed" data-testid={`px-ov-failed-${w.id}`}>Failed</b> : w.state === "stalled" ? <span data-testid={`px-ov-status-${w.id}`} title={runStatus(w).title}>{runStatus(w).line}</span> : w.links.pr ? <ChangeLink url={w.links.pr.external_url} number={w.links.pr.number} icon={false} className="px-linkbtn" merged={w.state === "done"} testid={`px-ov-pr-${w.id}`} /> : KIND_WORDS[w.kind] ?? w.kind}</span>{workWhen(w) ? <span className="px-mono">{workWhen(w)}</span> : null}
          <Cost usd={w.cost_usd} list={w.list_usd} /></span>
      </span>
      {/* 04 at 390: the station strip stays (wireframe .wk-row > .st); faces and the chevron go. */}
      <span className="px-ov-wk-st" data-flow={w.flow.length ? "" : undefined}>{w.flow.length ? <Flow nodes={w.flow.map((f) => ({ label: f.label, state: f.state, type: f.state }))} /> : <Stations stages={w.stages} />}</span>
      <span className="px-hide-phone"><FacesInline w={w} /></span>
      <CaretRight size={12} className="px-faint px-hide-phone" aria-hidden />
    </div>
  );
}
function FacesInline({ w }: { w: WorkItem }) {
  return <span className="px-faces">{w.agents.slice(0, 3).map((a, i) => <Face key={`${a.name}-${i}`} agent={a} size={20} state={w.state === "running" && i === w.agents.length - 1 ? "working" : "idle"} />)}</span>;
}

/** An action from the contract: in-page hrefs switch tab, others navigate, external ones open a tab. */
export function ActionButton({ ctx, label, href, amber, testid }: { ctx: PxCtx; label: string; href: string; amber?: boolean; testid?: string }) {
  if (/^https?:\/\//.test(href)) {
    return <a className="px-btn" data-kind={amber ? "amber" : undefined} data-size="s" href={href} target="_blank" rel="noreferrer noopener" data-testid={testid}>{label} ↗</a>;
  }
  return <button type="button" className="px-btn" data-kind={amber ? "amber" : undefined} data-size="s" data-testid={testid}
                 onClick={() => goHref(ctx, href, () => undefined)} disabled={!href}>{label}</button>;
}

function CaptainCard({ ctx }: { ctx: PxCtx }) {
  const c = ctx.overview.captain;
  if (ctx.overview.errors?.captain) {
    return (
      <section className="px-card" aria-labelledby="px-ov-cap" data-testid="px-ov-captain">
        <div className="px-card-h"><Ico icon={SteeringWheel} c="blue" /><h2 id="px-ov-cap">Captain</h2></div>
        <CardFailed card="captain" why={ctx.overview.errors.captain} onRetry={ctx.refreshOverview} />
      </section>
    );
  }
  if (!c) {
    return (
      <section className="px-card" aria-labelledby="px-ov-cap">
        <div className="px-card-h"><Ico icon={SteeringWheel} c="blue" /><h2 id="px-ov-cap">Captain</h2></div>
        <Empty icon={SteeringWheel} title="No captain yet" line="A captain owns this project: it onboards it, plans the work and answers for it.">
          <button type="button" className="px-btn" onClick={() => ctx.tab("settings", { section: "captain" })}>Choose a captain</button>
          <button type="button" className="px-btn" onClick={() => ctx.ask()}><ChatCircleDots size={13} /> Ask BOSS</button>
        </Empty>
      </section>
    );
  }
  return (
    <section className="px-card" aria-labelledby="px-ov-cap" data-testid="px-ov-captain">
      <div className="px-card-h"><Ico icon={SteeringWheel} c="blue" /><h2 id="px-ov-cap">Captain</h2>
        <a className="px-more" href="#" data-testid="px-ov-captain-change" title="Hand the project to another captain" onClick={(e) => { e.preventDefault(); ctx.tab("settings", { section: "captain" }); }}>Change</a></div>
      <div className="px-cap">
        <Face agent={c} size={48} state={c.status ? "working" : "idle"} standalone />
        <div style={{ minWidth: 0 }}>
          <div className="px-row"><span className="px-cap-name">{c.name}</span><Tag tone="blue">{c.role_key === "engineering_captain" ? "Engineering Captain" : "Captain"}</Tag></div>
          {c.status ? <div className="px-cap-now"><span className="px-dot" data-s="now" aria-hidden />{c.status}</div> : null}
        </div>
      </div>
      <div className="px-row px-wrap" style={{ marginTop: 12 }}>
        <button type="button" className="px-btn" data-kind="primary" data-testid="px-ov-ask" onClick={() => ctx.ask()}><ChatCircleDots size={13} /> Ask {c.name}</button>
        <button type="button" className="px-btn" data-testid="px-ov-plan-week" onClick={() => ctx.ask("Plan next week for this project.")}><MapTrifold size={13} /> Plan next week</button>
      </div>
      {c.squad.length || c.ranker ? (
        <div className="px-crew" data-testid="px-ov-crew">
          {/* 04-34 the label and its tooltip read the ONE verb the engine gives (`role`). */}
          {[...c.squad, ...(c.ranker ? [c.ranker] : [])].map((m) => (
            <a key={m.role_key || m.name} className="px-crew-m" href={pxHref(`?area=workforce&role=${encodeURIComponent(m.role_key || m.name)}`)}
               title={m.role_key === "chief_of_staff" ? "Chief of Staff ranks this project's backlog against the others" : `${m.name} ${(m.role ?? "works here").toLowerCase()} — opens Agent Studio`}
               data-testid={`px-ov-crew-${m.role_key || m.name}`}>
              <Face agent={m} size={22} /><span>{m.name}<small>{m.role || CREW_VERB[m.role_key || ""] || ""}</small></span></a>
          ))}
        </div>
      ) : null}
    </section>
  );
}

/** Accepting a roadmap item plans it (work_item:manage); accepting a proposed one starts it
 *  through THE start door (workflow_run:start) — each item says which (§2 `accept`). */
const acceptPermission = (n: NextItem) => (n.accept && n.accept.href.startsWith("/v1/ambient/") ? "work_item:manage" : "workflow_run:start");

function NextCard({ ctx }: { ctx: PxCtx }) {
  const [said, setSaid] = useState("");
  // ACCEPTED ONCE (tester 07-03): an item accepted here turns into "Next" at once — no second
  // Accept to press while the Overview re-reads — and the Roadmap re-reads too.
  const [accepted, setAccepted] = useState<Record<string, true>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const accept = async (n: NextItem) => {
    if (!n.accept || busy) return;
    setBusy(n.id);
    const r = await runAccept(ctx.projectId, n.accept);
    setBusy(null);
    const planned = n.accept.href.startsWith("/v1/ambient/");
    setSaid(r.ok ? (r.demo ? "Sample mode — nothing was sent." : planned ? `${n.label} is planned work now.` : `${n.label} started — it's on Work.`)
      : (r.error ?? "Not accepted."));
    if (r.ok) setAccepted((a) => ({ ...a, [n.id]: true }));
    if (r.ok && !r.demo) { ctx.refreshWork(); ctx.refreshOverview?.(); notifyChanged("project.roadmap"); }
  };
  const next = ctx.overview.next;
  return (
    <section className="px-card" aria-labelledby="px-ov-next" data-testid="px-ov-next">
      <div className="px-card-h"><Ico icon={Lightbulb} c="violet" /><h2 id="px-ov-next">What&apos;s next</h2>
        <a className="px-more" href="#" onClick={(e) => { e.preventDefault(); ctx.tab("roadmap"); }} data-testid="px-ov-roadmap">Roadmap <ArrowRight size={11} /></a></div>
      {ctx.overview.errors?.next ? <CardFailed card="next" why={ctx.overview.errors.next} onRetry={ctx.refreshOverview} />
        : next.length ? next.slice(0, 3).map((n, i) => {
        const src = SOURCE_WORDS[n.source] ?? SOURCE_WORDS.roadmap;
        const Src = src.icon;
        const kind = n.kind ? (NEXT_KIND_WORDS[n.kind] ?? n.kind.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase())) : "";
        return (
          <div key={n.id || i} className="px-li" data-testid={`px-ov-next-${i}`}>
            <span className="px-rank">{i + 1}</span>
            <span style={{ minWidth: 0 }}>
              {n.href ? <PxLink href={n.href} className="px-wk-t" onOpen={() => goHref(ctx, n.href, () => undefined)}><b>{n.label}</b></PxLink> : <b>{n.label}</b>}
              <small className="px-row" style={{ gap: 4 }}><Src size={10} aria-hidden />{[kind, n.accepted ? "accepted" : src.word].filter(Boolean).join(" · ")}</small>
            </span>
            {n.accepted || accepted[n.id] || !n.accept ? <Tag tone="green">Next</Tag> : (
              <GatedButton permission={acceptPermission(n)} projectId={ctx.projectId} className="px-btn" data-size="s" data-testid={`px-ov-accept-${n.id}`}
                           title={n.accept.href.startsWith("/v1/ambient/") ? "Accept it: it joins Work as planned" : "Accept it: it starts through the project's normal path"}
                           disabled={busy === n.id} onClick={() => void accept(n!)}>Accept</GatedButton>
            )}
          </div>
        );
      }) : (
        <div className="px-empty" style={{ padding: "10px 6px" }} data-testid="px-ov-next-empty">
          <Sparkle size={22} weight="duotone" style={{ color: "var(--px-violet, #8b7cf6)" }} aria-hidden />
          <h3 style={{ margin: "6px 0 2px" }}>Helm is drafting ideas</h3>
          <p style={{ margin: "0 0 10px" }}>It ranks issues, failing checks and ideas into a backlog.</p>
          <GatedButton permission="workflow_run:start" projectId={ctx.projectId} className="px-btn" data-size="s" data-testid="px-ov-next-rank"
                       onClick={() => void startOnboarding(ctx.projectId).then((r) => { setSaid(r.ok ? (r.demo ? "Sample mode — nothing was sent." : "Helm is ranking the backlog.") : (r.error ?? "Not started.")); if (r.ok && !r.demo) ctx.refreshWork(); })}>
            Rank the backlog</GatedButton>
        </div>
      )}
      <Said text={said} />
    </section>
  );
}

/** Open Work on its Needs-you group (the one home of what waits on a person). */
export function openNeedsGroup(ctx: PxCtx) {
  ctx.tab("work");
  const go = (n: number) => {
    const el = document.getElementById("px-work-needs");
    if (el) el.scrollIntoView?.({ block: "start", behavior: "smooth" });
    else if (n > 0) setTimeout(() => go(n - 1), 80);
  };
  setTimeout(() => go(20), 0);
}

// ── THE NEW OVERVIEW (BOSSAPP-1575, W1/W1b; behind BOSS_PROJECT_PAGE_V2) ──────────────────────

type OverviewParts = Record<"journeyCard" | "aboutCard" | "tilesGrid" | "extensions" | "needsCard" | "recentCard" | "weekCard" | "tryItCard", React.ReactNode>;

/** A folded section below the hero (G3): one line with what it holds, one press opens it. Nothing
 *  inside is removed; every card keeps its actions. */
export function Fold({ id, icon, title, summary, children, testid, c = "blue" }: {
  id: string; icon: Icon; title: string; summary?: React.ReactNode; children: React.ReactNode; testid: string; c?: "blue" | "teal" | "violet" | "green";
}) {
  const [open, setOpen] = useState(false);
  return (
    <section className="px-card px-fold" data-testid={testid} data-open={open ? "" : undefined} style={{ padding: open ? undefined : "10px 14px" }}>
      <button type="button" className="px-row px-fold-t" aria-expanded={open} aria-controls={`px-fold-${id}`} data-testid={`${testid}-toggle`}
              title={open ? `Fold ${title}` : `Show ${title}`} onClick={() => setOpen((v) => !v)}
>
        <Ico icon={icon} c={c} /><b style={{ fontFamily: "var(--display)" }}>{title}</b>
        {summary ? <span className="px-faint px-ell" style={{ minWidth: 0, flex: 1, fontSize: "var(--fs-meta)" }}>{summary}</span> : <span className="px-spacer" />}
        <span className="px-faint" style={{ fontSize: "var(--fs-meta)", display: "inline-flex", gap: 4, alignItems: "center" }}>
          {open ? "Fold" : "Show"} <CaretDown size={11} aria-hidden style={{ transform: open ? "rotate(180deg)" : undefined }} /></span>
      </button>
      {open ? <div id={`px-fold-${id}`} className="px-stack" style={{ marginTop: 12 }}>{children}</div> : null}
    </section>
  );
}

function OverviewHome({ ctx, parts }: { ctx: PxCtx; parts: OverviewParts }) {
  const ov = ctx.overview;
  const journeyWords = ov.journey.map((n) => `${n.label}${n.state === "done" ? " ✓" : n.state === "waiting" ? " needs you" : n.sub ? ` ${n.sub}` : ""}`).join(" · ");
  const cap = ov.captain;
  const cost = ov.tiles.cost_week;
  return (
    <div className="px-stack" data-testid="px-overview" data-v2="">
      <StartedCards ctx={ctx} />
      {ov.project.awaiting_consent ? <AwaitingConsentCard ctx={ctx} accept={ov.project.awaiting_consent} /> : null}
      <div className="px-split px-ov-hero" data-testid="px-ov-hero">
        <div className="px-stack">
          {/* 1 THE PREVIEW HERO: the app first (Your app: Open, Recreate, Try it live). */}
          {ov.app ? <PreviewHero ctx={ctx} app={ov.app} />
            : (
              <section className="px-card" data-testid="px-ov-app-none">
                <div className="px-card-h"><Ico icon={AppWindow} c="teal" /><h2>Your app</h2><Tag tone="idle">Not built yet</Tag></div>
                <p className="px-faint" style={{ margin: "0 0 10px", fontSize: "var(--fs-ui)" }}>Nothing to preview yet. Describe what to build and the crew builds it; its preview shows here.</p>
                <ChangeButton ctx={ctx} testid="px-ov-app-change" size="s" />
              </section>
            )}
          {/* 2 THE LAST GOOD RUN, or honestly none. */}
          <LastGoodRunCard ctx={ctx} />
          {/* Demo logins and the live URL, under the preview (W1). */}
          {parts.tryItCard}
        </div>
        <div className="px-stack">
          {/* 3 CHANGE, the one primary action; 4 BUILD, the status chip. */}
          <section className="px-card" aria-label="Change and build" data-testid="px-ov-act">
            <div className="px-row px-wrap" style={{ gap: 10 }}>
              <ChangeButton ctx={ctx} testid="px-ov-change" />
              <BuildChip ctx={ctx} testid="px-ov-build" size="l" />
            </div>
            <small className="px-faint" style={{ display: "block", marginTop: 8 }}>Describe it, BOSS builds it. Press <kbd>N</kbd> anywhere.</small>
          </section>
          {/* 5 LATEST ACTIVITY: the newest work, each row opening its drawer; all runs in Runs. */}
          {parts.recentCard}
          <button type="button" className="px-more px-linkbtn" style={{ alignSelf: "flex-end" }} data-testid="px-ov-all-runs"
                  title="Every run of this project" onClick={() => ctx.tab("runs")}>All runs <ArrowRight size={11} aria-hidden /></button>
        </div>
      </div>
      {parts.extensions}
      {/* 6 BELOW THE FOLD (G3): the journey with the tiles and Needs you; about; the captain. */}
      <Fold id="journey" icon={Path} c="teal" title="Journey" testid="px-ov-fold-journey" summary={journeyWords}>
        {parts.journeyCard}
        {parts.tilesGrid}
        {parts.needsCard}
        {parts.weekCard}
      </Fold>
      {ov.about || ov.errors?.about ? (
        <Fold id="about" icon={BookOpen} c="violet" title="About this app" testid="px-ov-fold-about" summary={ov.about?.summary ?? ""}>
          {parts.aboutCard}
        </Fold>
      ) : null}
      <Fold id="captain" icon={SteeringWheel} title={cap ? `Captain · ${cap.name}` : "Captain"} testid="px-ov-fold-captain"
            summary={[ov.next.length ? `What's next: ${ov.next.length} idea${ov.next.length === 1 ? "" : "s"}` : "",
                      cost ? `Cost this week $${(cost.on_subscription ? 0 : cost.usd).toFixed(2)}` : ""].filter(Boolean).join(" · ")}>
        <CaptainCard ctx={ctx} />
        <NextCard ctx={ctx} />
      </Fold>
    </div>
  );
}
