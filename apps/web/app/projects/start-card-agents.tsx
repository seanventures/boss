"use client";

/**
 * THE START CARD'S AGENTS (BOSSAPP-1568, T5; wireframe boss-start-card-agents-wireframes.html,
 * decisions G1–G9). New work shows ONE line about who does the work:
 *
 *   [users] Agents picked for 7 steps  [! 1 step needs a better agent] · Change ▾      (collapsed)
 *
 * Change expands the panel in place (a drawer on a phone): each step, its agent, a few words on
 * why (click for the full reason and its signals), and a swap on every step BOSS may restaff.
 * Swap opens a picker of the project's agents, ranked for this step and prompt, with the ones
 * that cannot run it folded and disabled with the reason. Create from template (agent:publish,
 * gated on the person's own permissions from the server, as every console control is; a step-up
 * is asked when the agent is created) makes a new agent and picks it for the step. Start sends the swaps; the engine records them
 * on the run with what they move (POST …/work `step_agents`). A viewer sees it all read-only.
 *
 * Every number, reason and refusal comes from POST /v1/projects/{id}/work/staffing.
 */
import React, { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  ArrowCounterClockwise, ArrowsLeftRight, CaretDown, CaretRight, CaretUp, Check, Eye, HandPalm, Hourglass, Info, Lock,
  MagnifyingGlass, Plus, Sparkle, Users, Warning, X,
} from "@phosphor-icons/react";

import { useGate } from "../../components/gated";
import { TemplateAgentForm } from "../agents/template-agent-form";
import type { Agent } from "../../lib/project-experience";
import {
  chipWords, countsWords, decidedWords, judgeStartCardAgents, keptPicks, loadStartCardAgents, noMatchWords, oneReadAtATime, roleNameOf, wantsJudgment, type AgentsCard, type Candidate, type CardStep, type StepTag,
} from "../../lib/start-card-agents";
import { useOpenInView } from "../../lib/open-in-view";
import { Face } from "./kit";
import "./start-card-agents.css";

type R = Record<string, unknown>;

const TAG_WORDS: Record<StepTag, { label: string; tip: string; tone?: string }> = {
  prompt: { label: "PROMPT", tip: "Moved from the default by this prompt", tone: "blue" },
  default: { label: "DEFAULT", tip: "The workflow's default for this step" },
  follows: { label: "FOLLOWS", tip: "Same agent as the step it follows", tone: "teal" },
  fixed: { label: "FIXED", tip: "Named by the workflow or a role agent: never swapped", tone: "violet" },
  you: { label: "YOU", tip: "A person answers this step", tone: "amber" },
  picked: { label: "PICKED", tip: "You swapped it, for this run", tone: "green" },
  moved: { label: "MOVED", tip: "Moved by your swap: whoever builds never checks", tone: "blue" },
  auto: { label: "AUTO", tip: "Settled when the step runs" },
};
const BLOCK_ICON = { sod: ArrowsLeftRight, skill: Info, passport: Lock, paused: Hourglass } as const;

/** What the modal hands the card: the plan's steps (shown while the card loads, E). */
export type PlanStepLite = { id: string; label: string; you: boolean; agent: Agent | null };

/** At 1600 (G): the expanded panel takes the modal's right column (`wide`) from this width up. */
const WIDE = "(min-width: 1440px)";

function useWide(): boolean {
  const [on, setOn] = useState(false);
  useEffect(() => {
    if (typeof window === "undefined" || !window.matchMedia) return;
    const mq = window.matchMedia(WIDE);
    setOn(mq.matches);
    const hear = () => setOn(mq.matches);
    mq.addEventListener?.("change", hear);
    return () => mq.removeEventListener?.("change", hear);
  }, []);
  return on;
}

