"use client";

/**
 * NEW WORK, as a modal (wireframe new-project-v2/d-new-work.html; parity e-new-work-parity.html):
 * it replaces the Work tab's one-line composer and opens from the header's New work, from the bar
 * on the Work tab (typing there opens it with your words), from N, and from an Ask-Helm answer's
 * "New work · Edit" (`compose=1&compose_text=&compose_kind=`: prefilled, never sent).
 *
 *   ┌ New work · <project> its branch ────────────────────────────── ⤢ ✕ ┐
 *   │ Feature · Bug · Ticket or link        │ Talk it through            │
 *   │ [ multi-line box                    ] │  Helm: one question, quick │
 *   │ Task (Helm)                           │  replies; you reply freely │
 *   │  title · what changes · area (graph)  │  and the brief updates     │
 *   │  done when · risk   Looks right/Fix/↻ │  Open in Ask Helm          │
 *   │ Picked for you: Workflow · Priority · Estimate · Issue · Tell · Target · More │
 *   │ Plan: who does each step · readiness refusal (Start anyway, ticked)          │
 *   └ ≈ time · ≈ cost                                  Add to Next   ▶ Start ⌘↵ ┘
 *
 * Helm's understanding is the one agent pipeline's turn (POST …/work/understand); the chips are
 * this project's own record (GET …/work/plan?detail=true): the workflow per kind from its
 * installed mappings with its real steps and approvals, the estimate from its runs, its tracker,
 * targets and notification routes. Start goes through THE start door; Add to Next through the
 * plan route. No model, or no time: Start uses the words as written. Esc keeps the draft.
 */
import { PickSelect } from "../../components/pick-select";
import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";

import { useAreaKeydown } from "../../lib/area-keys";
import { createPortal } from "react-dom";
import {
  ArrowSquareOut, ArrowsIn, ArrowsOut, ArrowsVertical, Bug, CaretDoubleUp, CaretDown, ChatCircleDots, Check, Database, Equals, File as FileIcon,
  FileCode, FilePy, FileTs, FileTsx, GitBranch, GitMerge, GithubLogo, Globe, Graph, Hammer, Link as LinkIcon, ListPlus, MagnifyingGlass,
  CaretUp, CircleNotch, Eye, PaperPlaneTilt, Paperclip, PencilSimpleLine, Play, Plus, PlusCircle, RocketLaunch, SlidersHorizontal, Sparkle, Ticket, Trash, UserCircle, X,
} from "@phosphor-icons/react";

import { GatedButton, useGate } from "../../components/gated";
import { callAction } from "../../lib/call-action";
import { conveneFeaturePanelAction } from "../actions";
import { consoleHref as intentHref } from "../url-intent";
import { useFirstTimePerson } from "../../lib/first-time-person";
import { post } from "../workflows/delivery-api";
import { ReadinessPanel, unaccepted, type Readiness } from "../workflow-readiness-ui";
import { startBody, type StartView } from "../../lib/start-project";
import { startFormHref } from "../../lib/workflow-inputs";
import {
  dollarsAbout, estimateRangeWords, isMissingStatus, navigateTo, usePxRead, writePxUrl, type Agent, type PlanNode, type WorkKind,
} from "../../lib/project-experience";
import { FX_WORK_PLAN } from "../../lib/project-experience-fixtures";
import {
  MAX_BRIEF_CHARS, VIEW_ONLY_TIP, PRIORITIES, PRIORITY_WORDS, addToNext, anchorWords, composerApp, composerOnto, pickedWords, briefLength, issueIsBug, issueLinkIn, newDraftId, parsePlanDetail, planDetailPath, readDraft, startNewWork,
  QUALITY_RANK, briefSource, cardStatus, currentBrief, readingPercent, readingWords, startingWords, understand, workBody, writeDraft, type Brief, type BriefStatus, type QualityPresetKey, type ChatMsg, type IssueChoice, type IssueRead, type PlanDetail, type Priority, type Understanding,
} from "../../lib/new-work";
import { BriefCard, Marked, type BriefRow } from "./brief-card";
import { Face, Flow, Said } from "./kit";
import type { PxCtx } from "./project-page";
import { changeWords, projectIsLocal } from "../../lib/repo-links";
import { importAndStart, ticketWorkflow } from "../../lib/tickets";
import { RUN_PROFILES, profileWords, useDefaultProfile, type RunProfile } from "../../lib/run-profiles";
import { NewWorkTicket, RecognisesLine, useResolvedTicket } from "./new-work-ticket";
import { PRESET_ICON } from "../setup/quality-bar-row";
import { StartCardAgents } from "./start-card-agents";
import "./new-work.css";

export type Kind = WorkKind;
/** What a door opens it with; `fromBar`: the first keys typed in the Work tab's bar (a kept
 *  draft still comes back, with them added). */
export type Prefill = { text?: string; kind?: Kind; fromBar?: boolean;
  /** A door whose words were too long for its link (`compose_from=draft`): their length. The
   *  door kept them as this project's draft; if they are not there, the modal says so (AR-21). */
  fromCard?: number;
  /** The app it builds onto (AR-20): an "+ Add a feature" door's `app` (a build's run id or the
   *  app's key). Start sends it; the engine continues that app's branch and change. */
  app?: string;
  /** Runs › Run a workflow (re-walk 4, R4-8): the workflow picked there. It opens this project's
   *  own Start form on it, in the project; one that starts from a file opens its own form. */
  workflow?: string } | null;

const KINDS: { key: Kind; label: string; icon: typeof Sparkle; ph: string }[] = [
  { key: "feature", label: "Feature", icon: Sparkle, ph: "Describe it — e.g. \"let agents tag tickets by product\"" },
  { key: "bug", label: "Bug", icon: Bug, ph: "What's wrong — e.g. \"SLA timer ignores weekends\"" },
  { key: "ticket", label: "Ticket or link", icon: LinkIcon, ph: "Paste a Jira key (LEND-142) or a Jira, Plane or GitHub issue link" },
];
/** What a person may ask Helm before it asks anything (they send, Helm answers). */
const SUGGEST: Record<Kind, string[]> = {
  feature: ["What could break?", "Smaller first step?", "Similar work before?"],
  bug: ["How would you reproduce it?", "What else could break?", "Seen this before?"],
  ticket: ["What does the issue miss?", "Smaller first step?", "Similar work before?"],
};
/** The box's limit: the start door's own (AR-21, lib/new-work MAX_BRIEF_CHARS). */
const MAX = MAX_BRIEF_CHARS;
/** Text files ride in the words (a log, a stack trace); at most this much of each. */
const MAX_FILE_CHARS = 6000;
const TEXT_FILE = /\.(log|txt|md|json|ya?ml|csv|tsv|xml|html?|css|[jt]sx?|py|go|rb|java|kt|rs|sql|sh|toml|ini|env\.example|stack|trace)$/i;

/** Before BOSS answers (or on an engine without the plan route): the strip, said as typical. */
const TYPICAL: PlanNode[] = [
  { key: "plan", label: "Plan", type: "agent", agent: { name: "Juno", role_key: "pm", avatar: "" } },
  { key: "approve", label: "You approve", type: "you", agent: null },
  { key: "build", label: "Build", type: "todo", agent: null }, { key: "review", label: "Review", type: "todo", agent: null },
  { key: "pr", label: "PR", type: "todo", agent: null }, { key: "ship", label: "Staging", type: "todo", agent: null },
];
const NODE_ICON: Record<string, React.ReactNode> = {
  build: <Hammer size={11} aria-hidden />, review: <MagnifyingGlass size={11} aria-hidden />, pr: <GitMerge size={11} aria-hidden />,
  ship: <Globe size={11} aria-hidden />, design: <Sparkle size={11} aria-hidden />, approve: <GitMerge size={11} aria-hidden />,
};

const lines = (t: string) => (t ? t.split("\n").length : 0);
const fileIcon = (path: string) => (/\.py$/.test(path) ? FilePy : /\.tsx$/.test(path) ? FileTsx : /\.ts$/.test(path) ? FileTs
  : /migration|\.sql$/i.test(path) ? Database : /\.(js|jsx|go|rb|java|rs|kt)$/.test(path) ? FileCode : FileIcon);

type Status = BriefStatus;
type By = "default" | "helm" | "you" | "ticket";

/** THE WORK TAB's bar (the composer's place): click, press N, or start typing — the modal opens
 *  with your words. */
/** Whole seconds since `on` became true (0 while off): one clock for every count on the card —
 *  Helm's reading and Start's press. */
function useSecondsWhile(on: boolean): number {
  const [secs, setSecs] = useState(0);
  useEffect(() => {
    setSecs(0);
    if (!on) return undefined;
    const t0 = Date.now();
    const id = setInterval(() => setSecs(Math.floor((Date.now() - t0) / 1000)), 1000);
    return () => clearInterval(id);
  }, [on]);
  return secs;
}

export function NewWorkBar({ ctx, said }: { ctx: PxCtx; said?: { text: string; tone?: "red" | "green" } }) {
  const gate = useGate("workflow_run:start", ctx.projectId);
  // WITHOUT workflow_run:start the bar still opens New work, read-only (start card F / G9): who
  // would do each step and why; nothing typed here starts anything.
  return (
    <div className="px-nw-barwrap">
      <label className="px-nw-bar" data-testid="px-nw-bar" title={gate.allowed ? "Opens New work. Typing here opens it with your words." : VIEW_ONLY_TIP} data-can={gate.allowed ? "yes" : "no"}>
        {gate.allowed ? <PlusCircle size={16} aria-hidden style={{ color: "var(--accent-text)", flex: "none" }} />
          : <Eye size={16} aria-hidden style={{ color: "var(--text-faint, currentColor)", flex: "none" }} />}
        <span className="px-sr">New work</span>
        <input value="" placeholder={gate.allowed ? "New work: describe a feature, a bug, or paste a ticket link…" : "View only: see who would do each step…"}
               aria-label={gate.allowed ? "New work: describe a feature, a bug, or paste a ticket link" : "New work, view only"}
               data-testid="px-nw-bar-input" readOnly={!gate.allowed} data-mode={gate.allowed ? undefined : "view"} title={gate.allowed ? undefined : VIEW_ONLY_TIP}
               onClick={() => ctx.newWork?.()}
               onChange={(e) => { if (gate.allowed && e.target.value) ctx.newWork?.({ text: e.target.value, fromBar: true }); }}
               onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); ctx.newWork?.(); } }} />
        <span className="px-nw-kbd px-hide-phone" aria-hidden>N</span>
      </label>
      {said?.text ? <Said text={said.text} tone={said.tone} /> : null}
    </div>
  );
}

