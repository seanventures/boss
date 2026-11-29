"use client";

/**
 * WORK (screen 5, contract §3/§14): the New work bar (it opens the New work modal, new-work.tsx:
 * Helm's understanding, the workflow's real steps, ≈ time and ≈ cost from this project's history,
 * the chips, Start or Add to Next) — then ONE ROW PER TASK (never per attempt: lib work-tasks),
 * on tabs sorted by who acts, latest first: Needs you · BOSS working · Done · Stopped (· Planned,
 * Marshal's rank, re-ranked by drag or Alt+↑/↓). The tab counts are the tabs' own lists. A row
 * opens the Work panel (work-panel.tsx) in the drawer. List or Board.
 */
import { changeWords, projectIsLocal } from "../../lib/repo-links";
import React, { useEffect, useMemo, useState } from "react";
import {
  ArrowDown, ArrowUp, CaretRight, DotsSixVertical, GithubLogo, HandWaving, Kanban, ListBullets, Lock, Play,
  Ticket, Tray, TreeStructure, XCircle,
} from "@phosphor-icons/react";
import { WorkTreeView } from "./work-tree";
import { InboxView } from "./work-inbox";
import { DecidedForYou } from "../autonomy/decided";

import { GatedButton, useGate } from "../../components/gated";
import {
  KIND_WORDS, WORK_ORDER, WORK_WORDS, attemptsPill, movePlanItem, navigateTo, needsYouCards,
  pxHref, reRank, runAccept, startWork, waitingSinceWords, writePxUrl,
  type Attempt, type NeedsYou, type WorkItem, type WorkState,
} from "../../lib/project-experience";
import { localWith, stampLocal, whenLocal } from "../../lib/local-time";
import { useNow } from "../agents/live-util";
import { waitsOnPerson } from "../../lib/work-stages";
import { Empty, Flow, Loading, Failed, EngineNotReady, Said } from "./kit";
import { NewWorkBar } from "./new-work";
import { RowChipsProvider, RowTicket, TicketWorkBand, useRowChips, useTicketConnections, useTicketsParam } from "./ticket-work";
import { TicketImportPage } from "./ticket-import";
import type { Connection } from "../../lib/tickets";
import type { PxCtx } from "./project-page";
import { FailedActions } from "./build-failed";
import { WhyLine } from "../../components/stuck-work";
import { workNextStep } from "../../lib/work-next-step";
import type { YourApp } from "../../lib/your-app";
import { finishedAt, iterationLinks, latestLinks, tidyIds, workLinks, type LatestLink, type WorkLink } from "../../lib/work-links";
import { TAB_WORDS, WORK_TABS, groupTasks, needsYouTab, type WorkTab as TaskTab, type WorkTask } from "../../lib/work-tasks";
import "./work.css";

const STATION_NAME: Record<string, string> = { plan: "Plan", design: "Decide", build: "Build", review: "Review", pr: "PR", ship: "Staging" };
/** "Build · 12m": where a running piece of work is, and for how long. */
const whereNow = (w: WorkItem, local = false) => {
  const now = w.flow.length ? w.flow.find((f) => f.state === "now") : w.stages.find((st) => st.state === "now") ?? w.stages.find((st) => st.state === "todo");
  // A local project's PR station is its change set (BOSSAPP-946).
  const name = !now ? "" : w.flow.length ? now.label : now.key === "pr" ? changeWords(local).station : STATION_NAME[now.key] ?? now.label;
  return [name, w.age].filter(Boolean).join(" · ");
};

// Amber is the Needs-you signal only (operator 2026-11-21): stalled work draws a neutral dot.
const DOT: Record<WorkState, string | undefined> = { needs_you: "you", stalled: undefined, running: "now", done: "done", failed: "bad", planned: undefined };

/** Needs you, from ONE source (lib needsYouTab, also the project's Work-tab badge): the tasks
 *  that wait on a person, plus the cards that are no row's (Pick a prod host). */
function useNeeds(ctx: PxCtx, items: WorkItem[]) {
  return useMemo(() => {
    const onboarding = ctx.overview.project.stage === "onboarding" ? ctx.onboarding : null;
    const cards = needsYouCards(ctx.overview.needs_you, onboarding, items);
    return needsYouTab(items, cards);
  }, [ctx.overview.needs_you, ctx.overview.project.stage, ctx.onboarding, items]);
}