export function StartCardAgents({ projectId, actor, body, picks, onPicks, planSteps, escRef, wide }: {
  projectId: string; actor: string;
  /** What Start would send (null: hold the last card — Helm is still reading the words). */
  body: R | null;
  picks: Record<string, string>; onPicks: (next: Record<string, string>) => void;
  planSteps: PlanStepLite[];
  /** The modal's Esc asks this first: true when the card closed one of its own layers. */
  escRef?: React.MutableRefObject<(() => boolean) | null>;
  /** The modal's right column: at 1440px and up the expanded panel is drawn there (G). */
  wide?: HTMLElement | null;
}) {
  const isWide = useWide();
  const [card, setCard] = useState<AgentsCard | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [open, setOpen] = useState(false);
  // Q-3: the panel may be drawn in the modal's other column; it opens in view, focused.
  const panelRef = useRef<HTMLDivElement>(null);
  useOpenInView(open, panelRef);
  const [why, setWhy] = useState<string | null>(null);
  const [swap, setSwap] = useState<string | null>(null);
  const [make, setMake] = useState<{ stepId: string; templateId: string } | null>(null);
  const [kept, setKept] = useState<string[]>([]);
  const [note, setNote] = useState("");
  // E: a judgment still landing is read again once, a little later (Start never waits for it).
  const [again, setAgain] = useState(0);
  const key = useMemo(() => (body ? JSON.stringify([body, picks]) : ""), [body, picks]);
  // The card is a read (project:read), sent as a POST: never asked for by someone who may not read.
  const reader = useGate("project:read", projectId);
  // Create from template: the person's real agent:publish (the server's permissions, useCan),
  // never a second guess. A step-up is asked when the agent is created, not here (A-2).
  const publisher = useGate("agent:publish", projectId);
  const canMake = publisher.allowed;
  const picksRef = useRef(picks);
  picksRef.current = picks;

  // ── the card: re-read when what Start would send, or a swap, changes ─────────────────────
  // ONE READ IN FLIGHT (N-4): a newer read waits for the one the server is still answering
  // (aborting it in the browser never stopped it on the server), and an overtaken one is never sent.
  // The read writes nothing; for a person who may start work, the judgment is asked next, in the
  // same single read in flight, and its card is shown (the server caps its wait; `pending` reads
  // again). The press-free judge route is workflow_run:start; the read said can_start first.
  const starter = useGate("workflow_run:start", projectId);
  const readOne = useRef(oneReadAtATime(async (pid: string, b: Record<string, unknown>,
                                               p: Record<string, string>, mayJudge: boolean) => {
    const answer = await loadStartCardAgents(pid, b, p);
    if (!mayJudge || !wantsJudgment(b, answer.card)) return answer;
    const judged = await judgeStartCardAgents(pid, b, p);
    return judged ? { card: judged, error: "" } : answer;
  })).current;
  useEffect(() => {
    if (!key || !body || !reader.allowed) return;
    let live = true;
    const t = setTimeout(() => {
      setLoading(true);
      void readOne(projectId, body, picks, starter.allowed).then((answer) => {
        if (!live || !answer) return;
        const { card: got, error: e } = answer;
        setLoading(false);
        setError(e);
        if (!got) return;
        setCard(got);
        if (got.refused.length) {
          // A swap the run cannot make is dropped, and the card says why (never silently).
          setNote(got.refused.map((r) => r.reason).join(" · "));
          onPicks(keptPicks(picksRef.current, got));
        }
      });
    }, 500);
    return () => { clearTimeout(t); live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, projectId, again, reader.allowed, starter.allowed]);
  useEffect(() => {
    if (!card?.pending || again >= 3) return;
    const t = setTimeout(() => setAgain((x) => x + 1), 8000);
    return () => clearTimeout(t);
  }, [card, again]);

  // Esc closes the card's own layer first (the picker, the create sheet, the drawer).
  useEffect(() => {
    if (!escRef) return;
    escRef.current = () => {
      if (make) { setMake(null); return true; }
      if (swap) { setSwap(null); return true; }
      if (open && typeof window !== "undefined" && window.matchMedia?.("(max-width: 760px)").matches) { setOpen(false); return true; }
      return false;
    };
    return () => { escRef.current = null; };
  }, [escRef, make, swap, open]);

  // Off, or nothing to staff: a swap kept in a restored draft is dropped, so Start never sends
  // a stale map (the door would refuse it).
  const off = Boolean(card && (!card.enabled || !card.available));
  useEffect(() => {
    if (off && Object.keys(picksRef.current).length) onPicks({});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [off]);
  // Off (BOSS_START_CARD_AGENTS), or no workflow runs for this work: no line at all.
  if (off) return null;
  // READ-ONLY (F / G9): the server's can_start, and this person's own workflow_run:start.
  const ro = card ? !card.canStart || !starter.allowed : !starter.allowed;
  const steps = card?.steps ?? [];
  const weak = steps.filter((s) => s.weak && !kept.includes(s.id));
  const pick = (stepId: string, role: string | null) => {
    setNote("");
    const next = { ...picks };
    if (role) next[stepId] = role; else delete next[stepId];
    onPicks(next);
  };

  const chip = (
    <button type="button" className="sca-chip" data-testid="sca-chip" aria-expanded={open} aria-controls="sca-panel"
            data-weak={weak.length ? "" : undefined} data-state={card ? "ready" : loading ? "loading" : "idle"}
            title={`BOSS picked an agent for each step from your words and this project's agents. ${ro ? "Open to see who and why." : "Open to see why or swap one."}`}
            onClick={() => setOpen((v) => !v)}>
      {loading && !card ? <Hourglass size={14} aria-hidden /> : <Users size={14} aria-hidden />}
      <b data-testid="sca-chip-words">{chipWords(card, loading)}</b>
      {Object.keys(picks).length ? <span className="px-tag" data-tone="green" data-testid="sca-chip-picked">{Object.keys(picks).length} swapped</span> : null}
      {weak.length ? <span className="px-tag" data-tone="amber" data-testid="sca-chip-weak"><Warning size={11} aria-hidden /> {weak.length} step{weak.length === 1 ? " needs" : "s need"} a better agent</span> : null}
      <span className="px-faint" aria-hidden>·</span>
      <span className="sca-chg">{ro ? "View" : "Change"}{open ? <CaretUp size={11} aria-hidden /> : <CaretDown size={11} aria-hidden />}</span>
    </button>
  );

  const rows: (CardStep | null)[] = card ? steps : planSteps.map(() => null);
  const panel = open ? (
    <div className="sca-panel" id="sca-panel" role="region" aria-label="Agents" data-testid="sca-panel" ref={panelRef} tabIndex={-1}>
      <div className="sca-h">
        <span className="sca-hico" aria-hidden><Users size={15} /></span>
        <b className="sca-title">Agents</b>
        {card ? (
          <>
            <span className="px-faint sca-meta" data-testid="sca-counts">{countsWords(card)}</span>
            {card.counts.moved ? <span className="px-tag" data-tone={weak.length ? "amber" : "blue"}><Sparkle size={11} aria-hidden /> {card.counts.moved} picked for this prompt{weak.length ? ` · ${weak.length} weak` : ""}</span> : null}
          </>
        ) : <span className="px-faint sca-meta">Picking agents for this prompt…</span>}
        <span className="px-spacer" />
        <span className="px-icon-btn sca-how px-hide-phone" tabIndex={0} role="note" aria-label="How BOSS picks"
              title="BOSS ranks each agent's template, mission and past runs here against your words and the step, and one model call settles close calls. Nothing is granted: only agents who can already run a step are offered."><Info size={14} aria-hidden /></span>
        <button type="button" className="px-btn sca-collapse" data-size="s" onClick={() => { setOpen(false); setSwap(null); }} title="Collapse · your swaps are kept" data-testid="sca-collapse">
          <CaretUp size={12} aria-hidden /><span className="px-hide-phone">Collapse</span><span className="sca-only-phone">Done</span></button>
      </div>
      {ro ? (
        <p className="sca-ro" data-testid="sca-readonly"><Eye size={14} aria-hidden /><span><b>View only.</b> You can see who would do each step. Starting work and swapping agents needs <span className="px-mono">workflow_run:start</span>; {card?.ask.length ? <>ask <b data-testid="sca-ask">{card.ask.join(", ")}</b>.</> : "ask a project owner."}</span></p>
      ) : null}
      {note ? <p className="sca-note" role="alert" data-testid="sca-refused"><Warning size={13} aria-hidden /> Not kept: {note}</p> : null}
      {error && !card ? <p className="sca-note" role="alert" data-testid="sca-error"><Warning size={13} aria-hidden /> The picks could not be read ({error}). Start staffs the run as usual.</p> : null}
      <ol className="sca-list" data-testid="sca-list">
        {rows.map((s, i) => (s ? (
          <Row key={s.id} n={i + 1} s={s} ro={ro} open={why === s.id} onWhy={() => setWhy(why === s.id ? null : s.id)}
               picked={picks[s.id]} onSwap={() => setSwap(s.id)} onBack={() => pick(s.id, null)}
               kept={kept.includes(s.id)} onKeep={() => setKept((k) => [...k, s.id])}
               onMake={(templateId) => setMake({ stepId: s.id, templateId })} projectId={projectId} canMake={canMake}
               labels={Object.fromEntries(steps.map((x) => [x.id, x.label]))} />
        ) : (
          <li key={planSteps[i].id} className="sca-row" data-loading="">
            <span className="sca-n" data-you={planSteps[i].you ? "" : undefined}>{i + 1}</span>
            <span className="sca-step" title={planSteps[i].label}>{planSteps[i].label}</span>
            <span className="sca-who">{planSteps[i].agent ? <><Face agent={planSteps[i].agent!} size={18} /><span className="px-faint px-ell">{planSteps[i].agent!.name}</span></> : planSteps[i].you ? <span className="px-faint">you approve</span> : null}</span>
            <span className="sca-sk" aria-hidden />
          </li>
        )))}
      </ol>
      <div className="sca-f" data-testid="sca-foot">
        {card ? <><Check size={12} aria-hidden /> <span data-testid="sca-decided">{decidedWords(card)}</span></> : <><Hourglass size={12} aria-hidden /> Defaults shown until the read finishes · Start never waits</>}
        <span className="px-spacer" />
        <span className="px-hide-phone">Nothing is granted: only agents who can already run a step are offered</span>
      </div>
    </div>
  ) : null;

  const swapping = card && swap ? steps.find((s) => s.id === swap) ?? null : null;
  return (
    <div className="sca" data-open={open ? "" : undefined}>
      {chip}
      {open ? <div className="sca-veil" aria-hidden onClick={() => setOpen(false)} /> : null}
      {panel && wide && isWide ? createPortal(<div className="sca sca-side" data-open="">{panel}</div>, wide) : panel}
      {swapping ? (
        <Picker step={swapping} picked={picks[swapping.id]} projectId={projectId} canMake={canMake}
                onPick={(role) => { pick(swapping.id, role); setSwap(null); }}
                onBack={() => { pick(swapping.id, null); setSwap(null); }}
                onMake={(templateId) => { setMake({ stepId: swapping.id, templateId }); setSwap(null); }}
                onClose={() => setSwap(null)} />
      ) : null}
      {make && card ? (
        <MakeSheet step={steps.find((s) => s.id === make.stepId)!} templateId={make.templateId} projectId={projectId} actor={actor}
                   onTemplate={(templateId) => setMake({ ...make, templateId })}
                   onMade={(role) => { pick(make.stepId, role); setMake(null); }} onClose={() => setMake(null)} />
      ) : null}
    </div>
  );
}

function Row({ n, s, ro, open, onWhy, picked, onSwap, onBack, kept, onKeep, onMake, projectId, labels }: {
  n: number; s: CardStep; ro: boolean; open: boolean; onWhy: () => void; picked?: string; onSwap: () => void; onBack: () => void;
  kept: boolean; onKeep: () => void; onMake: (templateId: string) => void; projectId: string; canMake: boolean; labels: Record<string, string>;
}) {
  const tag = TAG_WORDS[s.tag];
  const role = roleNameOf(s);
  return (
    <li className="sca-row" data-testid={`sca-row-${s.id}`} data-open={open ? "" : undefined} data-weak={s.weak && !kept ? "" : undefined} data-tag={s.tag}>
      <span className="sca-n" data-you={s.you ? "" : undefined}>{n}</span>
      <span className="sca-step" title={s.label}>{s.label}</span>
      <span className="sca-who" data-testid={`sca-who-${s.id}`}>
        {s.you ? <><span className="sca-youface" aria-hidden><HandPalm size={12} /></span><span className="sca-amber px-ell">{s.approve ? `You approve ${s.approve}` : "You"}</span></>
          : s.agent ? <><Face agent={s.agent} size={18} /><span className="px-ell"><b>{s.agent.name}</b>{role ? <span className="px-faint px-hide-phone"> · {role}</span> : null}</span></>
          : <span className="px-faint">{s.how === "at_run_time" ? "decided when it runs" : "runs as you"}</span>}
      </span>
      <span className="px-tag sca-tag" data-tone={tag.tone} title={tag.tip}>{tag.label}</span>
      {s.swappable || !s.lockedWhy ? (
        <button type="button" className="sca-why" onClick={onWhy} aria-expanded={open} title="Full reason" data-testid={`sca-why-${s.id}`}>
          {s.weak && !kept ? <Warning size={12} className="sca-amber" aria-hidden /> : null}
          {s.how === "model" ? <span className="px-tag sca-model" data-tone="violet" title="Settled by the decision model (one batched call)" data-testid={`sca-model-${s.id}`}>MODEL</span> : null}
          <span className="px-ell">{s.whyShort || "why"}</span>{open ? <CaretDown size={11} aria-hidden /> : <CaretRight size={11} aria-hidden />}
        </button>
      ) : (
        <span className="sca-why" title={s.lockedWhy} data-testid={`sca-locked-${s.id}`}><Lock size={12} aria-hidden /><span className="px-ell">{s.you ? "a person answers" : s.whyShort || "fixed by the workflow"}</span></span>
      )}
      <span className="sca-act">
        {s.swappable && !ro && picked ? (
          <button type="button" className="px-icon-btn" onClick={onBack} title="Back to BOSS's pick · undo your swap for this step"
                  aria-label={`Back to BOSS's pick for ${s.label}`} data-testid={`sca-row-back-${s.id}`}>
            <ArrowCounterClockwise size={14} aria-hidden /></button>
        ) : null}
        {s.swappable && !ro ? (
          <button type="button" className="px-icon-btn" data-on={picked ? "" : undefined} onClick={onSwap} title={`Swap the agent for ${s.label}`} aria-label={`Swap the agent for ${s.label}`} data-testid={`sca-swap-${s.id}`}>
            <ArrowsLeftRight size={14} aria-hidden /></button>
        ) : !s.swappable ? <span className="sca-lock" title={s.lockedWhy} aria-label={s.lockedWhy}><Lock size={13} aria-hidden /></span> : null}
      </span>
      {open ? (
        <div className="sca-reason" data-testid={`sca-reason-${s.id}`}>
          <p>{s.why || s.lockedWhy}{s.follows && labels[s.follows] && s.tag === "follows" ? ` (follows ${labels[s.follows]})` : ""}</p>
          {s.signals.length ? <ul className="sca-sig">{s.signals.map((g) => <li key={`${g.kind}-${g.value}`}><b>{g.label}</b> {g.value}</li>)}</ul> : null}
          {picked && !ro ? (
            <button type="button" className="px-btn" data-size="s" onClick={onBack} data-testid={`sca-back-${s.id}`} title="Undo your swap for this step">
              <ArrowCounterClockwise size={12} aria-hidden /> Back to BOSS&apos;s pick</button>
          ) : null}
        </div>
      ) : null}
      {s.weak && !kept && s.suggest ? (
        <div className="sca-warn" data-testid={`sca-weak-${s.id}`}>
          <Warning size={14} aria-hidden className="sca-amber" />
          <span><b>No good match here.</b> Best fit is {s.agent?.name ?? "the default"}{s.bestFit !== null ? <> at <span className="px-mono">{s.bestFit.toFixed(2)}</span></> : null}. BOSS keeps it. Suggested template: <b>{s.suggest.name}</b>{s.suggest.why ? ` (${s.suggest.why})` : ""}.</span>
          {!ro ? (
            <span className="px-row" style={{ gap: 6 }}>
              <MakeButton projectId={projectId} title="New agent from this Agency template, picked for this step"
                          testid={`sca-weak-make-${s.id}`} onClick={() => onMake(s.suggest!.templateId)} />
              <button type="button" className="px-btn" data-size="s" onClick={onKeep} data-testid={`sca-weak-keep-${s.id}`} title="Keep BOSS's pick and hide this warning">
                <Check size={12} aria-hidden /> Keep {s.agent?.name ?? "it"}</button>
            </span>
          ) : null}
        </div>
      ) : null}
    </li>
  );
}

/** G8: who may add an agent, in the card's own words. */
export const MAKE_REFUSED = "Owners and admins can add agents";

/** CREATE FROM TEMPLATE (B / G8), gated on agent:publish: refused, it stays visible with a lock,
 *  does nothing, and says who may — "Owners and admins can add agents" — not a generic line. */
function MakeButton({ projectId, title, testid, disabled, onClick }: {
  projectId: string; title: string; testid: string; disabled?: boolean; onClick: () => void;
}) {
  const gate = useGate("agent:publish", projectId);
  return (
    <button type="button" className="px-btn" data-size="s" data-testid={testid} disabled={disabled}
            data-permission="agent:publish" data-can={gate.allowed ? "yes" : "no"} aria-disabled={gate.allowed ? undefined : true}
            title={gate.allowed ? title : MAKE_REFUSED} onClick={() => { if (gate.allowed) onClick(); }}>
      {gate.allowed ? <Plus size={12} aria-hidden /> : <Lock size={12} aria-hidden />} Create from template
      {gate.allowed ? null : <span className="sr-only">{MAKE_REFUSED}</span>}
    </button>
  );
}

function Picker({ step, picked, projectId, onPick, onBack, onMake, onClose }: {
  step: CardStep; picked?: string; projectId: string; canMake: boolean;
  onPick: (role: string) => void; onBack: () => void; onMake: (templateId: string) => void; onClose: () => void;
}) {
  const [q, setQ] = useState("");
  const [folded, setFolded] = useState(true);
  const find = (c: Candidate) => !q.trim() || `${c.name} ${c.roleName} ${c.template?.name ?? ""} ${c.skills.join(" ")}`.toLowerCase().includes(q.trim().toLowerCase());
  const can = step.candidates.filter((c) => c.eligible && find(c));
  const cannot = step.candidates.filter((c) => !c.eligible && find(c));
  const top = Math.max(0.01, ...can.map((c) => c.score));
  const current = step.agent?.role_key;
  return (
    <>
      <div className="sca-sheetveil" aria-hidden onClick={onClose} />
      <div className="sca-pick" role="dialog" aria-label={`Pick an agent for ${step.label}`} data-testid="sca-picker">
        <div className="sca-pick-h">
          <ArrowsLeftRight size={15} aria-hidden /><b>{step.label} · pick an agent</b><span className="px-spacer" />
          <button type="button" className="px-icon-btn" onClick={onClose} title="Close (Esc)" aria-label="Close" data-testid="sca-picker-close"><X size={14} aria-hidden /></button>
        </div>
        <label className="sca-pick-s"><MagnifyingGlass size={13} aria-hidden />
          <input className="px-input" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Find an agent or skill" aria-label="Find an agent or skill" data-testid="sca-picker-find" /></label>
        <div className="px-lbl sca-pick-g">Can run {step.label} · best for this prompt</div>
        <div role="listbox" aria-label={`Agents who can run ${step.label}`}>
          {can.map((c) => (
            <button key={c.role_key} type="button" role="option" aria-selected={c.role_key === current} className="sca-opt" data-on={c.role_key === current ? "" : undefined}
                    data-testid={`sca-opt-${c.role_key}`} title={`Run ${step.label} with ${c.name}`} onClick={() => onPick(c.role_key)}>
              <Face agent={c} size={22} />
              <span className="sca-opt-nm px-ell"><b>{c.name}</b>{c.roleName && c.roleName !== c.name ? <span className="px-faint"> · {c.roleName}</span> : null}
                {c.bossPick ? <span className="px-tag" data-tone="blue">BOSS</span> : null}{c.isDefault ? <span className="px-tag">DEFAULT</span> : null}</span>
              <span className="sca-fit" title="Fit to this prompt and step"><span className="px-mono">{c.score.toFixed(2)}</span><i><b style={{ width: `${Math.max(4, Math.round((c.score / top) * 100))}%` }} /></i></span>
              <span className="sca-opt-sub">{c.template ? <span className="px-tag">{c.template.name}</span> : <span className="px-tag">no template</span>}{c.skills.map((k) => <span key={k} className="sca-skill">{k}</span>)}</span>
            </button>
          ))}
          {!can.length ? <p className="px-faint sca-empty" data-testid="sca-picker-empty">{noMatchWords(q, step.label)}</p> : null}
        </div>
        {cannot.length ? (
          <>
            <button type="button" className="px-linkbtn sca-pick-g" aria-expanded={!folded} onClick={() => setFolded((v) => !v)} data-testid="sca-picker-cannot">
              {folded ? <CaretRight size={11} aria-hidden /> : <CaretDown size={11} aria-hidden />} Can&apos;t run {step.label} · {cannot.length}</button>
            {!folded ? cannot.map((c) => {
              const I = BLOCK_ICON[c.blockedBy ?? "skill"];
              return (
                <div key={c.role_key} className="sca-opt" aria-disabled="true" data-no="" data-testid={`sca-no-${c.role_key}`} title={c.blockedWhy}>
                  <Face agent={c} size={22} /><span className="sca-opt-nm px-ell">{c.name}</span>
                  <span className="sca-opt-why"><I size={12} aria-hidden /> {c.blockedWhy}</span>
                </div>
              );
            }) : null}
          </>
        ) : null}
        <div className="sca-pick-f">
          <MakeButton projectId={projectId} disabled={!step.templates.length}
                      title={step.templates.length ? "New agent from an Agency template, picked for this step" : "No Agency template for this kind of work"}
                      testid="sca-picker-make" onClick={() => onMake(step.templates[0]?.templateId ?? "")} />
          <span className="px-spacer" />
          {picked ? <button type="button" className="px-btn" data-size="s" onClick={onBack} data-testid="sca-picker-back" title="Undo your swap for this step">
            <ArrowCounterClockwise size={12} aria-hidden /> Back to BOSS&apos;s pick</button> : null}
        </div>
      </div>
    </>
  );
}

function MakeSheet({ step, templateId, projectId, actor, onTemplate, onMade, onClose }: {
  step: CardStep; templateId: string; projectId: string; actor: string;
  onTemplate: (templateId: string) => void; onMade: (role: string) => void; onClose: () => void;
}) {
  return (
    <>
      <div className="sca-sheetveil" aria-hidden onClick={onClose} />
      <div className="sca-pick sca-make" role="dialog" aria-label={`New agent for ${step.label}`} data-testid="sca-make">
        <div className="sca-pick-h">
          <Plus size={15} aria-hidden /><b>New agent for {step.label}</b><span className="px-tag px-hide-phone">from an Agency template</span><span className="px-spacer" />
          <button type="button" className="px-icon-btn" onClick={onClose} title="Back to the start card (Esc)" aria-label="Close" data-testid="sca-make-close"><X size={14} aria-hidden /></button>
        </div>
        <div className="px-lbl sca-pick-g">Templates ranked for this step and prompt</div>
        <div className="sca-tpls" role="radiogroup" aria-label="Template">
          {step.templates.map((t, i) => (
            <button key={t.templateId} type="button" role="radio" aria-checked={t.templateId === templateId} className="sca-tpl" data-on={t.templateId === templateId ? "" : undefined}
                    data-testid={`sca-tpl-${t.templateId}`} title={t.why || t.name} onClick={() => onTemplate(t.templateId)}>
              <b className="px-ell">{t.name}</b>{i === 0 ? <span className="px-tag" data-tone="blue">BEST</span> : null}
              <small className="px-faint px-ell">{t.division}{t.why ? ` · ${t.why}` : ""}</small>
            </button>
          ))}
        </div>
        <p className="sca-ro sca-make-note" data-testid="sca-make-preset"><Info size={14} aria-hidden /><span>It gets its template&apos;s permissions. If those do not cover <b>{step.label}</b>, BOSS says why and keeps its own pick. Created on this project and picked for {step.label} in this run; other runs rank it like any agent.</span></p>
        {templateId ? (
          <TemplateAgentForm key={templateId} projectId={projectId} actor={actor} templateId={templateId} onCancel={onClose}
                             onMade={(m) => onMade(m.role_key)} />
        ) : null}
      </div>
    </>
  );
}