export function NewWorkModal({ ctx, prefill, onClose, onDone }: {
  ctx: PxCtx; prefill: Prefill; onClose: () => void;
  /** Started (run id) or planned: the page shows the row and says so. */
  onDone: (r: { runId?: string; said: string; tab: "work" | "roadmap" | null }) => void;
}) {
  const pid = ctx.projectId;
  // THE DRAFT: an Esc-kept draft comes back; a prefill (Ask Helm's Edit, typing in the bar) wins.
  const restored = useMemo(() => ((prefill?.text || prefill?.kind) && !prefill?.fromBar ? null : readDraft(pid)), [pid, prefill]);
  const [draftId] = useState(() => restored?.id ?? newDraftId());
  const [kind, setKind] = useState<Kind>(prefill?.kind ?? restored?.kind ?? "feature");
  const [text, setText] = useState(prefill?.fromBar && restored ? `${restored.text}${prefill.text ?? ""}` : prefill?.text ?? restored?.text ?? "");
  const [back, setBack] = useState(Boolean(restored));
  // PICKED FOR YOU folds into one line (W4a); "Change" opens the chips.
  const [pickedOpen, setPickedOpen] = useState(false);
  const [chat, setChat] = useState<ChatMsg[]>(restored?.chat ?? []);
  const [brief, setBrief] = useState<Brief | null>(restored?.brief ?? null);
  // THE WORDS THAT BRIEF WAS WRITTEN FROM (Q-1): it is shown and sent only while they are the box's.
  const [briefFor, setBriefFor] = useState(restored?.briefFor ?? "");
  const [status, setStatus] = useState<Status>(restored?.brief ? "ready" : "idle");
  const [confirmed, setConfirmed] = useState(Boolean(restored?.confirmed));
  const [editing, setEditing] = useState(false);
  const [fromChat, setFromChat] = useState<string[]>([]);
  const [issue, setIssue] = useState<IssueRead | null>(null);
  const [helm, setHelm] = useState<Agent | null>(ctx.overview.captain ?? null);
  const [graph, setGraph] = useState<{ indexed: boolean; files: number } | null>(null);
  const [talking, setTalking] = useState(false);
  const [reply, setReply] = useState("");
  const [priority, setPriority] = useState<{ v: Priority; by: By }>({ v: restored?.priority ?? "normal", by: restored?.priority ? "you" : "default" });
  const [notify, setNotify] = useState<{ v: string; by: By }>({ v: restored?.notify ?? "", by: restored?.notify ? "you" : "default" });
  const [issueChoice, setIssueChoice] = useState<IssueChoice>(restored?.issue ?? { mode: "none" });
  const [picked, setPicked] = useState<{ v: string; by: By }>(() => {
    const v = prefill?.workflow?.trim() || restored?.workflow || "";
    return { v, by: v ? "you" : "default" };
  });
  const [readFirst, setReadFirst] = useState("");
  const [pop, setPop] = useState<string | null>(null);
  const [full, setFull] = useState(false);
  const [editor, setEditor] = useState(false);
  const [wordsOpen, setWordsOpen] = useState(false);
  const [busy, setBusy] = useState<"" | "start" | "next" | "discuss">("");
  const firstTime = useFirstTimePerson(pid);
  const discussRef = useRef<() => void>(() => {});
  const discussFirstRef = useRef(false);
  const [said, setSaid] = useState<{ text: string; tone?: "red" | "green" }>(() => (
    prefill?.fromCard && (restored?.text.length ?? 0) < prefill.fromCard
      ? { text: `The words (${prefill.fromCard.toLocaleString("en-US")} characters) were too long to travel in a link and are not in this browser's draft. Open it again from where you wrote them.`, tone: "red" }
      : { text: "" }));
  const [refusal, setRefusal] = useState<Readiness | null>(null);
  const [startAnyway, setStartAnyway] = useState<string[]>([]);
  const [fileNote, setFileNote] = useState("");
  // THE START CARD'S SWAPS (BOSSAPP-1568): this run only, kept with the draft.
  const [agentPicks, setAgentPicks] = useState<Record<string, string>>(restored?.agents ?? {});
  const agentsEsc = useRef<(() => boolean) | null>(null);
  // The modal's right column, where the expanded Agents panel goes at 1600 (G).
  const [agentsSlot, setAgentsSlot] = useState<HTMLDivElement | null>(null);
  // The words the person left the box with: the card may ask the model about them (P2-4).
  const [settledText, setSettledText] = useState("");
  const box = useRef<HTMLTextAreaElement>(null);
  const sheet = useRef<HTMLDivElement>(null);
  const chatEnd = useRef<HTMLDivElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const turn = useRef(0);
  // The words last sent to Helm. A restored brief counts as read only for the words it was written
  // from: a draft whose words changed since (or an older draft, with no source) is read again.
  const lastRead = useRef(restored?.brief ? restored.briefFor ?? "" : "");
  const source = briefSource(kind, text);
  const sourceRef = useRef(source);
  sourceRef.current = source;
  const titleId = useId();
  // T3 (BOSSAPP-1047): a ticket key or link in the words is read from the connected ticket
  // system; Start then imports it and starts it from the ticket, on the workflow its type picks.
  const resolved = useResolvedTicket(pid, text, !ctx.demo);
  // READ-ONLY WITHOUT workflow_run:start (F / G9): nothing here starts or plans anything.
  const startGate = useGate("workflow_run:start", pid);
  const tkGate = useGate("work_tracker:write", pid);
  const chatGate = useGate("assistant:chat", pid);
  // THE PROFILE IT RUNS ON (BOSSAPP-1334): opens on the project's default; the person may pick.
  const defaultProfile = useDefaultProfile(pid, !ctx.demo);
  const [profilePick, setProfilePick] = useState<RunProfile | null>(null);
  const runProfile = profilePick ?? defaultProfile;
  // THE QUALITY BAR FOR THIS RUN (BOSSAPP-1362): opens on the chosen workflow's effective bar
  // (over the project's); a lower one needs settings:update (start_run checks it against the
  // same base), the same or stricter is anyone's.
  const [barPick, setBarPick] = useState<QualityPresetKey | null>(null);
  const lowerGate = useGate("settings:update", pid);
  const tk = resolved.state === "ready" ? resolved.ticket : null;

  // ── Helm's plan for this kind (and the picked workflow), with the chips' defaults ──────────
  // A Ticket whose issue is labelled a bug runs the project's bug workflow (its default).
  const planKind: Kind = kind === "ticket" && issueIsBug(issue) ? "bug" : kind;
  const [appPick, setAppPick] = useState(prefill?.app?.trim() ?? "");
  const newApp = appPick === "__new__";
  const anchorApp = newApp ? "" : appPick;
  const plan = usePxRead<PlanDetail>(planDetailPath(pid, planKind, picked.v, anchorApp, newApp), parsePlanDetail,
    { everyMs: 120_000, demo: () => parsePlanDetail({ ...FX_WORK_PLAN, kind: planKind, ...DEMO_DETAIL }) });
  const p = plan.data;
  const k = KINDS.find((x) => x.key === kind)!;
  // A workflow picked in Runs that a brief cannot start (it starts from a file) opens its own
  // Start form, as picking it from the Workflow chip does.
  const fromFile = !!prefill?.workflow && !!p?.options.find((o) => o.key === prefill.workflow && o.starts_from_file);
  useEffect(() => {
    if (!fromFile || !prefill?.workflow) return;
    onClose();
    navigateTo(startFormHref(pid, prefill.workflow));
  }, [fromFile]); // eslint-disable-line react-hooks/exhaustive-deps
  // ONE WORKFLOW CHOICE (BOSSAPP-1334): the ticket card's pick and the "Picked for you" chip are
  // the same value. A ticket sets it from its type and size (a Medium story is Major feature)
  // unless the person chose one; changing either changes both. Only a workflow this project
  // runs (the plan's own options) is picked for them.
  const tkSuggested = tk ? ticketWorkflow(tk) : "";
  useEffect(() => {
    if (!tk) { setPicked((x) => (x.by === "ticket" ? { v: "", by: "default" } : x)); return; }
    if (!p || !(p.optionDetail[tkSuggested] || p.workflow?.key === tkSuggested)) return;
    setPicked((x) => (x.by === "you" || x.v === tkSuggested ? x : { v: tkSuggested, by: "ticket" }));
  }, [tk, tkSuggested, p]);

  // ── keep the draft (Esc, ✕, a reload) ─────────────────────────────────────────────────────
  useEffect(() => {
    writeDraft(pid, { id: draftId, kind, text, chat, brief, briefFor, confirmed, priority: priority.by === "you" ? priority.v : null,
                      notify: notify.by === "you" ? notify.v : "", issue: issueChoice, workflow: picked.by === "you" ? picked.v : "", at: Date.now(),
                      agents: agentPicks });
  }, [pid, draftId, kind, text, chat, brief, briefFor, confirmed, priority, notify, issueChoice, picked, agentPicks]);

  // ── focus, Esc, ⌘↵ ─────────────────────────────────────────────────────────────────────────
  const startRef = useRef<() => void>(() => {});
  useEffect(() => {
    const opener = document.activeElement as HTMLElement | null;
    const t = box.current;
    if (t) { t.focus({ preventScroll: true }); t.setSelectionRange(t.value.length, t.value.length); }
    return () => { opener?.focus?.({ preventScroll: true }); };
  }, []);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  const layer = useRef({ pop, editor, full });
  layer.current = { pop, editor, full };
  useAreaKeydown((e) => {
    // A sheet above the composer (Start's consent, a step-up) answers its own keys: Esc closed
    // the composer behind the consent sheet and left the sheet up (walk A-3).
    if (aboveComposer()) return;
    if (e.key === "Escape") {
      e.preventDefault(); e.stopPropagation();
      if (agentsEsc.current?.()) return;
      if (layer.current.pop) setPop(null);
      else if (layer.current.editor) setEditor(false);
      else closeRef.current();
    } else if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault(); e.stopPropagation();
      startRef.current();
    }
  }, { target: "document", capture: true });
  // The chat scrolls inside its own list (never the modal): the newest line in view.
  useEffect(() => {
    const list = chatEnd.current?.parentElement;
    if (list) list.scrollTop = list.scrollHeight;
  }, [chat.length, talking]);

  // ── Helm's understanding: one turn of the one agent pipeline ─────────────────────────────
  const apply = useCallback((u: Understanding, how: "words" | "chat" | "rewrite", prev: Brief | null, src: string) => {
    if (u.agent) setHelm(u.agent);
    setIssue(u.issue);
    setGraph(u.graph);
    // AN ANSWER FOR OLDER WORDS (Q-1): the person changed the box while Helm read it. Its brief is
    // never shown; the read of the current words (already sent, or sent after the pause) answers.
    const stale = src !== sourceRef.current;
    if (u.status !== "understood" || !u.brief) {
      if (!prev && !stale) setStatus(u.status === "empty" ? "idle" : "fallback");
      if (how !== "words" && u.status !== "empty") {
        setChat((c) => [...c, { from: "helm", text: prev ? "I couldn't answer just now, so the brief stays as it was. Start works as it is." : u.reply || "I couldn't read it just now. Start uses your words as written." }]);
      }
      return;
    }
    if (stale) return;
    const b = u.brief;
    if (how === "chat" && prev) {
      const before = new Set(prev.done_when);
      const fresh = b.done_when.filter((d) => !before.has(d));
      if (fresh.length) setFromChat((f) => [...f, ...fresh.filter((d) => !f.includes(d))]);
    }
    setBrief(b);
    setBriefFor(src);
    setStatus("ready");
    if (how === "rewrite") setConfirmed(false);
    const firstRead = !chat.some((m) => m.from === "helm");
    const add: ChatMsg[] = [];
    if (how !== "words" || firstRead) {
      if (u.reply) add.push({ from: "helm", text: u.reply });
      if (u.ask) add.push({ from: "helm", text: u.ask.text, ask: true, replies: u.ask.replies });
    }
    if (u.applied.length && how !== "words") add.push({ from: "sys", text: `Brief updated · ${u.applied.join(" · ")}` });
    if (add.length) setChat((c) => [...c, ...add]);
    // What the person asked for in the chat sets the chips — never over a chip they set themselves.
    if (u.settings.priority) setPriority((x) => (x.by === "you" ? x : { v: u.settings.priority!, by: "helm" }));
    if (u.settings.notify) setNotify((x) => (x.by === "you" ? x : { v: u.settings.notify!, by: "helm" }));
    if (u.settings.workflow_key) setPicked((x) => (x.by === "you" ? x : { v: u.settings.workflow_key!, by: "helm" }));
  }, [chat]);

  const read = useCallback(async (how: "words" | "chat" | "rewrite", talk: ChatMsg[] = chat, hint = "") => {
    if (!chatGate.allowed) return;
    const words = text.trim();
    if (!words && !talk.length) return;
    const mine = ++turn.current;
    const src = briefSource(kind, text);
    // Helm is shown the card only when it was written from these words: a brief for older words
    // (scope the person has since deleted) is never handed back to be kept.
    const prev = briefFor === src ? brief : null;
    if (how === "words") { lastRead.current = src; setStatus("reading"); }
    else setTalking(true);
    try {
      let u: Understanding;
      try {
        u = await understand(pid, { kind, text: words, chat: talk, brief: prev, hint, draft: draftId, workflow_key: picked.v || undefined });
      } catch (e) {
        // Never left "reading": anything that throws is the no-model answer (Start uses the words).
        u = { status: "no_model", brief: null, reply: "", ask: null, applied: [], settings: {}, issue: null,
              graph: { indexed: false, files: 0 }, agent: null, why: e instanceof Error ? e.message : "no answer" };
      }
      if (mine !== turn.current && how === "words") return; // a newer read of the words won
      apply(u, how, prev, src);
    } finally {
      if (how !== "words") setTalking(false);
    }
  }, [apply, brief, briefFor, chat, draftId, kind, picked.v, pid, text]);

  // THE CARD IS FOR THE WORDS IN THE BOX (Q-1): `fresh` is the brief only while it was written from
  // them; `shown` is the card's state for them (a read coming → reading; none → your words).
  const fresh = currentBrief({ brief, source: briefFor, kind, text });
  const willRead = chatGate.allowed && text.trim().length >= 12 && !talking;
  const shown = cardStatus(status, Boolean(fresh), willRead);
  const confirmedNow = confirmed && Boolean(fresh);

  // HOW LONG HELM HAS BEEN READING (lib/new-work.ts readingWords): a model turn takes 15-40 s,
  // so the card counts it and, past the patience bound, says Start does not need it.
  const readSecs = useSecondsWhile(shown === "reading");

  // HOW LONG START HAS BEEN PRESSED (lib/new-work.ts startingWords; M-5): the press counts.
  const startSecs = useSecondsWhile(busy === "start");

  // Helm reads as you type (a pause, enough words), and again when the kind changes.
  useEffect(() => {
    if (confirmedNow || editing || talking) return;
    if (text.trim().length < 12 || lastRead.current === source) return;
    const t = setTimeout(() => { void read("words"); }, 1100);
    return () => clearTimeout(t);
  }, [text, kind, source, confirmedNow, editing, talking, read]);

  const send = (said0: string) => {
    const t = said0.trim();
    if (!t || talking) return;
    const next: ChatMsg[] = [...chat, { from: "you", text: t }];
    setChat(next);
    setReply("");
    void read("chat", next);
  };

  // ── the brief's rows (the shared card) ─────────────────────────────────────────────────────
  const b = fresh;
  const setB = (patch: Partial<Brief>) => setBrief((x) => (x ? { ...x, ...patch } : x));
  const doneMain = (b?.done_when ?? []).filter((d) => !fromChat.includes(d));
  const doneChat = (b?.done_when ?? []).filter((d) => fromChat.includes(d));
  const newFiles = (b?.area ?? []).filter((f) => f.new).length;
  const oldFiles = (b?.area ?? []).length - newFiles;
  const rows: BriefRow[] = b ? [
    { key: "title", label: "Title", value: <span className="px-ub-ttl" data-testid="px-ub-v-title">{b.title}</span>,
      edit: <input className="px-input" value={b.title} maxLength={120} onChange={(e) => setB({ title: e.target.value })} aria-label="Title" data-testid="px-ub-e-title" /> },
    { key: "what", label: "What changes", value: <span><Marked text={b.what_changes} added={b.added} /></span>,
      edit: <textarea className="px-input" rows={3} value={b.what_changes} maxLength={1200} onChange={(e) => setB({ what_changes: e.target.value })} aria-label="What changes" /> },
    { key: "area", label: "Area", sub: "code graph",
      value: b.area.length ? (
        <span className="px-ub-files">{b.area.map((f) => {
          const I = fileIcon(f.path);
          return <span key={f.path} data-new={f.new ? "" : undefined}><I size={12} aria-hidden /><span className="px-mono">{f.new ? `+ ${f.path}` : f.path}</span>{f.why ? <em>{f.why}</em> : null}</span>;
        })}</span>
      ) : <span className="px-faint">{graph && !graph.indexed ? "No code graph for this project yet, so no files are named." : "No file in the code graph matches these words."}</span>,
      edit: b.area.length ? <span className="px-ub-files">{b.area.map((f) => (
        <span key={f.path}><span className="px-mono">{f.path}</span>
          <button type="button" className="px-icon-btn" aria-label={`Remove ${f.path}`} onClick={() => setB({ area: b.area.filter((x) => x.path !== f.path) })}><Trash size={11} aria-hidden /></button></span>
      ))}</span> : undefined },
    { key: "done", label: "Done when",
      value: <ul>{doneMain.map((d, i) => <li key={i}><Marked text={d} added={b.added} /></li>)}</ul>,
      edit: <ListEdit items={b.done_when} onChange={(done_when) => setB({ done_when })} label="Criterion" /> },
    ...doneChat.map((d, i): BriefRow => ({ key: `chat${i}`, label: "+ from chat", fresh: true, value: <span>{d}</span> })),
    { key: "risk", label: "Risk",
      value: <span><span className="px-tag" data-tone={b.risk.level === "high" ? "red" : b.risk.level === "low" ? "green" : "amber"}>{b.risk.level[0].toUpperCase() + b.risk.level.slice(1)}</span>
        {b.risk.why ? <> <Marked text={b.risk.why} added={b.added} /></> : null}</span>,
      edit: <span className="px-row" style={{ gap: 6, flexWrap: "nowrap" }}>
        <PickSelect label="Risk" value={b.risk.level} testId="px-nw-risk" tip="How risky this change is"
                    onChange={(v) => setB({ risk: { ...b.risk, level: v as Brief["risk"]["level"] } })}
                    choices={[{ value: "low", label: "Low" }, { value: "medium", label: "Medium" }, { value: "high", label: "High" }]} />
        <input className="px-input" value={b.risk.why} onChange={(e) => setB({ risk: { ...b.risk, why: e.target.value } })} aria-label="Why" /></span> },
    ...(b.open_questions.length ? [{ key: "open", label: "Open", question: true,
      value: <ul>{b.open_questions.map((q, i) => <li key={i}>{q}</li>)}</ul> } as BriefRow] : []),
  ] : [
    { key: "title", label: "Title", skeleton: [70] }, { key: "what", label: "What changes", skeleton: [92, 60] },
    { key: "done", label: "Acceptance", skeleton: [80, 65, 72] }, { key: "risk", label: "Area · risk", skeleton: [50] },
  ].map((r) => ({ ...r, value: null }));
  const foldChips = b ? (
    <>
      <span className="px-nw-chip"><Check size={12} aria-hidden /> Done when <b>{b.done_when.length}</b></span>
      {doneChat.map((d) => <span key={d} className="px-nw-chip" data-tone="green"><Plus size={11} aria-hidden /> {d.length > 48 ? `${d.slice(0, 46)}…` : d}</span>)}
      {b.area.length ? <span className="px-nw-chip"><Graph size={12} aria-hidden /> {oldFiles} file{oldFiles === 1 ? "" : "s"}{newFiles ? ` + ${newFiles} new` : ""}</span> : null}
      <span className="px-tag" data-tone={b.risk.level === "high" ? "red" : b.risk.level === "low" ? "green" : "amber"}>Risk: {b.risk.level}</span>
    </>
  ) : null;
  const briefState = shown === "reading" ? "reading" : shown === "fallback" ? "fallback" : shown === "ready" && b ? (confirmedNow && !editing ? "confirmed" : "ready") : null;
  const updated = chat.some((m) => m.from === "sys");

  // ── what Start sends ───────────────────────────────────────────────────────────────────────
  const wfKey = picked.v || (planKind !== kind ? p?.workflow?.key ?? "" : "");
  const words = () => {
    const extra = readFirst.trim() ? `\n\nRead first:\n${readFirst.trim().split(/\n+/).map((l) => `- ${l.trim()}`).join("\n")}` : "";
    return `${text.trim()}${extra}`;
  };
  const fields = (anyway: string[]) => ({
    brief: shown === "ready" ? fresh : null, priority: priority.v, notify: notify.v, issue: issueChoice,
    ...(wfKey ? { workflow_key: wfKey } : {}), ...(anyway.length ? { start_anyway: anyway } : {}),
    ...(newApp ? { new_app: true } : anchorApp || p?.anchor?.runId ? { app: anchorApp || p?.anchor?.runId } : { infer_app: true }),
    ...(runProfile ? { profile: runProfile } : {}),
    ...(barPick && barPick !== projectBar ? { quality_bar: barPick } : {}),
  });
  const locked = Boolean(refusal) && unaccepted(refusal, startAnyway).length > 0;
  // The card is read once Helm has read the words (one judgment per read, never per keystroke).
  const agentsReady = shown === "ready" || shown === "fallback" || (shown === "idle" && (!chatGate.allowed || text.trim().length < 12));
  // THE BRIEF'S LENGTH (AR-21): never cut; a counter near the limit, Start held past it.
  const len = briefLength(words());
  // AN APP THAT IS NOT THIS PROJECT'S holds Start: it never quietly builds on main instead.
  const anchor = p?.anchor ?? null;
  const anchorBad = Boolean(p?.anchorError);
  // SEVERAL APPS AND NONE PICKED: not an error, a question the Application picker answers here.
  const view = composerApp({ appChoices: p?.appChoices ?? [], appPick, anchorError: p?.anchorError ?? "", anchor });
  const start = async () => {
    const t = words();
    if (!startGate.allowed) { setSaid({ text: startGate.reason, tone: "red" }); return; }
    if (!text.trim() || busy || locked || len.over || anchorBad) return;
    setBusy("start"); setSaid({ text: "" });
    if (tk) {
      // FROM A TICKET: one press imports it (unless BOSS has it) and starts it from the ticket.
      try {
        if (!tkGate.allowed) { setSaid({ text: tkGate.reason, tone: "red" }); return; }
        const r = await importAndStart(pid, tk, picked.v || tkSuggested || undefined, startAnyway, runProfile,
                                       barPick && barPick !== projectBar ? barPick : null);
        // NOT READY: the same checklist and "Start anyway" ticks as a start without a ticket.
        if (!r.ok && r.readiness) { setRefusal(r.readiness); return; }
        if (!r.ok) { setSaid({ text: r.error ?? "It didn't start.", tone: "red" }); return; }
        writeDraft(pid, null);
        onDone({ runId: r.runId || undefined, said: `Started from ${tk.key}.${r.note ? ` ${r.note}` : ""}`, tab: "work" });
      } finally { setBusy(""); }
      return;
    }
    try {
      let r = await startNewWork(pid, kind, t, { ...fields(startAnyway), ...(Object.keys(agentPicks).length ? { step_agents: agentPicks } : {}) });
      // NOT READY (409 from THE start door): the project's checklist, and Start anyway with ticks.
      if (!r.ok && r.readiness) { setRefusal(r.readiness as Readiness); return; }
      // AN ENGINE WITHOUT §3's POST: the project's normal start door.
      if (!r.ok && isMissingStatus(r.status)) {
        const view = await fetch(`/v1/projects/${encodeURIComponent(pid)}/start`, { cache: "no-store" }).then((x) => (x.ok ? x.json() : null)).catch(() => null);
        if (view) {
          const s = await post("start", { ...startBody(view as StartView, t), ...(startAnyway.length ? { start_anyway: startAnyway } : {}) });
          if (!s.ok && "readiness" in s && s.readiness) { setRefusal(s.readiness); return; }
          r = s.ok ? { ok: true, status: 200, body: {}, error: null } : { ok: false, status: 400, body: null, error: typeof s.error === "string" ? s.error : "It didn't start." };
        }
      }
      if (!r.ok) { setSaid({ text: r.error ?? "It didn't start.", tone: "red" }); return; }
      const planner = p?.nodes[0]?.agent?.name ?? p?.planner?.name ?? "Helm";
      const msg = r.demo ? "Sample mode — nothing was sent." : `Started — ${planner} is planning it.`;
      const issueError = typeof r.body?.issue_error === "string" ? ` ${r.body.issue_error}` : "";
      writeDraft(pid, null);
      onDone({ runId: typeof r.body?.run_id === "string" ? r.body.run_id : undefined, said: msg + issueError, tab: "work" });
    } finally { setBusy(""); }
  };
  startRef.current = () => { void (discussFirstRef.current ? discussRef.current() : start()); };
  // A FEATURE FOR AN APP THAT EXISTS IS DISCUSSED FIRST (engine meeting_discussion): the panel
  // is convened in "Discuss with me" for this app, and the person lands in its meeting room,
  // where they ask, push back and add ideas before anything is built. Its PRD builds onto the app.
  const discussApp = kind === "feature" && !newApp && !tk ? (p?.anchor?.runId || "") : "";
  // A FIRST-TIME PERSON (lib/first-time-person) discusses it first by default: Discuss it first
  // is the primary press (and ⌘↵); "Start now" stays one click away. Others keep Start.
  const discussFirst = Boolean(discussApp) && firstTime === true;
  const discuss = async () => {
    if (!discussApp || !text.trim() || busy || len.over || anchorBad) return;
    setBusy("discuss"); setSaid({ text: "" });
    try {
      const f = new FormData();
      f.set("project_id", pid);
      f.set("actor", ctx.actor);
      f.set("directive", words());
      f.set("extends_run_id", discussApp);
      f.set("pacing", "discuss");
      const r = await callAction(conveneFeaturePanelAction, undefined, "meeting:convene")(f);
      if (!r || r.ok === false) { setSaid({ text: r?.error ?? "The panel could not be convened.", tone: "red" }); return; }
      writeDraft(pid, null);
      if (typeof window !== "undefined") {
        navigateTo(intentHref(window.location.search, r.meeting_run_id
          ? { area: "meetings", meeting: r.meeting_run_id } : { area: "meetings" }));
      }
    } finally { setBusy(""); }
  };
  discussRef.current = () => { void discuss(); };
  discussFirstRef.current = discussFirst;
  const planNext = async () => {
    if (!startGate.allowed || !text.trim() || busy || len.over || anchorApp) return;
    setBusy("next"); setSaid({ text: "" });
    try {
      const r = await addToNext(pid, kind, words(), fields([]));
      if (!r.ok) { setSaid({ text: r.error ?? "It wasn't added.", tone: "red" }); return; }
      const at = typeof r.body?.position === "number" ? r.body.position : null;
      writeDraft(pid, null);
      onDone({ said: r.demo ? "Sample mode — nothing was sent." : `Added to Next${at ? ` (#${at})` : ""} — nothing started.`, tab: null });
    } finally { setBusy(""); }
  };

  // ── Open in Ask Helm, with the draft ──────────────────────────────────────────────────────
  const openAsk = () => {
    const summary = [
      `About new work I'm drafting (${k.label.toLowerCase()}):`, text.trim(),
      ...(b ? ["", `Your brief so far: ${b.title}.`, ...(b.done_when.length ? [`Done when: ${b.done_when.join("; ")}.`] : [])] : []),
      ...(chat.filter((m) => m.from === "you").length ? ["", `I said: ${chat.filter((m) => m.from === "you").map((m) => m.text).join(" / ")}`] : []),
    ].join("\n").slice(0, 1800);
    onClose();
    writePxUrl({ drawer: "captain", cap_draft: summary });
  };

  // ── attach: a log or a text file rides in the words ─────────────────────────────────────────
  const attach = async (files: FileList | null) => {
    setFileNote("");
    for (const f of Array.from(files ?? [])) {
      if (!TEXT_FILE.test(f.name) && !/^text\//.test(f.type) && f.type !== "application/json") {
        setFileNote(`${f.name}: only a log or a text file can ride with new work. Paste a link to a screenshot instead.`);
        continue;
      }
      try {
        const body = (await f.text()).slice(0, MAX_FILE_CHARS);
        // Never cut to the limit here: past it the counter and Start's message say so (AR-21).
        setText((t) => `${t}${t && !t.endsWith("\n") ? "\n" : ""}\n${f.name}:\n${body}`);
      } catch { setFileNote(`Could not read ${f.name}.`); }
    }
  };

  // ── the chips ────────────────────────────────────────────────────────────────────────────
  const est = p?.estimate ?? null;
  const wfName = p?.workflow ? p.workflow.name : plan.state === "loading" ? "Reading the plan…" : "Minor Feature";
  const steps = p?.steps ?? [];
  const approvals = steps.filter((s) => s.you);
  const nodes = p?.nodes.length ? p.nodes : TYPICAL;
  const d = p?.defaults ?? null;
  const qbar = d?.qualityBar ?? null;
  const projectBar: QualityPresetKey = qbar?.bar ?? "standard";
  const runBar: QualityPresetKey = barPick ?? projectBar;
  const target = d?.targets.find((t) => t.id === d.target) ?? d?.targets.find((t) => !t.prod) ?? null;
  const prod = d?.targets.find((t) => t.prod) ?? null;
  const repo = ctx.overview.project.repos[0];
  const tellWords = [...new Set((d?.tell.routes ?? []).flatMap((r) => r.words.split(/\s*·\s*/)).filter(Boolean))].join(" · ") || "Console";
  const issueWhere = d?.tracker ? `${d.tracker.name}${d.tracker.where ? ` · ${d.tracker.where}` : ""}` : "";
  const linked = issueChoice.mode === "link" ? issueChoice.url : issueLinkIn(text);
  const crew = useMemo(() => {
    const seen = new Map<string, Agent>();
    for (const n of nodes) if (n.agent && !seen.has(n.agent.name)) seen.set(n.agent.name, n.agent);
    for (const s of steps) if (s.agent && !seen.has(s.agent.name)) seen.set(s.agent.name, s.agent);
    return [...seen.values()];
  }, [nodes, steps]);
  const minutesTitle = est?.minutes_basis === "history"
    ? `Median agent time to the pull request over the last ${est.minutes_runs} run${est.minutes_runs === 1 ? "" : "s"} of this workflow here`
    : "The steps' typical time — no run of this workflow here yet";
  // THE ESTIMATE RANGE (G10): "Estimated: $0.40–$1.80" from this project's runs, or the
  // pricing-table fallback before it has any; the bare median only when no range came.
  const estWords = est ? [est.minutes ? `≈ ${est.minutes} min` : "", estimateRangeWords(est)].filter(Boolean).join(" · ") : "";

  const kinds = (
    <div className="px-nw-kinds">
      <div className="px-seg" role="tablist" aria-label="Kind of work" title="The kind picks the default workflow">
        {KINDS.map((x) => (
          <button key={x.key} type="button" role="tab" aria-selected={kind === x.key} aria-pressed={kind === x.key} data-testid={`px-compose-${x.key}`}
                  onClick={() => { setKind(x.key); if (picked.by !== "you") setPicked({ v: "", by: "default" }); setPop(null); }}>
            <x.icon size={13} aria-hidden /> {x.label}</button>
        ))}
      </div>
      <span className="px-faint px-hide-phone" style={{ fontSize: ".56rem" }}>A link pasted on any tab is read too</span>
    </div>
  );

  const showWords = !(confirmedNow && !editing && !wordsOpen) || !b;
  const box_ = (
    <div className="px-nw-in" data-full={editor ? "" : undefined} data-testid="px-nw-in">
      <span className="px-nw-kind" aria-hidden><k.icon size={18} weight="fill" /></span>
      <label className="px-sr" htmlFor="px-compose-text">Describe the work</label>
      {/* No maxLength: a browser cut a 2,080-character brief at 2,000 without a word (AR-21). */}
      <textarea id="px-compose-text" ref={box} className="px-nw-txt" value={text} placeholder={k.ph} aria-invalid={len.over || undefined}
                rows={editor ? 18 : Math.min(12, Math.max(4, lines(text)))} inputMode={kind === "ticket" ? "url" : undefined}
                data-testid="px-compose-text"
                onChange={(e) => { setText(e.target.value); setBack(false); if (confirmed) setConfirmed(false); }}
                onBlur={() => setSettledText(text)}
                onPaste={(e) => { if (e.clipboardData.files.length) { e.preventDefault(); void attach(e.clipboardData.files); } }}
                onDragOver={(e) => e.preventDefault()} onDrop={(e) => { if (e.dataTransfer.files.length) { e.preventDefault(); void attach(e.dataTransfer.files); } }} />
      <div className="px-nw-tools">
        <button type="button" className="px-icon-btn" title={editor ? "Back to the modal" : "Full-screen editor"} aria-label={editor ? "Close the full-screen editor" : "Full-screen editor"}
                aria-pressed={editor} onClick={() => setEditor((v) => !v)} data-testid="px-nw-editor">{editor ? <ArrowsIn size={13} /> : <ArrowsOut size={13} />}</button>
        <button type="button" className="px-icon-btn" title="Attach a log or a text file" aria-label="Attach a log or a text file" onClick={() => picker.current?.click()} data-testid="px-nw-attach">
          <Paperclip size={13} /></button>
        <input ref={picker} type="file" multiple hidden onChange={(e) => { void attach(e.target.files); e.target.value = ""; }} />
      </div>
      <div className="px-nw-in-foot">
        <span><ArrowsVertical size={11} aria-hidden /> {Math.max(1, lines(text))} line{Math.max(1, lines(text)) === 1 ? "" : "s"} · grows</span><span aria-hidden>·</span>
        <span>⇧↵ new line · ⌘↵ start</span>
        <span className="px-spacer" />
        {len.count ? <span className="px-nw-count" data-testid="px-nw-count" data-over={len.over || undefined}>{len.count}</span> : null}
        {linked ? <span className="px-nw-chip" data-tone="blue" data-testid="px-nw-link"><GithubLogo size={11} aria-hidden /> {issue?.read ? `${issue.label} · ${issue.title.slice(0, 40)}` : "issue link · Helm reads it"}</span>
          : len.count ? null : <span className="px-hide-phone">{shown === "idle" ? "Helm reads as you type" : `${text.length.toLocaleString("en-US")} / ${MAX.toLocaleString("en-US")}`}</span>}
      </div>
      {fileNote ? <p className="px-nw-note" role="alert">{fileNote}</p> : null}
    </div>
  );
  const folded = (
    <button type="button" className="px-nw-in px-nw-in-fold" onClick={() => setWordsOpen(true)} title="Your words, folded once the brief is confirmed · click to open" data-testid="px-nw-words-fold">
      <span className="px-nw-kind" aria-hidden><k.icon size={15} weight="fill" /></span>
      <span className="px-ell" style={{ flex: 1, minWidth: 0 }}>{text.replace(/\s+/g, " ")}</span>
      <span className="px-nw-chip" data-tone="blue"><CaretDown size={11} aria-hidden /> {lines(text)} line{lines(text) === 1 ? "" : "s"}</span>
    </button>
  );

  const hasHelm = chat.some((m) => m.from === "helm");
  const lastAsk = [...chat].reverse().find((m) => m.from !== "sys");
  const replies = lastAsk?.from === "helm" && lastAsk.ask ? lastAsk.replies ?? [] : [];
  const side = (
    <aside className="px-nw-side" aria-label="Talk it through with Helm" data-testid="px-nw-chat">
      <div ref={setAgentsSlot} className="sca-slot" />
      <div className="px-row" style={{ gap: 8 }}>
        <Face agent={helm ?? { name: "Helm", role_key: "engineering_captain" }} size={22} state={talking ? "working" : "idle"} />
        <b className="px-nw-h">Talk it through</b>
      </div>
      <div className="px-nw-msgs" role="log" aria-live="polite" data-testid="px-nw-msgs">
        {!chat.length ? (
          <>
            <p className="px-faint" style={{ fontSize: ".6rem", lineHeight: 1.5, margin: 0 }}>
              {helm?.name ?? "Helm"} asks a question or two once it has read your words and the code. Optional: you can start without answering.</p>
            <div className="px-nw-sugs">{SUGGEST[kind].map((q) => (
              <button key={q} type="button" className="px-nw-sug" onClick={() => send(q)} disabled={!text.trim() || talking} data-testid="px-nw-suggest">{q}</button>
            ))}</div>
          </>
        ) : null}
        {chat.map((m, i) => {
          if (m.from === "sys") return <span key={i} className="px-nw-sys"><Check size={11} weight="bold" aria-hidden /> {m.text}</span>;
          return (
            <div key={i} className="px-nw-msg" data-from={m.from} data-chat-turn={m.from === "helm" ? "assistant" : "user"}
                 data-ask={m.ask ? "" : undefined} data-testid={`px-nw-msg-${m.from}`}>
              <span data-chat-label>
                {m.from === "helm" && <Face agent={helm ?? { name: "Helm", role_key: "engineering_captain" }} size={16} />}
                {m.from === "helm" ? helm?.name ?? "Helm" : "You"}
              </span>
              {m.text}
            </div>
          );
        })}
        {replies.length && !talking ? (
          <div className="px-nw-sugs" data-testid="px-nw-replies">{replies.map((r) => (
            <button key={r} type="button" className="px-nw-sug" data-quick="" onClick={() => send(r)}>{r}</button>
          ))}</div>
        ) : null}
        {talking ? <div className="px-nw-msg px-nw-typing" data-from="helm" aria-label={`${helm?.name ?? "Helm"} is thinking`}><i /><i /><i /></div> : null}
        <div ref={chatEnd} />
      </div>
      <form className="px-nw-composer" onSubmit={(e) => { e.preventDefault(); send(reply); }}>
        <ChatCircleDots size={14} aria-hidden />
        <input value={reply} onChange={(e) => setReply(e.target.value)} maxLength={1000} aria-label={`Reply to ${helm?.name ?? "Helm"}`}
               placeholder={confirmedNow ? `Ask ${helm?.name ?? "Helm"}…` : `Reply to ${helm?.name ?? "Helm"}, or ask anything…`} data-testid="px-nw-reply"
               disabled={!text.trim() && !hasHelm} />
        <button type="submit" className="px-icon-btn" aria-label="Send" disabled={!reply.trim() || talking} data-testid="px-nw-send"><PaperPlaneTilt size={14} /></button>
      </form>
      <button type="button" className="px-linkbtn px-nw-ask" onClick={openAsk} title="Continue in Ask Helm, with this draft carried along" data-testid="px-nw-open-ask">
        <ArrowSquareOut size={11} aria-hidden /> Open in Ask {helm?.name ?? "Helm"}</button>
    </aside>
  );

  const chip = (key: string, props: { label: React.ReactNode; value: React.ReactNode; sub?: React.ReactNode; wide?: boolean; tone?: "you"; dashed?: boolean;
                                       title?: string; testid?: string; popover?: React.ReactNode; noPop?: boolean }) => {
    // The Workflow chip's popover has two pages: the workflows, and the chosen one's Steps.
    const isOpen = pop === key || (key === "workflow" && pop === "steps");
    return (
    <div className="px-nw-def" data-wide={props.wide ? "" : undefined} data-t={props.tone} data-dashed={props.dashed ? "" : undefined} data-open={isOpen ? "" : undefined}>
      <button type="button" className="px-nw-def-b" title={props.title} aria-haspopup={props.noPop ? undefined : "dialog"} aria-expanded={props.noPop ? undefined : isOpen}
              onClick={props.noPop ? undefined : () => setPop(isOpen ? null : key)} data-testid={props.testid ?? `px-nw-chip-${key}`} tabIndex={props.noPop ? -1 : 0}>
        <span className="px-lbl">{props.label}{props.noPop ? null : <CaretDown size={10} aria-hidden className="px-nw-caret" />}</span>
        <span className="px-nw-v">{props.value}</span>
        {props.sub ? <span className="px-nw-s">{props.sub}</span> : null}
      </button>
      {isOpen && props.popover ? <div className="px-nw-pop" ref={placePop} role="dialog" aria-label={typeof props.label === "string" ? props.label : key}>{props.popover}</div> : null}
    </div>
    );
  };

  const workflowPop = p ? (
    <>
      <div className="px-nw-pop-h"><b>Workflow for this work</b><span className="px-faint">this project&apos;s workflows</span></div>
      <div className="px-nw-wfs" role="listbox" aria-label="Workflow for this work" data-testid="px-compose-workflows">
        {p.options.map((o) => {
          const od = p.optionDetail[o.key];
          return (
            <button key={o.key} type="button" role="option" aria-selected={p.workflow?.key === o.key} className="px-nw-wf" data-testid={`px-compose-wf-${o.key}`} title={o.detail || undefined}
                    onClick={() => {
                      // A workflow a brief cannot start (it starts from a file) opens its own Start form.
                      if (o.starts_from_file) { onClose(); navigateTo(startFormHref(pid, o.key)); return; }
                      setPicked({ v: o.key, by: "you" }); setPop(null);
                    }}>
              <span className="px-row" style={{ gap: 6 }}>
                {p.workflow?.key === o.key ? <Check size={11} weight="bold" aria-hidden /> : <span style={{ width: 11 }} aria-hidden />}
                <b>{o.name}</b>{o.fits ? <span className="px-tag" data-tone="green">fits a {planKind === "bug" ? "bug" : "feature"}</span> : null}
                {od?.steps ? <span className="px-nw-mini" aria-hidden>{Array.from({ length: Math.min(od.steps, 14) }, (_, i) => <i key={i} data-y={i < od.approvals.length ? "" : undefined} />)}</span> : null}
              </span>
              <small>{[od?.steps ? `${od.steps} steps` : "", od?.approvals.length ? `you approve ${od.approvals.join(", ")}` : "",
                       od?.minutes ? `≈ ${od.minutes} min` : "", od && od.usd !== null ? `≈ ${dollarsAbout(od.usd)}` : "", od?.was ? `was “${od.was}”` : ""].filter(Boolean).join(" · ")}</small>
            </button>
          );
        })}
      </div>
      <div className="px-nw-pop-f">
        {picked.v ? <button type="button" className="px-linkbtn" data-testid="px-compose-wf-default" onClick={() => { setPicked({ v: "", by: "default" }); setPop(null); }}>Back to the project&apos;s default</button> : <span />}
        <span className="px-spacer" />
        <button type="button" className="px-linkbtn" onClick={() => setPop("steps")} data-testid="px-nw-steps-open">Steps</button>
      </div>
    </>
  ) : <p className="px-faint">Reading this project&apos;s workflows…</p>;
  const stepsPop = (
    <>
      <div className="px-nw-pop-h"><b>{wfName} · steps</b><span className="px-faint">who does each</span></div>
      <ol className="px-nw-steps" data-testid="px-nw-steps">
        {steps.map((s, i) => (
          <li key={`${s.id}-${i}`} data-you={s.you ? "" : undefined}>
            <span className="px-nw-stn" data-s={s.you ? "you" : undefined} data-testid="px-nw-step-n">{i + 1}</span>
            <span className="px-ell">{s.label}</span>
            {s.you ? <span className="px-nw-you">you approve{s.approve ? ` ${s.approve}` : ""}</span> : s.agent ? <span className="px-row" style={{ gap: 4 }}><Face agent={s.agent} size={16} />{s.agent.name}</span> : <span />}
          </li>
        ))}
      </ol>
      <div className="px-nw-pop-f"><button type="button" className="px-linkbtn" onClick={() => setPop("workflow")}>Back to workflows</button></div>
    </>
  );

  const defs = (
    <div className="px-nw-defs" data-testid="px-compose-plan" data-state={p ? "ready" : plan.state}>
      {chip("workflow", {
        wide: true, tone: approvals.length ? "you" : undefined, testid: "px-compose-change",
        title: `${picked.v ? "Picked" : `Default for a ${planKind === "bug" ? "bug" : kind === "ticket" ? "ticket" : "feature"}`} · change picks another of this project's workflows`,
        label: <>Workflow{!picked.v ? <span className="px-nw-auto" title="Picked for you from the kind">AUTO</span> : picked.by === "helm" ? <span className="px-nw-auto">HELM</span>
          : picked.by === "ticket" ? <span className="px-nw-auto" title="Picked from the ticket's type and size">TICKET</span> : null}</>,
        value: <span data-testid="px-compose-workflow" className="px-ell"><span title={p?.workflow?.why ? `Start runs ${p.workflow.name}: ${p.workflow.why}` : undefined}>{wfName}</span>
          {p?.workflow?.why ? <span className="px-faint" style={{ fontWeight: 400, fontSize: ".54rem" }}> · {p.workflow.why}</span> : null}</span>,
        sub: steps.length ? (
          // EVERY STEP KEEPS ITS NUMBER (stranger test r2: a hand in place of 3 and 9 read as a
          // strip that skipped numbers). A step you approve is the amber circle, said on its tip.
          <span className="px-nw-strip">
            <span className="px-nw-st" aria-hidden>{steps.slice(0, 14).map((s, i) => (
              <React.Fragment key={`${s.id}-${i}`}>{i ? <span className="px-nw-stw" /> : null}<span className="px-nw-stn" data-s={s.you ? "you" : undefined} title={`${s.label}${s.you ? ` · you approve ${s.approve || "it"}` : ""}`}>{i + 1}</span></React.Fragment>
            ))}</span>
            <span>{steps.length} steps{approvals.length ? <> · <b className="px-nw-amber">{approvals.length} you approve: {approveWords(approvals)}</b></> : " · no approvals"}</span>
          </span>
        ) : undefined,
        popover: pop === "steps" ? stepsPop : workflowPop,
      })}
      {chip("priority", {
        label: "Priority", title: "Where it lands in Planned, and how Marshal ranks it",
        value: <>{priority.v === "high" || priority.v === "urgent" ? <CaretDoubleUp size={13} weight="bold" style={{ color: "var(--amber)" }} aria-hidden /> : <Equals size={13} style={{ color: "var(--faint)" }} aria-hidden />}
          <span data-testid="px-nw-priority">{PRIORITY_WORDS[priority.v]}</span></>,
        sub: priority.by === "helm" ? "set in chat" : priority.by === "you" ? "you set it" : "Marshal ranks it",
        popover: (
          <div role="radiogroup" aria-label="Priority" className="px-nw-radios">
            {PRIORITIES.map((x) => (
              <button key={x} type="button" role="radio" aria-checked={priority.v === x} data-testid={`px-nw-prio-${x}`}
                      onClick={() => { setPriority({ v: x, by: "you" }); setPop(null); }}>{priority.v === x ? <Check size={11} weight="bold" aria-hidden /> : <span style={{ width: 11 }} />}{PRIORITY_WORDS[x]}</button>
            ))}
          </div>
        ),
      })}
      {chip("profile", {
        label: "Profile", title: "How much checking the build gets. It opens on this project's default.",
        value: <span data-testid="px-nw-profile">{profileWords(runProfile)}</span>,
        sub: profilePick ? "you set it" : "project default",
        popover: (
          <div role="radiogroup" aria-label="Profile" className="px-nw-radios">
            {RUN_PROFILES.map((x) => (
              <button key={x.key} type="button" role="radio" aria-checked={runProfile === x.key} data-testid={`px-nw-profile-${x.key}`} title={x.tip}
                      onClick={() => { setProfilePick(x.key); setPop(null); }}>{runProfile === x.key ? <Check size={11} weight="bold" aria-hidden /> : <span style={{ width: 11 }} />}{x.label}{x.key === defaultProfile ? " · project default" : ""}</button>
            ))}
          </div>
        ),
      })}
      {qbar ? chip("quality", {
        label: "Quality", title: "What blocks this build and what becomes a follow-up. It opens on this project's bar.",
        value: <span className="px-row" style={{ gap: 4 }} data-testid="px-nw-quality">{(() => { const I = PRESET_ICON[runBar]; return <I size={13} aria-hidden />; })()}
          {qbar.presets.find((x) => x.key === runBar)?.label ?? runBar}</span>,
        sub: barPick && barPick !== projectBar ? "you set it" : qbar.fromWorkflow ? "workflow's bar" : "project bar",
        popover: (
          <>
            <div role="radiogroup" aria-label="Quality bar" className="px-nw-radios">
              {qbar.presets.map((x) => {
                const I = PRESET_ICON[x.key];
                const lower = QUALITY_RANK[x.key] < QUALITY_RANK[projectBar];
                const held = lower && !lowerGate.allowed;
                return (
                  <button key={x.key} type="button" role="radio" aria-checked={runBar === x.key} className="px-nw-opt"
                          disabled={held} data-testid={`px-nw-quality-${x.key}`}
                          title={held ? `Lower than this work's bar: ${lowerGate.reason || "needs settings:update"}` : x.line}
                          onClick={() => { setBarPick(x.key); setPop(null); }}>
                    <I size={13} weight={runBar === x.key ? "fill" : "regular"} aria-hidden />
                    <b>{x.label}</b>{x.key === projectBar ? <span className="px-faint"> · {qbar.fromWorkflow ? "workflow's bar" : "project bar"}</span> : null}
                    <small>{held ? "Lower than this work's bar: needs an owner or admin" : x.line}</small>
                  </button>
                );
              })}
            </div>
            {qbar.always ? <p className="px-faint" style={{ margin: "6px 2px 0", fontSize: ".54rem" }} data-testid="px-nw-quality-always">{qbar.always}</p> : null}
          </>
        ),
      }) : null}
      {chip("estimate", {
        label: "Estimate", noPop: true, title: est ? minutesTitle : "BOSS prices a workflow from its own runs in this project",
        value: est ? (
          <span className="px-mono" style={{ fontSize: ".6rem" }}>
            {est.minutes ? <span data-testid="px-compose-est-min" title={minutesTitle}>≈ {est.minutes} min</span> : null}
            {est.minutes && est.usd !== null ? " · " : null}
            {est.usd !== null ? <span data-testid="px-compose-est-usd" title={`Median cost of the last ${est.usd_runs} run${est.usd_runs === 1 ? "" : "s"} of this workflow here`}>≈ {dollarsAbout(est.usd)}</span> : null}
          </span>
        ) : <span className="px-faint">—</span>,
        sub: est ? (est.usd === null ? <span data-testid="px-compose-est-usd-none" title="BOSS prices a workflow from its own runs in this project">cost after its first run</span>
          : est.minutes_basis === "history" ? `from ${est.minutes_runs} run${est.minutes_runs === 1 ? "" : "s"} here` : `from ${est.usd_runs} run${est.usd_runs === 1 ? "" : "s"} here`) : undefined,
      })}
      {chip("issue", {
        label: "Issue", dashed: issueChoice.mode === "none" && !linked, title: "Link a GitHub or Plane issue, or have BOSS create one",
        value: issueChoice.mode === "create" ? <><GithubLogo size={13} aria-hidden /> creates one</> : linked ? <><Ticket size={13} aria-hidden /> {issue?.label || "linked"}</>
          : <span className="px-faint" style={{ fontWeight: 500 }}>+ link or create</span>,
        sub: issueWhere || "no tracker yet",
        popover: <IssuePop where={issueWhere} canCreate={Boolean(d?.tracker)} choice={issueChoice} linkedFromWords={issueLinkIn(text)}
                           onChoose={(c) => { setIssueChoice(c); setPop(null); }} />,
      })}
      {chip("tell", {
        label: "Tell", title: "Who hears when it needs someone or finishes",
        value: <><UserCircle size={14} aria-hidden /> <span className="px-ell" data-testid="px-nw-tell">{notify.v ? `${tellWords} + ${notify.v}` : tellWords}</span></>,
        sub: notify.by === "helm" ? "set in chat" : "on merge, on stuck",
        popover: <TellPop routes={d?.tell.routes ?? []} value={notify.v} onChange={(v) => setNotify({ v, by: "you" })} projectId={pid} />,
      })}
      {chip("target", {
        label: "Target", title: "Where it is deployed after merge",
        value: target ? <span className="px-ell">{target.label.toLowerCase()}{target.port ? ` · :${target.port}` : ""}</span> : <span className="px-faint" style={{ fontWeight: 500 }}>none yet</span>,
        sub: prod ? "prod only with you" : target ? "after you merge" : "set one in Deployments",
        popover: (
          <>
            <div className="px-nw-pop-h"><b>Where it deploys</b></div>
            {d?.targets.length ? <ul className="px-nw-list">{d.targets.map((t) => (
              <li key={t.id}><Globe size={12} aria-hidden /> <b>{t.label}</b> <span className="px-faint px-ell">{t.app}{t.url ? ` · ${t.url.replace(/^https?:\/\//, "")}` : ""}</span>
                {t.prod ? <span className="px-nw-you">only with you</span> : t.id === target?.id ? <span className="px-tag" data-tone="green">after merge</span> : null}</li>
            ))}</ul> : <p className="px-faint" style={{ margin: 0 }}>This project has no deploy target yet; the run stops before deploying.</p>}
            <div className="px-nw-pop-f"><button type="button" className="px-linkbtn" onClick={() => { onClose(); ctx.tab("deployments"); }}>Open Deployments</button></div>
          </>
        ),
      })}
      {chip("more", {
        label: "More", dashed: true, title: "Crew · connector · branch · read first",
        value: <span className="px-faint" style={{ fontWeight: 500 }}>{readFirst ? "read first · " : ""}crew · connector · branch</span>,
        popover: (
          <>
            <div className="px-nw-pop-h"><b>More</b></div>
            <div className="px-nw-more">
              <span className="px-lbl">Crew</span>
              <span className="px-row" style={{ gap: "4px 10px", flexWrap: "wrap" }}>{crew.length ? crew.map((a) => <span key={a.name} className="px-row" style={{ gap: 4, flex: "none" }}><Face agent={a} size={18} />{a.name}</span>) : <span className="px-faint">from the workflow&apos;s steps</span>}
                <button type="button" className="px-linkbtn" onClick={() => { onClose(); ctx.tab("settings", { section: "team" }); }}>Change</button></span>
              <span className="px-lbl">Branch</span>
              <span className="px-row" style={{ gap: 6, alignItems: "flex-start" }}><GitBranch size={12} aria-hidden style={{ flex: "none", marginTop: 2 }} />{repo ? <span className="px-mono" style={{ overflowWrap: "anywhere" }} data-testid="px-nw-onto">{repo.full_name} · onto {anchor?.branch || repo.branch || "main"}</span> : <span className="px-faint">no repository yet</span>}</span>
              <span className="px-lbl">Connector</span>
              <span><a className="px-linkbtn" href={`?project_id=${encodeURIComponent(pid)}&area=skills`}>Add a connector</a> <span className="px-faint">the build uses this project&apos;s connected ones</span></span>
              <label className="px-lbl" htmlFor="px-nw-read">Read first</label>
              <textarea id="px-nw-read" className="px-input" rows={2} value={readFirst} onChange={(e) => setReadFirst(e.target.value)} placeholder="A doc, a file or a link the crew reads first (one per line)" data-testid="px-nw-readfirst" />
            </div>
          </>
        ),
      })}
    </div>
  );

  const pickedLine = pickedWords({
    workflow: wfName, priority: PRIORITY_WORDS[priority.v], profile: profileWords(runProfile),
    quality: qbar ? qbar.presets.find((x) => x.key === runBar)?.label ?? runBar : "",
    issue: issueChoice.mode === "create" ? "creates an issue" : linked ? "issue linked" : "no issue",
  });
  const showPlan = Boolean(b) || Boolean(p);
  const planBox = showPlan ? (
    <div className="px-nw-plan">
      <div className="px-row"><span className="px-lbl">Plan</span><span className="px-spacer" /><span className="px-faint" style={{ fontSize: ".54rem" }}>Nothing reaches prod without you</span></div>
      <Flow testid="px-compose-strip" nodes={nodes.map((n) => ({
        label: n.type === "you" && /approve/i.test(n.label) && n.key !== "approve" ? n.label : n.key === "pr" ? changeWords(projectIsLocal(ctx.overview?.project?.repos)).station : n.label,
        type: n.type === "you" ? "waiting" : n.type === "agent" ? "agent" : "todo",
        icon: n.type === "agent" && n.agent ? <Face agent={n.agent} size={16} /> : NODE_ICON[n.key] ?? (n.key === "ship" ? <RocketLaunch size={11} aria-hidden /> : null),
      }))} />
    </div>
  ) : null;

  const gate = useGate("workflow_run:start", pid);
  const n = lines(text);
  const modal = (
    <div className="px px-nw-portal">
    <div className="px-sheet-wrap px-nw-wrap" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div ref={sheet} className="px-sheet px-nw" data-full={full ? "" : undefined} data-editor={editor ? "" : undefined} role="dialog" aria-modal="true" aria-labelledby={titleId} data-testid="px-composer">
        <div className="px-sheet-h px-nw-head">
          <span className="px-ico" data-c="teal" aria-hidden><PencilSimpleLine size={16} /></span>
          {/* W4a: "Change HelpDesk onto main" — the one primary action's own name (G1). */}
          <h2 id={titleId} className="px-nw-title" data-testid="px-nw-title">{newApp ? "New app" : "Change"}
            {/* ONE TITLE RULE (#489 + #491): lib composerOnto = app + ontoWords, raw branch in the tooltip. */}
            {!newApp ? <span className="px-nw-onto" data-testid="px-nw-title-onto" title={composerOnto(anchor, ctx.overview.project.name, repo?.branch).title}>
              {" "}{composerOnto(anchor, ctx.overview.project.name, repo?.branch).words}</span> : null}</h2>
          {anchorApp || anchor || anchorBad ? (
            // AN APP'S DOOR (AR-20): which app, which branch and which change Start builds onto.
            <span className="px-tag px-nw-anchor" data-testid="px-nw-anchor" data-tone={view.choose ? "amber" : anchorBad ? "red" : undefined}
                  title={anchor ? `Builds onto ${anchor.app}'s branch ${anchor.branch} and its open change, as Change it does` : view.choose ? view.held : anchorBad ? p?.anchorError : "Finding the app…"}>
              <GitBranch size={11} aria-hidden /> <span className="px-ell">{anchor ? anchorWords(anchor) : view.choose ? "Pick the app" : anchorBad ? p?.anchorError : "finding the app…"}</span></span>
          ) : null}
          {back ? <span className="px-faint px-hide-phone" style={{ fontSize: ".56rem" }} data-testid="px-nw-back">Your draft is back ·{" "}
            <button type="button" className="px-linkbtn" onClick={() => { setText(""); setChat([]); setBrief(null); setBriefFor(""); setStatus("idle"); setConfirmed(false); setFromChat([]); setBack(false); lastRead.current = ""; writeDraft(pid, null); }}>Clear</button></span> : null}
          <span className="px-spacer" />
          <button type="button" className="px-icon-btn px-hide-phone" onClick={() => setFull((v) => !v)} aria-pressed={full} title={full ? "Back to the modal" : "Full screen"} aria-label="Full screen" data-testid="px-nw-full">
            {full ? <ArrowsIn size={14} /> : <ArrowsOut size={14} />}</button>
          <button type="button" className="px-icon-btn" onClick={onClose} title="Close (Esc) · your words are kept as a draft" aria-label="Close" data-testid="px-nw-close"><X size={15} /></button>
        </div>
        <div className="px-nw-body">
          <div className="px-nw-main px-nw-top">
            {view.picker ? (
              // THE APPLICATION PICKER, only where there is a choice (W4a): several apps, an app
              // named by its door, or a new app asked for (so it can be undone).
              <div className="px-nw-app" data-testid="px-nw-app" data-choose={view.choose ? "" : undefined}>
                <span className="px-lbl">Application</span>
                <PickSelect label="Application to change" value={appPick} onChange={setAppPick} testId="px-nw-app-select"
                            tip="Which application this change builds onto"
                            choices={[
                              { value: "", label: p?.appChoices?.length === 1 ? `Use ${p.appChoices[0].app}` : p?.appChoices?.length ? "Choose an application" : `${ctx.overview.project.name} (this project's branch)` },
                              ...(anchorApp && !p?.appChoices?.some((item) => item.runId === anchorApp) ? [{ value: anchorApp, label: anchor?.app || anchorApp }] : []),
                              ...(p?.appChoices ?? []).map((item) => ({ value: item.runId, label: item.app })),
                              { value: "__new__", label: "Create a new app" },
                            ]} />
                {view.choose ? <span className="px-nw-app-ask" data-testid="px-nw-app-ask">{view.held}</span> : null}
              </div>
            ) : null}
            {kinds}
            {showWords || wordsOpen ? box_ : folded}
            <NewWorkTicket resolved={resolved} workflow={picked.v} onWorkflow={(v) => setPicked({ v, by: "you" })} projectId={pid} />
            {kind === "ticket" && !tk ? (
              <RecognisesLine projectId={ctx.demo ? undefined : pid} onBrowse={() => { onClose(); ctx.tab("work", { tickets: "import" }); }} />
            ) : null}
            {briefState ? (
              <BriefCard state={briefState} agent={helm} heading="Task" rows={rows} editing={editing} confirmed={confirmedNow}
                         title={b?.title ?? ""} chips={foldChips}
                         reading={<>
                           <span data-testid="px-brief-reading-words" data-secs={readSecs}>{readingWords(readSecs, { starting: busy === "start" })}</span>
                           {/* THE DEADLINE, SEEN (Q-2): how far through its bounded read Helm is. */}
                           <span className="px-bar px-nw-readbar" role="progressbar" aria-label="Helm's read, against its deadline" aria-valuemin={0} aria-valuemax={100}
                                 aria-valuenow={readingPercent(readSecs)} title="Helm answers within its deadline, or Start uses your words as written" data-testid="px-brief-reading-bar">
                             <span style={{ width: `${readingPercent(readSecs)}%`, background: "var(--accent)" }} /></span></>}
                         sub={briefState === "fallback" ? `${helm?.name ?? "Helm"} couldn't read it just now — no model answered in time.`
                           : confirmedNow ? (updated ? "Brief confirmed · updated from your chat with Helm" : "Brief confirmed")
                           : `Your ${n} line${n === 1 ? "" : "s"} as a change · ${graph?.indexed === false ? "no code graph yet" : "checked against the code graph"} · click any line to edit`}
                         onConfirm={() => { setConfirmed(true); setEditing(false); setWordsOpen(false); }}
                         onFix={() => setEditing((v) => !v)}
                         onRewrite={(hint) => { void read("rewrite", chat, hint || "Rewrite it more clearly"); }}
                         onOpen={() => setEditing(false)}
                         onRetry={() => { lastRead.current = ""; void read("words"); }}
                         foot={confirmedNow ? "This becomes the work item’s spec and the PR’s checklist." : undefined} />
            ) : null}
          </div>
          {side}
          <div className="px-nw-main px-nw-bot">
            <div className="px-row px-nw-picked" data-testid="px-nw-picked">
              <span className="px-lbl">Picked for you</span>
              <span className="px-ell px-nw-picked-line" data-testid="px-nw-picked-line" title={pickedLine}>{pickedLine}</span>
              <span className="px-spacer" />
              {!view.picker ? (
                <button type="button" className="px-btn" data-size="s" onClick={() => setAppPick("__new__")} data-testid="px-nw-new-app"
                        title="Build a separate app in this project instead of changing this one"><PlusCircle size={12} aria-hidden /> New app</button>
              ) : null}
              <button type="button" className="px-btn" data-size="s" aria-expanded={pickedOpen} aria-controls="px-nw-defs-box" onClick={() => setPickedOpen((v) => !v)}
                      data-testid="px-nw-picked-toggle" title={pickedOpen ? "Fold the picks back into one line" : "Change the workflow, priority, profile, quality, issue, tell or target"}>
                {pickedOpen ? <CaretUp size={12} aria-hidden /> : <SlidersHorizontal size={12} aria-hidden />} {pickedOpen ? "Done" : "Change"}</button>
            </div>
            <div id="px-nw-defs-box" className="px-nw-defs-box" hidden={!pickedOpen} data-testid="px-nw-defs-box">{defs}</div>
            {tk ? null : (
              // WHO DOES EACH STEP (BOSSAPP-1568): one line, collapsed; Change opens the panel.
              <StartCardAgents projectId={pid} actor={ctx.actor} picks={agentPicks} onPicks={setAgentPicks} escRef={agentsEsc}
                               wide={agentsSlot}
                               body={agentsReady ? { kind, text: words(), ...workBody(kind, words(), fields([])),
                                                     judge: shown === "ready" || shown === "fallback" || (Boolean(text.trim()) && settledText === text) } : null}
                               planSteps={steps.map((x) => ({ id: x.id, label: x.label, you: x.you, agent: x.agent }))} />
            )}
            {planBox}
            {refusal ? (
              <div className="px-nw-refused" data-testid="px-compose-readiness">
                <ReadinessPanel readiness={refusal} accepted={startAnyway} onAccept={setStartAnyway} projectId={pid} />
              </div>
            ) : null}
          </div>
        </div>
        <div className="px-nw-foot">
          {estWords ? <span className="px-tag" data-tone="cost" data-testid="px-nw-foot-est">{estWords}</span> : est ? <span className="px-faint" style={{ fontSize: ".56rem" }}>cost after its first run</span> : null}
          {shown === "idle" || shown === "reading" ? <span className="px-faint px-hide-phone" style={{ fontSize: ".56rem" }}>Start uses the defaults and never waits for {helm?.name ?? "Helm"}&apos;s read</span> : null}
          <Said text={said.text} tone={said.tone} />
          {!gate.allowed ? (
            // F / G9: why Start is off, in words beside it (the button's tooltip says it too).
            <span className="px-nw-held" data-tone="amber" data-testid="px-nw-viewonly" title={gate.reason}>
              <Eye size={12} aria-hidden /> View only · starting work needs <span className="px-mono">workflow_run:start</span></span>
          ) : null}
          <span className="px-spacer" />
          {len.over || anchorBad ? (
            // WHY START IS HELD, right above it (AR-21 / AR-20): never a silent cut or a silent main.
            <span className="px-nw-held" role="alert" data-testid="px-nw-held" data-tone={!len.over && view.choose ? "amber" : undefined}>
              {len.over ? len.message : view.held}</span>
          ) : null}
          {discussApp && !discussFirst ? (
            <GatedButton permission="meeting:convene" projectId={pid} className="px-btn" data-testid="px-nw-discuss"
                         title="Talk it through with the agent panel first: you ask, push back and add ideas, then a PRD, then the build"
                         disabled={!text.trim() || Boolean(busy) || len.over || anchorBad} onClick={() => void discuss()}>
              <ChatCircleDots size={13} aria-hidden /> {busy === "discuss" ? "Convening…" : "Discuss it first"}</GatedButton>
          ) : null}
          <GatedButton permission="workflow_run:start" projectId={pid} className="px-btn" data-testid="px-nw-next"
                       title={anchorApp ? "Add to Next does not keep the app yet: Start builds it onto the app now" : "Adds it to Planned, ranked by Marshal, without starting"}
                       disabled={!text.trim() || Boolean(busy) || len.over || Boolean(anchorApp)} onClick={() => void planNext()}>
            <ListPlus size={13} aria-hidden /> {busy === "next" ? "Adding…" : "Add to Next"}</GatedButton>
          <GatedButton permission="workflow_run:start" projectId={pid} className={discussFirst ? "px-btn" : "px-btn px-nw-start"}
                       data-kind={discussFirst ? undefined : "primary"} data-testid="px-compose-start"
                       title={refusal ? (locked ? "Tick Start anyway above to accept what is missing" : "Starts it, accepting what is missing") : "Starts it with the brief and defaults shown (also confirms the brief)"}
                       disabled={!text.trim() || Boolean(busy) || locked || len.over || anchorBad} onClick={() => void start()}>
            {busy === "start" ? <CircleNotch size={12} aria-hidden className="px-spin" /> : <Play size={12} weight="fill" aria-hidden />}{" "}
            {busy === "start" ? <span data-testid="px-compose-starting" title={startingWords(startSecs).title} aria-live="polite">{startingWords(startSecs).label}</span>
              : refusal ? "Start anyway" : discussFirst ? "Start now" : "Start"}{gate.allowed && !discussFirst ? <span className="px-nw-kbd" aria-hidden>⌘↵</span> : null}</GatedButton>
          {discussFirst ? (
            <GatedButton permission="meeting:convene" projectId={pid} className="px-btn px-nw-start" data-kind="primary" data-testid="px-nw-discuss"
                         data-default="true"
                         title="Talk it through with the agent panel first: you ask, push back and add ideas, then a PRD, then the build"
                         disabled={!text.trim() || Boolean(busy) || len.over || anchorBad} onClick={() => void discuss()}>
              <ChatCircleDots size={13} aria-hidden /> {busy === "discuss" ? "Convening…" : "Discuss it first"}<span className="px-nw-kbd" aria-hidden>⌘↵</span></GatedButton>
          ) : null}
        </div>
      </div>
    </div>
    </div>
  );
  // Above the whole console (the rail too), like every sheet: a portal on the body.
  return typeof document === "undefined" ? modal : createPortal(modal, document.body);
}

/** "the PRD, the deploy ×2": what a person approves, each once, with how often. */
/** Is a sheet open ABOVE the composer (consent, step-up: the identity sheets drawn on the
 *  step-up layer at the end of <body>)? Then its own keys are its own. */
export function aboveComposer(doc: Document | undefined = typeof document === "undefined" ? undefined : document): boolean {
  return Boolean(doc?.querySelector(".idn-sheet-wrap[data-layer='step-up'], [data-testid='step-up-sheet']"));
}

function approveWords(steps: { approve: string; label: string }[]): string {
  const n = new Map<string, number>();
  for (const s of steps) { const w = s.approve || s.label.toLowerCase(); n.set(w, (n.get(w) ?? 0) + 1); }
  return [...n].map(([w, c]) => (c > 1 ? `${w} ×${c}` : w)).join(", ");
}

/** Done when, line by line: edit, add, delete. */
function ListEdit({ items, onChange, label }: { items: string[]; onChange: (v: string[]) => void; label: string }) {
  return (
    <span className="px-nw-listedit">
      {items.map((it, i) => (
        <span key={i} className="px-row" style={{ gap: 4, flexWrap: "nowrap" }}>
          <input className="px-input" value={it} aria-label={`${label} ${i + 1}`} onChange={(e) => onChange(items.map((x, j) => (j === i ? e.target.value : x)))} data-testid={`px-ub-e-done-${i}`} />
          <button type="button" className="px-icon-btn" aria-label={`Delete ${label.toLowerCase()} ${i + 1}`} onClick={() => onChange(items.filter((_, j) => j !== i))}><Trash size={11} aria-hidden /></button>
        </span>
      ))}
      <button type="button" className="px-linkbtn" onClick={() => onChange([...items, ""])} data-testid="px-ub-e-done-add"><Plus size={11} aria-hidden /> Add a criterion</button>
    </span>
  );
}

function IssuePop({ where, canCreate, choice, linkedFromWords, onChoose }: {
  where: string; canCreate: boolean; choice: IssueChoice; linkedFromWords: string; onChoose: (c: IssueChoice) => void;
}) {
  const [url, setUrl] = useState(choice.mode === "link" ? choice.url : "");
  const ok = /^https?:\/\/\S+$/.test(url.trim());
  return (
    <>
      <div className="px-nw-pop-h"><b>Issue</b><span className="px-faint">{where || "no tracker connected"}</span></div>
      {linkedFromWords ? <p className="px-faint" style={{ margin: 0, fontSize: ".56rem" }}>Your words carry <span className="px-mono">{linkedFromWords.replace(/^https?:\/\//, "")}</span>; it is linked.</p> : null}
      <form className="px-row" style={{ gap: 6, flexWrap: "nowrap" }} onSubmit={(e) => { e.preventDefault(); if (ok) onChoose({ mode: "link", url: url.trim() }); }}>
        <input className="px-input" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="Paste a GitHub or Plane issue link" aria-label="Issue link" data-testid="px-nw-issue-url" />
        <button type="submit" className="px-btn" data-size="s" disabled={!ok}>Link</button>
      </form>
      <button type="button" className="px-nw-opt" aria-pressed={choice.mode === "create"} disabled={!canCreate} onClick={() => onChoose({ mode: "create" })} data-testid="px-nw-issue-create">
        <Plus size={12} aria-hidden /> Create one{where ? ` in ${where}` : ""}<small>{canCreate ? "filed when you start, with the brief as its text" : "connect a tracker or a repository first"}</small></button>
      {choice.mode !== "none" ? <button type="button" className="px-linkbtn" onClick={() => onChoose({ mode: "none" })}>No issue</button> : null}
    </>
  );
}

function TellPop({ routes, value, onChange, projectId }: { routes: { event: string; label: string; words: string }[]; value: string; onChange: (v: string) => void; projectId: string }) {
  return (
    <>
      <div className="px-nw-pop-h"><b>Who hears about it</b></div>
      <ul className="px-nw-list">{(routes.length ? routes : [{ event: "needs_you", label: "Needs you", words: "Console" }, { event: "pr_ready", label: "PR ready", words: "Console" }]).map((r) => (
        <li key={r.event}><span className="px-faint" style={{ minWidth: 70 }}>{r.event === "needs_you" ? "When stuck" : r.event === "pr_ready" ? "On merge" : r.label}</span><b>{r.words}</b></li>
      ))}</ul>
      <label className="px-lbl" htmlFor="px-nw-tell">Also tell</label>
      <input id="px-nw-tell" className="px-input" value={value} onChange={(e) => onChange(e.target.value)} placeholder="email:lead@example.com or #channel" data-testid="px-nw-tell-input" maxLength={200} />
      <div className="px-nw-pop-f"><a className="px-linkbtn" href={`?project_id=${encodeURIComponent(projectId)}&area=project&tab=settings&section=notifications`}>Project notifications</a></div>
    </>
  );
}

/**
 * WHICH EDGE OF ITS CHIP A POPOVER HANGS FROM, so it stays inside the dialog. It opens from the
 * chip's left edge; when that runs past the dialog's right edge it hangs from the chip's right
 * edge instead, whichever overflows less. Measured, not counted: the old nth-child rule assumed
 * four chips a row, and the wide Workflow chip moved Quality to the first column, where its
 * right-hung menu was cut off by the dialog's left edge (walk of rc10.36).
 */
export function popAlign(chip: { left: number; right: number }, popWidth: number,
                         box: { left: number; right: number }): "start" | "end" {
  const overStart = Math.max(0, chip.left + popWidth - box.right);
  if (!overStart) return "start";
  const overEnd = Math.max(0, box.left - (chip.right - popWidth));
  return overEnd < overStart ? "end" : "start";
}

/** The gap between a chip and its menu (new-work.css: `top: calc(100% + 6px)`). */
const POP_GAP = 6;

export type PopVertical = { side: "down" | "up"; scrollBy: number; maxHeight: number | null };

/**
 * WHERE A CHIP'S MENU OPENS VERTICALLY, so all of it is visible inside the dialog's scrolling
 * body. Below the chip when it fits; above when it fits there instead; otherwise below, with the
 * body scrolled up by what is missing, and capped to the body's height when the menu is taller
 * than the body itself. The Quality menu opened 316px tall with 258px left below its chip and was
 * cut off at the body's bottom edge, hiding Production (re-walk of rc10.36).
 */
export function popVertical(chip: { top: number; bottom: number }, popHeight: number,
                            box: { top: number; bottom: number }): PopVertical {
  // A gap between chip and menu, and the same gap kept from the body's edge.
  const below = box.bottom - chip.bottom - 2 * POP_GAP;
  const above = chip.top - box.top - 2 * POP_GAP;
  if (popHeight <= below) return { side: "down", scrollBy: 0, maxHeight: null };
  if (popHeight <= above) return { side: "up", scrollBy: 0, maxHeight: null };
  const room = box.bottom - box.top - 2 * POP_GAP;
  const height = Math.min(popHeight, room);
  return { side: "down", scrollBy: Math.ceil(height - below), maxHeight: popHeight > room ? Math.floor(room) : null };
}

/** Place a chip's popover as it mounts (before paint): popAlign across, popVertical up/down. */
export function placePop(el: HTMLDivElement | null) {
  const chip = el?.parentElement;
  if (!el || !chip) return;
  const dialog = el.closest(".px-nw") ?? document.documentElement;
  const c = chip.getBoundingClientRect();
  const d = dialog.getBoundingClientRect();
  const p = el.getBoundingClientRect();
  el.dataset.align = popAlign(c, p.width, d);
  // A phone draws the menu as a fixed sheet over the footer: nothing to place.
  if (getComputedStyle(el).position === "fixed") return;
  const body = el.closest<HTMLElement>(".px-nw-body");
  if (!body) return;
  const b = body.getBoundingClientRect();
  // A CHIP HALF UNDER THE BODY'S EDGE is brought fully into view first: its menu is placed
  // against where the chip IS, and the chip cannot be read off-screen.
  const into = c.bottom > b.bottom - POP_GAP ? c.bottom - b.bottom + POP_GAP
    : c.top < b.top + POP_GAP ? c.top - b.top - POP_GAP : 0;
  if (into) body.scrollTop += into;
  const v = popVertical(into ? chip.getBoundingClientRect() : c, p.height, b);
  el.dataset.side = v.side;
  if (v.maxHeight !== null) el.style.setProperty("--px-nw-pop-max", `${v.maxHeight}px`);
  if (v.scrollBy > 0) body.scrollTop += v.scrollBy;
  // MEASURED AGAIN, AFTER: a body that could not scroll that far leaves the menu's end below its
  // edge, so the menu is capped to what shows and scrolls inside (whole px, never a 1px clip).
  // Read from the CHIP, not the menu: the menu is still rising into place (px-rise translates it
  // 6px on its first frame), so its own box is not where it will rest.
  // TWICE AT MOST: the menu is part of what the body scrolls, so capping it shortens the body's
  // scroll range, which can pull the scroll back and the menu down by what was cut.
  let height = Math.min(p.height, v.maxHeight ?? p.height);
  for (let i = 0; v.side === "down" && i < 2; i += 1) {
    const top = chip.getBoundingClientRect().bottom + POP_GAP;
    const edge = body.getBoundingClientRect().bottom - POP_GAP;
    if (top + height <= edge) break;
    height = Math.max(120, Math.floor(edge - top));
    el.style.setProperty("--px-nw-pop-max", `${height}px`);
  }
}

/** Sample mode: the chips' defaults as the wireframe draws them. */
const DEMO_DETAIL = {
  steps: [{ id: "meeting", label: "Plan", you: false }, { id: "build", label: "Build", you: false }, { id: "tests", label: "Unit tests", you: false },
          { id: "review", label: "Review", you: false }, { id: "merge", label: "Merge PR", you: true, approve: "merge PR" }, { id: "deploy", label: "Staging", you: false },
          { id: "smoke", label: "Smoke", you: false }],
  defaults: { tracker: { provider: "github_issues", name: "GitHub", where: "paramg/helpdesk-ai-demo", connected: true },
              targets: [{ id: "dt_s", label: "Staging", environment: "staging", app: "helpdesk", url: "http://10.0.0.5:8004", port: 8004, prod: false },
                        { id: "dt_p", label: "Production", environment: "production", app: "helpdesk", url: "", port: null, prod: true }],
              target: "dt_s", tell: { routes: [{ event: "needs_you", label: "Needs you", words: "Email" }, { event: "pr_ready", label: "PR ready", words: "Email" }] }, priority: "normal",
              quality_bar: { bar: "standard", always: "A release to production always waits for a person's approval.",
                             presets: [{ key: "prototype", label: "Prototype", line: "Fastest. Blocks only on the basics." },
                                       { key: "standard", label: "Standard", line: "The default. Also blocks on a review blocker." },
                                       { key: "production", label: "Production", line: "Strictest. Blocks on everything." }] } },
};