export function WorkTab({ ctx }: { ctx: PxCtx }) {
  const [picked, setPicked] = useState<TaskTab | null>(null);
  const [view, setView] = useState<"list" | "board" | "tree" | "mine">("list");
  // The row a Start just made (the New work modal's): it slides in (150 ms) once the list has it.
  const fresh = ctx.freshWork ?? "";
  // Imported tickets not started yet are drawn once, as T9's "Ready to start" cards (ticket-work).
  const raw = useMemo(() => (ctx.work?.items ?? []).filter((w) => w.origin !== "ticket_import"), [ctx.work]);
  // DRAG TO RE-RANK (05-23): the order a person just set shows at once; a refusal puts it back.
  const [order, setOrder] = useState<string[] | null>(null);
  const [rankSaid, setRankSaid] = useState<{ text: string; tone?: "red" | "green" }>({ text: "" });
  const items = useMemo(() => {
    if (!order) return raw;
    const at = new Map(order.map((id, i) => [id, i]));
    const planned = raw.filter((w) => w.state === "planned").sort((x, y) => (at.get(x.id) ?? 1e6) - (at.get(y.id) ?? 1e6));
    let i = 0;
    return raw.map((w) => (w.state === "planned" ? planned[i++] : w));
  }, [raw, order]);
  // A fresh read from BOSS is the truth again.
  useEffect(() => { setOrder(null); }, [ctx.work]);
  const needs = useNeeds(ctx, items);
  // ONE ROW PER TASK, ON TABS BY WHO ACTS (lib work-tasks): the counts are these same lists.
  const tasks = useMemo(() => groupTasks(items), [items]);
  // The tabs and the Needs-you count are ONE read (lib needsYouTab).
  const tabs = needs.buckets;
  const tabCount = (k: TaskTab) => (k === "needs_you" ? needs.count : tabs[k].length);
  const tab: TaskTab = picked ?? (WORK_TABS.find((k) => tabCount(k)) ?? "needs_you");
  const latestItems = useMemo(() => tasks.map((t) => t.latest), [tasks]);
  // THE BOARD reads the same tasks: Needs you is the Needs you tab's; the rest by state.
  const needsIds = useMemo(() => new Set(needs.tasks.map((t) => t.id)), [needs.tasks]);
  const boardItem = (k: WorkState) => (k === "needs_you" ? needs.tasks.map((t) => t.latest)
    : latestItems.filter((w) => w.state === k && !needsIds.has(w.id)));
  const counts = Object.fromEntries(WORK_ORDER.map((k) => [k, boardItem(k).length])) as Record<WorkState, number>;
  const planned = items.filter((w) => w.state === "planned");
  const rankGate = useGate("work_item:manage", ctx.projectId);
  const rankable = rankGate.allowed && !ctx.demo && planned.some((w) => w.move);
  const rank = async (id: string, to: number) => {
    const plan = reRank(planned, id, to);
    const w = planned.find((x) => x.id === id);
    if (!plan || !w?.move) return;
    const before = planned.map((x) => x.id);
    setOrder(plan.order.map((x) => x.id)); setRankSaid({ text: "" });
    const r = await movePlanItem(ctx.projectId, id, plan.lane, plan.before);
    if (!r.ok) { setOrder(before); setRankSaid({ text: r.error ?? "The new order wasn't saved.", tone: "red" }); return; }
    setRankSaid({ text: r.demo ? "Sample mode — nothing was sent." : `Saved: ${w.label} is ${plan.order.findIndex((x) => x.id === id) === 0 ? "next up" : `#${plan.order.findIndex((x) => x.id === id) + 1}`}.`, tone: "green" });
    if (!r.demo) ctx.refreshWork();
  };
  // The board's columns: the four of the wireframe, plus Stalled and Failed whenever any exist
  // (an item never disappears because the board has no column for it).
  const boardCols = (["needs_you", "stalled", "running", "planned", "done", "failed"] as WorkState[])
    .filter((k) => (k !== "stalled" && k !== "failed") || counts[k]);
  const groupOf = boardItem;
  const boardDrag = useRankDrag(planned, rankable, (id, to) => void rank(id, to));
  // TICKETS (BOSSAPP-1047 T5/T8/T9): the project's ticket systems, the Import page, row chips.
  const tickets = useTicketConnections(ctx.projectId, ctx.demo);
  const ticketsParam = useTicketsParam();
  const chips = useRowChips(items, tickets.read?.ok ? tickets.read.data : NO_CONNECTIONS);
  if (ticketsParam === "import") return <TicketImportPage ctx={ctx} conns={tickets.read} />;
  return (
    <RowChipsProvider chips={chips}>
    <div className="px-stack" data-testid="px-work">
      <NewWorkBar ctx={ctx} said={ctx.workSaid} />
      <TicketWorkBand ctx={ctx} conns={tickets.read} />
      <LatestStrip items={raw} app={ctx.overview.app ?? null} />
      <div className="px-row px-wrap">
        <div className="px-filters wl-tabs" role="tablist" aria-label="Work, by who acts">
          {WORK_TABS.filter((k) => k !== "planned" || tabCount(k)).map((k) => (
            <button key={k} type="button" role="tab" className="px-filter" aria-selected={tab === k} data-tab={k}
                    onClick={() => setPicked(k)} data-testid={`px-work-f-${k}`} title={TAB_TITLE[k]}>
              {TAB_WORDS[k]} <span className="px-mono" data-testid={`px-work-n-${k}`}>{tabCount(k)}</span></button>
          ))}
        </div>
        <span className="px-spacer" />
        <div className="px-seg px-hide-phone" role="group" aria-label="View">
          <button type="button" aria-pressed={view === "list"} onClick={() => setView("list")} data-testid="px-work-list"><ListBullets size={13} /> List</button>
          <button type="button" aria-pressed={view === "board"} onClick={() => setView("board")} data-testid="px-work-board"><Kanban size={13} /> Board</button>
          <button type="button" aria-pressed={view === "tree"} onClick={() => setView("tree")} data-testid="px-work-tree"
                  title="Every work item as one tree, with what blocks what and its review stages"><TreeStructure size={13} /> Tree</button>
          <button type="button" aria-pressed={view === "mine"} onClick={() => setView("mine")} data-testid="px-work-mine"
                  title="What waits on you, first what blocks the most"><Tray size={13} /> Mine</button>
        </div>
      </div>
      {view === "tree" ? (
        <WorkTreeView projectId={ctx.projectId} demo={ctx.demo} onOpenListed={(id) => ctx.open("work", id)}
          listed={items.map((w) => ({
            id: w.id, title: w.title, label: w.label, state: w.state, status: w.status,
            source: w.source, source_label: w.source_label, work_item_id: w.work_item_id,
          }))} />
      ) : view === "mine" ? (
        <InboxView projectId={ctx.projectId} demo={ctx.demo} />
      ) : !ctx.work ? (
        ctx.workState === "loading" ? <Loading rows={3} label="Loading work" />
          : ctx.workState === "error" ? <Failed what="Work" error={null} onRetry={ctx.refreshWork} />
          : <EngineNotReady what="The work list"><a className="px-btn" href={pxHref("?area=code_tasks")}>Open Code Tasks</a></EngineNotReady>
      ) : !items.length && !needs.loose.length ? (
        <div className="px-card"><Empty icon={Kanban} title="No work yet" line="Press New work above (or N) to describe a feature or a bug. Helm plans it, you approve, the crew builds it to a PR." testid="px-work-empty" /></div>
      ) : view === "list" ? (
        <div className="px-list" data-testid="px-work-rows" data-tab={tab}>
          <div className="wl-head" aria-hidden><span /><span>Task</span><span>Status</span><span>Kicked off</span><span>Finished</span><span>Links</span></div>
          {tab === "planned" ? (
            <>
              <div className="px-list-g" data-g="planned" data-testid="px-work-g-planned"><span className="px-faint" style={{ fontWeight: 400 }}>Ranked by Marshal{rankable ? <span className="px-hide-phone"> · drag to re-rank</span> : null}</span>
                <Said text={rankSaid.text} tone={rankSaid.tone} /></div>
              <PlannedRows rows={planned} all={planned} ctx={ctx} rankable={rankable} onRank={(id, to) => void rank(id, to)} fresh={fresh} />
            </>
          ) : (
            <>
              {tab === "needs_you" && needs.count ? (
                <div className="px-list-g" data-g="needs_you" data-testid="px-work-g-needs_you" id="px-work-needs"><NeedsHeadNote ctx={ctx} /></div>
              ) : null}
              {(tab === "needs_you" ? needs.tasks : tabs[tab]).map((t) => <WorkRow key={t.id} w={t.latest} task={t} ctx={ctx} fresh={fresh === t.id} quiet={tab !== "needs_you"} />)}
              {tab === "needs_you" ? needs.loose.map((c) => <NeedsCardRow key={c.id} card={c} ctx={ctx} />) : null}
              {!tabCount(tab) ? <p className="px-faint wl-empty" data-testid="px-work-tab-empty">{TAB_EMPTY[tab]}</p> : null}
            </>
          )}
        </div>
      ) : (
        <div className={`px-grid px-g${boardCols.length}`} data-testid="px-work-columns">
          {boardCols.map((k) => (
            <section key={k} className="px-col" aria-label={WORK_WORDS[k]}>
              <div className="px-row" style={{ marginBottom: 8 }}><span className="px-lbl">{WORK_WORDS[k]}</span><span className="px-nbadge">{k === "needs_you" ? counts.needs_you : groupOf(k).length}</span></div>
              {groupOf(k).map((w) => (
                <button key={w.id} type="button" className="px-card" data-link onClick={() => openItem(ctx, w)} data-testid={`px-board-${w.id}`}
                        {...(k === "planned" ? boardDrag.props(w) : {})}
                        style={{ width: "100%", textAlign: "left", font: "inherit", color: "inherit", marginBottom: 8, display: "flex", flexDirection: "column", gap: 6, padding: 10 }}>
                  <b style={{ fontSize: ".66rem" }}>{w.label}</b><RowDots w={w} local={projectIsLocal(ctx.overview?.project?.repos)} testid={`px-board-flow-${w.id}`} />
                  {attemptsPill(w) || w.state === "stalled" || w.next_up ? (
                    <span className="px-row px-wrap" style={{ gap: 6 }}>
                      {w.next_up ? <span className="px-tag" data-tone="blue">Next up</span> : null}
                      {w.state === "stalled" ? <StalledTag w={w} /> : null}
                      {attemptsPill(w) ? <span className="px-attempts-pill" data-testid={`px-board-attempts-${w.id}`}>{attemptsPill(w)}</span> : null}
                    </span>
                  ) : null}
                </button>
              ))}
              {k === "needs_you" ? needs.loose.map((c) => (
                <button key={c.id} type="button" className="px-card" data-link onClick={() => ctx.open("needs", c.id)} data-testid={`px-board-needs-${c.id}`}
                        style={{ width: "100%", textAlign: "left", font: "inherit", color: "inherit", marginBottom: 8, display: "flex", gap: 6, padding: 10, alignItems: "center" }}>
                  <HandWaving size={12} aria-hidden style={{ color: "var(--muted)" }} /><b style={{ fontSize: ".66rem" }}>{c.label}</b>
                </button>
              )) : null}
            </section>
          ))}
        </div>
      )}
      {/* DECIDED FOR YOU (dev autonomy, BOSSAPP-1441): what agents decided alone, with Undo. */}
      {!ctx.demo && view !== "tree" && view !== "mine" ? <DecidedForYou projectId={ctx.projectId} /> : null}
    </div>
    </RowChipsProvider>
  );
}

const NO_CONNECTIONS: Connection[] = [];

/** Opening a row: the task's Work panel in the drawer (Work panel v2); the onboarding row opens
 *  the onboarding page (screen 10). Planned work has nothing to open yet. */
function openItem(ctx: PxCtx, w: WorkItem) {
  if (w.kind === "setup" && w.source === "onboarding") { writePxUrl({ tab: "onboarding", drawer: null }); return; }
  if (w.state === "planned" && !w.links.workflow_run && !w.links.build) return;
  ctx.open("work", w.id);
}

const TAB_TITLE: Record<TaskTab, string> = {
  needs_you: "Waiting on you, and work BOSS gave up on",
  working: "BOSS is on these, including failures it is still retrying",
  done: "Finished",
  stopped: "Cancelled or replaced, and failed or unanswered work older than 7 days",
  planned: "Not started yet, in Marshal's rank",
};
const TAB_EMPTY: Record<TaskTab, string> = {
  needs_you: "Nothing needs you.", working: "BOSS is not working on anything right now.", done: "Nothing finished yet.",
  stopped: "Nothing stopped.", planned: "Nothing planned.",
};

const normReason = (s?: string | null) => tidyIds(s ?? "").trim().replace(/[.?!\s]+$/g, "").replace(/\s+/g, " ").toLowerCase();

/** A Needs-you card that is no piece of work's (Pick a prod host, a setup gap): its own row, the
 *  bar's same item, opening the same drawer. */
function NeedsCardRow({ card, ctx }: { card: NeedsYou; ctx: PxCtx }) {
  // A FAILED BUILD (engine work.failed_card): red, its reason in words, and every answer it offers
  // in place — the fix first, Retry (the build's resume), See what happened. The title opens the
  // build's own row. (It used to be the Overview's card; the Overview now links here.)
  const failed = card.kind === "failed";
  const openIt = () => (failed && card.work_id ? ctx.open("work", card.work_id) : ctx.open("needs", card.id));
  const showFixDetail = Boolean(failed && card.fix?.detail && normReason(card.fix.detail) !== normReason(card.detail));
  const tid = `px-work-needs-${card.id}`;
  return (
    <div className="px-wk px-wk-card" data-s="needs_you" data-failed={failed || undefined} data-testid={tid}
         onClick={(e) => { if (!(e.target as HTMLElement).closest("a,button")) openIt(); }}>
      <span className="px-ico px-wk-ico" data-c={failed ? "red" : undefined} data-plain={failed ? undefined : ""} aria-hidden>
        {failed ? <XCircle size={12} /> : <HandWaving size={12} />}</span>
      <span style={{ minWidth: 0 }}>
        <button type="button" className="px-wk-t px-ell" style={{ display: "block", minWidth: 0 }} onClick={openIt}>{card.label}</button>
        {/* Its few steps (a deploy: PR merged → Staging · you → Smoke test), what the Overview drew. */}
        {!failed && card.mini.length ? <Flow nodes={card.mini.map((m) => ({ ...m, icon: m.state === "waiting" ? <Lock size={10} weight="fill" aria-hidden /> : undefined }))} testid={`${tid}-flow`} />
          : <span className="px-wk-sub">{card.detail ? <span className="px-ell" data-testid={failed ? `${tid}-why` : undefined} title={card.detail}>{tidyIds(card.detail)}</span> : null}</span>}
        {showFixDetail ? <span className="px-wk-sub" data-testid={`${tid}-fixwhy`}>{card.fix!.detail}</span> : null}
      </span>
      <span className="px-hide-phone" />
      <span className="px-faces" />
      <span className="px-wk-links" />
      {failed ? (
        <FailedActions retry={card.retry} fix={card.fix} retryReason={card.retry_reason} seeHref={card.see_href}
                       onSee={() => ctx.open("needs", card.id)} projectId={ctx.projectId} actor={ctx.actor}
                       testid={tid} onDone={() => { ctx.refreshWork(); ctx.refreshOverview?.(); }} />
      ) : (
        <span className="px-row">
          <button type="button" className="px-btn" data-kind="primary" data-size="s" data-testid={`px-work-needs-act-${card.id}`} onClick={openIt}>
            {card.action?.label || "Open"}</button>
        </span>
      )}
    </div>
  );
}

/** PLANNED, in Marshal's rank (05-18): drag a row onto another to put it there, or use the row's
 *  ↑ ↓ (and Alt+↑ / Alt+↓ on a focused row) — the same move, saved through the plan route. */
function PlannedRows({ rows, all, ctx, rankable, onRank, fresh }: {
  rows: WorkItem[]; all: WorkItem[]; ctx: PxCtx; rankable: boolean; onRank: (id: string, to: number) => void; fresh: string;
}) {
  const drag = useRankDrag(all, rankable, onRank);
  return (
    <div role="list" aria-label="Planned work, in rank order" data-testid="px-work-planned">
      {rows.map((w) => {
        const i = drag.index(w.id);
        const can = drag.can(w);
        return (
          <div key={w.id} role="listitem" data-testid={`px-rank-${w.id}`} {...drag.props(w)}
               onKeyDown={can ? (e) => {
                 if (!e.altKey || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) return;
                 e.preventDefault();
                 onRank(w.id, i + (e.key === "ArrowUp" ? -1 : 1));
               } : undefined}>
            <WorkRow w={w} ctx={ctx} fresh={fresh === w.id}
                     rank={can ? { up: i > 0 ? () => onRank(w.id, i - 1) : null, down: i < all.length - 1 ? () => onRank(w.id, i + 1) : null, position: i + 1, total: all.length } : null} />
          </div>
        );
      })}
    </div>
  );
}

/** Drag to re-rank, shared by the list's Planned group and the board's Planned column: drop a
 *  row on another to put it in that one's place. */
function useRankDrag(all: WorkItem[], rankable: boolean, onRank: (id: string, to: number) => void) {
  const [dragging, setDragging] = useState<string | null>(null);
  const [over, setOver] = useState<string | null>(null);
  const index = (id: string) => all.findIndex((w) => w.id === id);
  const can = (w: WorkItem) => rankable && Boolean(w.move);
  const props = (w: WorkItem) => {
    const ok = can(w);
    return {
      draggable: ok,
      "data-dragging": dragging === w.id || undefined,
      "data-drag-over": (over === w.id && dragging !== w.id) || undefined,
      onDragStart: ok ? (e: React.DragEvent) => { e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", w.id); setDragging(w.id); } : undefined,
      onDragEnd: () => { setDragging(null); setOver(null); },
      onDragOver: ok ? (e: React.DragEvent) => { if (dragging && dragging !== w.id) { e.preventDefault(); setOver(w.id); } } : undefined,
      onDragLeave: () => setOver((cur) => (cur === w.id ? null : cur)),
      onDrop: ok ? (e: React.DragEvent) => {
        e.preventDefault();
        const id = dragging || e.dataTransfer.getData("text/plain");
        setDragging(null); setOver(null);
        if (id && id !== w.id) onRank(id, index(w.id));
      } : undefined,
    };
  };
  return { index, can, props };
}

/** "Stalled · since Tue 14:05": a neutral tag, in the viewer's own time. */
export function StalledTag({ w }: { w: Pick<WorkItem, "stalled_since" | "id"> }) {
  const since = whenLocal(w.stalled_since);
  return (
    <span className="px-tag" data-testid={`px-work-stalled-${w.id}`}
          title={w.stalled_since ? `No progress since ${stampLocal(w.stalled_since)}` : "No progress"}>
      Stalled{since ? ` · since ${since}` : ""}</span>
  );
}

type Rank = { up: (() => void) | null; down: (() => void) | null; position: number; total: number };

/** The row's compact flow, one dot per node (the panel's "Who did what" in miniature): code work's
 *  Spec · Build · Review & tests · Merge · Staging; a workflow run that changes no app, its own
 *  steps (engine work_outcome.step_flow); the onboarding row's Discover → Ready → Backlog. */
function rowFlow(w: WorkItem, local = false): { key: string; name: string; s: string }[] {
  const S: Record<string, string> = { done: "done", now: "live", waiting: "wait", failed: "failed", skipped: "skipped", todo: "todo" };
  if (w.flow.length) return w.flow.map((f) => ({ key: f.key, name: f.label, s: S[f.state] ?? "todo" }));
  const st = (k: string) => w.stages.find((x) => x.key === k)?.state;
  const plan = st("plan"); const design = st("design");
  const spec = design === "waiting" ? "waiting" : [plan, design].includes("failed") ? "failed" : [plan, design].includes("now") ? "now"
    : [plan, design].includes("done") ? "done" : [plan, design].every((x) => !x || x === "skipped") ? "skipped" : "todo";
  const merge = w.state === "needs_you" && (w.links.merge_pr || w.action_label === "Merge") ? "waiting" : st("pr") ?? "todo";
  const review = w.links.merge_pr?.fixing ? "now" : st("review") ?? "todo";
  return [
    { key: "spec", name: "Spec", s: S[spec] }, { key: "build", name: "Build", s: S[st("build") ?? "todo"] },
    { key: "review", name: "Review & tests", s: S[review] }, { key: "pr", name: local ? changeWords(local).station : "Merge", s: S[merge] },
    { key: "ship", name: "Staging", s: S[st("ship") ?? "todo"] },
  ];
}
const FLOW_WORD: Record<string, string> = { done: "done", live: "in progress", wait: "waiting on you", failed: "failed", skipped: "skipped", todo: "next" };

/** The dots themselves (the list row and the board card): no letters, the names on hover. */
function RowDots({ w, local = false, testid = `px-work-flow-${w.id}` }: { w: WorkItem; local?: boolean; testid?: string }) {
  const flow = rowFlow(w, local);
  return (
    <span className="wr-flow" role="img" data-testid={testid}
          aria-label={flow.map((f) => `${f.name} ${FLOW_WORD[f.s]}`).join(", ")} title={flow.map((f) => `${f.name}: ${FLOW_WORD[f.s]}`).join("\n")}>
      {flow.map((f) => <i key={f.key} data-s={f.s} />)}
    </span>
  );
}

const DT: Intl.DateTimeFormatOptions = { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false };
/** "Nov 21, 10:05" in the viewer's zone; "" when unknown. */
export const dateTime = (iso: string | null | undefined): string => (iso ? localWith(iso, DT) : "");

type Chip = { word: string; tone?: "green" | "red" | "teal" | "blue" | "violet"; title?: string };
/** THE ROW'S STATUS CHIP: one or two words. Never amber: the Work tab's badge and the group's dot
 *  are the one Needs-you signal; a waiting row names the move ("Merge", "Approve prod"). */
export function statusChip(w: WorkItem, local = false): Chip {
  const setup = w.kind === "setup" && w.source === "onboarding";
  const why = w.why?.words ? tidyIds(w.why.words) : undefined;
  if (w.state === "needs_you" || waitsOnPerson(w)) {
    const next = setup ? null : workNextStep(w);
    return { word: setup ? (w.action_label || "Decide") : next?.label || w.action_label || "Needs you", title: next?.hint || why };
  }
  if (w.state === "running") { const at = whereNow(w, local).split(" · ")[0]; return { word: at ? `Running · ${at}` : "Running", tone: "teal", title: why }; }
  if (w.state === "stalled") return { word: "Stalled", title: w.stalled_since ? `No progress since ${stampLocal(w.stalled_since)}` : why };
  if (w.state === "done") return doneChip(w.status);
  if (w.state === "failed") return w.replaced_by ? { word: "Replaced", title: `Replaced by ${w.replaced_by.label}` } : { word: "Failed", tone: "red", title: why };
  // Planned: what it is, in one word — Next up, else where it came from (CI · Bug · from Roadmap).
  if (w.next_up) return { word: "Next up", tone: "blue", title: w.where || undefined };
  const tag = plannedTag(w);
  return { word: tag.label, tone: tag.tone, title: w.where || undefined };
}

/** A planned row's tag: CI · Bug · from Roadmap by where it came from, else its kind. */
function plannedTag(w: WorkItem): { label: string; tone?: "red" | "violet" } {
  if (w.origin === "ci" || w.origin === "bug") return { label: w.origin_label || (w.origin === "ci" ? "CI" : "Bug"), tone: "red" };
  if (w.origin === "roadmap" || (!w.origin && w.source === "roadmap")) return { label: "from Roadmap", tone: "violet" };
  return { label: KIND_WORDS[w.kind] ?? "Planned", tone: w.kind === "bug" || w.kind === "fix" ? "red" : undefined };
}
/** A finished row's word: a cancelled run reads "Cancelled", a closed one "Closed", never "Done". */
export function doneChip(status: string | undefined): Chip {
  const st = (status ?? "").toLowerCase();
  if (/cancel/.test(st)) return { word: "Cancelled" };
  if (/closed|abandon|rejected|dismissed/.test(st)) return { word: "Closed" };
  return { word: "Done", tone: "green" };
}
const ITER_CHIP: Record<Attempt["state"], Chip> = {
  planned: { word: "Queued" }, running: { word: "Running", tone: "teal" }, stalled: { word: "Stalled" }, handed_on: { word: "Earlier attempt" },
  needs_you: { word: "Waiting" }, done: { word: "Done", tone: "green" }, failed: { word: "Failed", tone: "red" },
};

/** A WORK ROW (design #287, screen 1): ▸ · title · status · Kicked off · Finished · Workflow #N ·
 *  Build · Change #N. A click opens the task's latest Workflow run, full page (workOpenHref); ▸
 *  lists every iteration, latest first, each with its own times and links. Planned work keeps
 *  its Start now and its rank. */
export function WorkRow({ w, ctx, fresh = false, rank = null, task = null, quiet = false }: {
  w: WorkItem; ctx: PxCtx; fresh?: boolean; rank?: Rank | null;
  /** The task this row is (its earlier attempts fold under ▸). */
  task?: WorkTask | null;
  /** Off the Needs-you tab: red never shows (a failure there is history, not an alarm). */
  quiet?: boolean;
}) {
  const [said, setSaid] = useState("");
  const [open, setOpen] = useState(false);
  const setup = w.kind === "setup" && w.source === "onboarding";
  const local = projectIsLocal(ctx.overview?.project?.repos);
  const startNow = async () => {
    // A planned item starts as itself, through the body BOSS wrote for it (its title, the item it
    // came from and the issue it names); an older engine's row, from its words.
    const r = w.start ? await runAccept(ctx.projectId, w.start, "Start now")
      : await startWork(ctx.projectId, w.kind === "bug" ? "bug" : "feature", w.detail && w.detail !== w.label ? `${w.label}\n\n${w.detail}` : w.label,
                        { title: w.label, ...(w.source === "roadmap" ? { source_ref: `rec:${w.id}` } : {}) });
    setSaid(r.ok ? (r.demo ? "Sample mode — nothing was sent." : "Started.") : (r.error ?? "It didn't start."));
    if (r.ok && !r.demo) ctx.refreshWork();
  };
  const base = statusChip(w, local);
  const chip = quiet && base.tone === "red" ? { ...base, tone: undefined } : base;
  const links = useMemo(() => workLinks(w).filter((l) => l.key !== "preview"), [w]);
  const runs = task && task.earlier.length ? [task.latest, ...task.earlier] : [];
  const iters = runs.length ? runs : w.attempts.length > 1 ? w.attempts : [];
  const opens = setup || !(w.state === "planned" && !w.links.workflow_run && !w.links.build);
  // ▸ EXPANDS THE ROW, never opens the workflow: the row's own click must not see it.
  const toggle = (e: React.MouseEvent) => { e.stopPropagation(); e.preventDefault(); setOpen((v) => !v); };
  return (
    <>
      <div className="px-wk wl-row" data-s={w.state} data-fresh={fresh || undefined} data-testid={`px-work-${w.id}`} data-opens={opens || undefined}
           tabIndex={rank ? 0 : undefined} aria-label={rank ? `${w.label}, ${rank.position} of ${rank.total} in the rank. Alt+Up or Alt+Down moves it.` : undefined}
           onClick={(e) => { if (!(e.target as HTMLElement).closest("a,button,input,.wl-caret-cell,.wl-n")) openItem(ctx, w); }}>
        <span className="wl-caret-cell">
          {iters.length ? (
            <button type="button" className="wl-caret" aria-expanded={open} aria-label={open ? "Hide iterations" : `Show ${iters.length} iterations`}
                    title={open ? "Hide iterations" : `${iters.length} iterations`} onClick={toggle} data-testid={`px-work-caret-${w.id}`}>
              <CaretRight size={11} weight="bold" aria-hidden /></button>
          ) : null}
        </span>
        <span className="wl-title">
          <button type="button" className="wr-t" title={w.title && w.title !== w.label ? w.title : undefined} onClick={() => openItem(ctx, w)}
                  data-testid={`px-work-open-${w.id}`}>{w.label}</button>
          {iters.length ? (
            <button type="button" className="wl-n" aria-expanded={open} aria-label={open ? "Hide iterations" : `Show ${iters.length} iterations`}
                    onClick={toggle} data-testid={`px-work-iters-${w.id}`}>· {iters.length}</button>
          ) : null}
          {w.issue ? (
            <a className="px-chip" href={w.issue.external_url} target="_blank" rel="noreferrer noopener" data-testid={`px-work-issue-${w.id}`}
               title={w.issue.provider === "github" ? `${w.issue.kind === "pr" ? "Pull request" : "Issue"} ${w.issue.label} on GitHub` : `Issue ${w.issue.label}`}
               onClick={(e) => e.stopPropagation()}>
              {w.issue.provider === "github" ? <GithubLogo size={11} aria-hidden /> : <Ticket size={11} aria-hidden />}{w.issue.label}</a>
          ) : null}
          <RowTicket w={w} />
        </span>
        <span className="wl-status">
          <span className="px-tag" data-tone={chip.tone} title={chip.title} data-testid={`px-work-status-${w.id}`}>{chip.word}</span>
          {/* WAITING FOR WHAT (stuck_work.wait_reason): a stalled or waiting build says why, through
              the one WhyLine every surface uses (a GitHub wait draws as GitHubWait, never Failed). */}
          {w.why?.words && (w.state === "stalled" || w.state === "running")
            ? <WhyLine why={{ ...w.why, words: tidyIds(w.why.words) }} testId={`px-work-why-${w.id}`} compact /> : null}
        </span>
        <span className="wl-time" data-testid={`px-work-kicked-${w.id}`} title="Kicked off">{dateTime(w.created_at) || "—"}</span>
        <span className="wl-time" data-testid={`px-work-finished-${w.id}`} title="Finished">{dateTime(finishedAt(w)) || "—"}</span>
        {w.state === "planned" ? (
          <span className="wr-act">
            {rank ? (
              <span className="px-rank" role="group" aria-label={`Rank of ${w.label}`}>
                <span className="px-rank-handle px-hide-phone" title="Drag to re-rank" aria-hidden><DotsSixVertical size={13} /></span>
                <button type="button" aria-label={`Move ${w.label} up`} title="Move up (Alt+↑)" disabled={!rank.up} data-testid={`px-rank-up-${w.id}`}
                        onClick={() => rank.up?.()}><ArrowUp size={11} aria-hidden /></button>
                <button type="button" aria-label={`Move ${w.label} down`} title="Move down (Alt+↓)" disabled={!rank.down} data-testid={`px-rank-down-${w.id}`}
                        onClick={() => rank.down?.()}><ArrowDown size={11} aria-hidden /></button>
              </span>
            ) : null}
            <GatedButton permission="workflow_run:start" projectId={ctx.projectId} className="px-btn" data-size="s" data-testid={`px-work-start-${w.id}`}
                         onClick={() => void startNow()}><Play size={11} weight="fill" aria-hidden /> Start now</GatedButton>
            <Said text={said} />
          </span>
        ) : <RowLinks links={links} id={w.id} />}
      </div>
      {open ? (runs.length ? <RunIterationRows runs={runs} ctx={ctx} label={w.label} id={w.id} /> : <IterationRows w={w} ctx={ctx} />) : null}
    </>
  );
}

/** A TASK'S ITERATIONS, latest first (the work's `attempts`): each re-run, repair build or
 *  follow-up with its own number, status, times and links. A click opens that iteration's build. */
export function IterationRows({ w, ctx }: { w: WorkItem; ctx?: PxCtx }) {
  const n = w.attempts.length;
  return (
    <div className="wl-iters" role="list" aria-label={`Iterations of ${w.label}, latest first`} data-testid={`px-work-iterations-${w.id}`}>
      {w.attempts.map((t, i) => {
        const chip = t.state === "done" ? doneChip(t.status) : ITER_CHIP[t.state] ?? ITER_CHIP.done;
        const links = iterationLinks(t);
        return (
          <div key={t.id} role="listitem" className="px-wk wl-row wl-iter" data-testid={`px-work-iter-${t.id}`}
               onClick={(e) => { if (!(e.target as HTMLElement).closest("a,button")) { if (ctx) ctx.open("work", t.id); else if (t.build) navigateTo(pxHref(t.build)); } }}>
            <span className="wl-caret-cell" />
            <span className="wl-title"><span className="wl-n">{n - i}</span><span className="px-ell" title={t.title || t.label}>{t.label}</span></span>
            <span className="wl-status"><span className="px-tag" data-tone={chip.tone}>{chip.word}</span></span>
            <span className="wl-time" title="Kicked off">{dateTime(t.created_at) || "—"}</span>
            <span className="wl-time" title="Finished">{dateTime(finishedAt(t)) || "—"}</span>
            <RowLinks links={links} id={t.id} />
          </div>
        );
      })}
    </div>
  );
}

/** A TASK'S RUNS, latest first (Work panel v2: one row per task): each workflow run that tried
 *  it, with its number, status, times and its own Workflow · Build · Change links. A click opens
 *  that run's panel. */
function RunIterationRows({ runs, ctx, label, id }: { runs: WorkItem[]; ctx: PxCtx; label: string; id: string }) {
  return (
    <div className="wl-iters" role="list" aria-label={`Attempts of ${label}, latest first`} data-testid={`px-work-iterations-${id}`}>
      {runs.map((r, i) => {
        const chip = statusChip(r);
        return (
          <div key={r.id} role="listitem" className="px-wk wl-row wl-iter" data-testid={`px-work-iter-${r.id}`}
               onClick={(e) => { if (!(e.target as HTMLElement).closest("a,button")) ctx.open("work", r.id); }}>
            <span className="wl-caret-cell" />
            <span className="wl-title"><span className="wl-n">{runs.length - i}</span><span className="px-ell" title={r.title || r.label}>{r.run_number ? `Workflow #${r.run_number}` : r.label}{r.workflow ? <span className="px-faint"> · {r.workflow}</span> : null}</span></span>
            <span className="wl-status"><span className="px-tag" data-tone={chip.tone === "red" ? undefined : chip.tone}>{chip.word}</span></span>
            <span className="wl-time" title="Kicked off">{dateTime(r.created_at) || "—"}</span>
            <span className="wl-time" title="Finished">{dateTime(finishedAt(r)) || "—"}</span>
            <RowLinks links={workLinks(r).filter((l) => l.key !== "preview")} id={r.id} />
          </div>
        );
      })}
    </div>
  );
}

/** The row's own links (lib workLinks): Workflow #N · Build · Change #N as short muted chips,
 *  the ids on hover. Only the links that exist. */
export function RowLinks({ links, id }: { links: WorkLink[]; id: string }) {
  if (!links.length) return <span className="wr-links" aria-hidden />;
  return (
    <span className="wr-links" data-testid={`px-work-links-${id}`}>
      {links.map((l) => (
        <a key={l.key} className="wr-chip" href={pxHref(l.href)} title={l.title} data-k={l.key} data-testid={`px-work-${l.key}-${id}`}
           {...(l.external ? { target: "_blank", rel: "noreferrer noopener" } : {})}
           onClick={(e) => e.stopPropagation()}>{l.label}</a>
      ))}
    </span>
  );
}

// Never amber here: the Work tab's count badge is the one Needs-you signal on this screen.
const LATEST_DOT: Record<WorkState, string | undefined> = { ...DOT, needs_you: undefined, planned: undefined };

/** LATEST, at the top of Work: the project's newest Run, Build, Change and Preview, each a link
 *  with its work's status dot and how long ago it moved. One row; it wraps on a phone. When no
 *  piece of work carries a preview link, the project's own app preview (Overview's Your app) is
 *  the Preview. Dots: green, teal, red or neutral; never amber (the tab badge carries Needs you). */
export function LatestStrip({ items, now, app = null }: { items: WorkItem[]; now?: number; app?: YourApp | null }) {
  const clientNow = useNow(60_000);
  const effectiveNow = now ?? clientNow;
  const latest: LatestLink[] = useMemo(() => {
    const out = latestLinks(items, effectiveNow);
    if (!out.some((l) => l.key === "preview") && app?.href && app.state !== "none" && app.state !== "failed") {
      out.push({ key: "preview", label: "Preview", href: app.href, title: `The running preview · ${app.version_label}`, external: /^https?:\/\//.test(app.href),
                 work_id: "", work_label: app.version_label, state: app.state === "running" ? "done" : "planned", at: "", ago: "" });
    }
    return out;
  }, [items, effectiveNow, app]);
  if (!latest.length) return null;
  return (
    <div className="wl-latest" role="group" aria-label="Latest" data-testid="px-work-latest">
      <span className="wl-k">Latest</span>
      {latest.map((l) => (
        <a key={l.key} className="wl-item" href={pxHref(l.href)} title={l.work_id ? `${l.title} — ${l.work_label} · ${WORK_WORDS[l.state]}` : l.title}
           data-testid={`px-work-latest-${l.key}`} {...(l.external ? { target: "_blank", rel: "noreferrer noopener" } : {})}>
          <span className="px-dot" data-round data-s={LATEST_DOT[l.state]} aria-label={l.work_id ? WORK_WORDS[l.state] : l.state === "done" ? "Running" : "Not running"} />
          <b>{l.label}</b>
          {l.key === "build" || l.key === "preview" ? <span className="wl-what">{l.work_label}</span> : null}
          {l.ago ? <span className="wl-ago">· {l.ago}</span> : null}
        </a>
      ))}
    </div>
  );
}

/** The Needs-you group's heading note: only you can do these (said ONCE, not on every row), and
 *  the expired-but-answerable ones as one quiet link (what the old bar above the tabs carried). */
function NeedsHeadNote({ ctx }: { ctx: PxCtx }) {
  const older = ctx.overview.still_answerable;
  return (
    <span className="px-faint" style={{ fontWeight: 400 }}>only you can do these
      {older ? <> · <a href={pxHref(older.href)} data-testid="px-work-needs-older"
                       title="Their deadline passed with nothing applied; you can still answer them in Approvals">
        {older.count} older · {waitingSinceWords(older.since)}</a></> : null}</span>
  );
}
