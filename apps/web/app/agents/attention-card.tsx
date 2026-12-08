"use client";

/**
 * One thing that needs you, as a card you can act on (agents-home spec §4.2). Shared by
 * Agents › Live (density "card") and the Command Center (density "row"): one design, one source
 * (command_center.assemble().needs_you, extended by the live board).
 *
 * EVERY BUTTON IS THE SERVER'S. An approval draws exactly its `actions` (labels and effects as
 * sent), a failed step exactly the run's `answers`, readiness a `Fix ↗`. Approving in place is
 * allowed only when the server says `decide_inline` (a gate at risk tier ≤ 2 with nothing to
 * type and its preview's hash in hand); anything else is `Review ↗`, into Approvals. The press
 * goes through the same server action the Approvals inbox posts, with the same content hash,
 * so the engine refuses here exactly what it refuses there, and its sentence is shown.
 *
 * NEVER A GUESSED FACE. The attributed agent's face, or the BOSS glyph (setup, refusals) or
 * `You` (a gate on a run you started) when the server attributes none.
 */
import { changeHref, isLocalChangeUrl, linkTarget, reviewChangeWords } from "../../lib/repo-links";
import { CaretDown, CaretRight, SpinnerGap } from "@phosphor-icons/react";
import React, { useEffect, useId, useRef, useState } from "react";

import { resolveDecisionAction } from "../actions";
import { callAction } from "../../lib/call-action";
import { couldNot, reasonOf } from "../../lib/action-result";
import { GatedButton, useGate } from "../../components/gated";
import { retryBuildAction } from "../factory/floor-actions";
import { WaiveSheet } from "../factory/waive-sheet";
import { showToast } from "../client-forms";
import { notifyChanged } from "../changed";
import { ReasonChips, rejectKind, sendReasons } from "../improve/rate-it";
import { RUN_ANSWER_PERMISSION, sendRunAnswer, type RunAction } from "../delivery-workflows-ui";
import { actOnSystemFindingAction } from "../system-health-actions";
import { actOnInfraAttentionAction } from "../infra/infra-attention-actions";
import { StorageDeleteByDecision } from "../infra/storage-delete-decision";
import type { AttentionAction, AttentionAnswer, AttentionItem } from "../../lib/agents-live-board";
import type { TwinNote } from "../../lib/attention-twins";
import { useIdentityVersion } from "../../lib/use-agent-identities";
import { AgFace } from "./agent-face";
import { RunFace, nameOf } from "./run-face";
import {
  ago, decisionPatch, linkTo, localTime, navigate, plainClick, runPatch, useNow,
} from "./live-util";

const KIND_WORD: Record<string, string> = {
  workflow_gate: "Gate", general: "Decision", deploy_gate: "Deploy", pull_request: "Pull request",
  refusal: "Refusal",
};

/** The word for what kind of thing this is: `Gate`, `Decision`, `Deploy`, `Pull request`,
 *  `Refusal`, `Setup`. A plain decision is not a gate (walk D16). */
export function kindWord(item: Pick<AttentionItem, "kind" | "decisionKind"> & { infraKind?: string }): string {
  if (item.kind === "readiness") return "Setup";
  if (item.kind === "failed_step") return "Failed";
  if (item.kind === "gate_override") return "Checks";
  if (item.kind === "budget_refused") return "Budget";
  if (item.kind === "build_failed") return "Failed";
  if (item.kind === "system_health") return "System";
  if (item.kind === "infra") {
    // What the card is about, not which screen raised it: on Observability an app that is down
    // is a health card, on Infra a failed deploy is a deploy card.
    return ({ app_down: "Health", app_errors: "Errors", deploy_failed: "Deploy", host_unreachable: "Machine" } as Record<string, string>)[
      item.infraKind ?? ""] ?? "Infra";
  }
  return KIND_WORD[item.decisionKind ?? ""] ?? "Decision";
}

/** Who a card is about: the attributed agent, else the BOSS glyph, never a guess, and never
 *  the person glyph: the card is asking you, it is not by you (walk D16). */
export function cardWho(item: Pick<AttentionItem, "roleKey" | "kind" | "decisionKind" | "id">):
    { roleKey: string | null; variant: "agent" | "boss" } {
  if (item.roleKey) return { roleKey: item.roleKey, variant: "agent" };
  return { roleKey: null, variant: "boss" };
}

/** Why it needs you: the server's `detail`, unless it only repeats what a button will do (the
 *  approve effect already shows under "If approved"). Walk D6. */
export function whyOf(item: Pick<AttentionItem, "detail" | "actions">): string {
  const detail = (item.detail ?? "").trim();
  if (!detail) return "";
  return item.actions.some((a) => (a.effect ?? "").trim() === detail) ? "" : detail;
}

/** What a button does, as the verb of "Couldn't …": "Free space" → "free space". */
function buttonVerb(label: string): string {
  const t = (label ?? "").trim();
  if (!t) return "do that";
  return /^[A-Z][^A-Z]/.test(t) ? t.charAt(0).toLowerCase() + t.slice(1) : t;
}

/** An answer refused: what the button does AND the server's reason, on screen (BOSSAPP-1428).
 *  The reason used to live only in a tooltip, so the card read "Couldn't do that". */
export function answerRefusal(key: string, k?: number, reason?: string | null, label?: string): string {
  const step = k ? `step ${k}` : "the step";
  const what = key === "skip_step" ? `skip ${step}` : key === "retry_step" ? `retry ${step}` : buttonVerb(label ?? "");
  return couldNot(what, reason);
}

export type AttentionCardProps = {
  item: AttentionItem;
  projectId: string;
  actor: string;
  density?: "card" | "row";
  /** Pressed the `You` hop, or arrived on `?focus=`: scroll here, focus, pulse once. */
  focusKey?: number;
  /** Arrived while the page was open: rises in once. Present at first paint: does not. */
  enter?: boolean;
  /** Its face may move (the ring budget, spec §5.2). */
  still?: boolean;
  /** Decided (or answered) here: it leaves; re-read now. */
  onDone?: () => void;
  /** Refused, or decided elsewhere: it stays with the server's sentence; re-read now. */
  onRefresh?: () => void;
  /** For links that open in a new tab (presses navigate in place). */
  orgId?: string | null;
  /** The header's search names someone else: this card's face dims (walk D10). */
  dim?: boolean;
  /** Another card in the same list reads the same: what tells this one apart
   *  (lib/attention-twins, re-walk 3 Q-8). */
  twin?: TwinNote;
};

type Busy = null | string;

/** The cockpit of a build, as a console link (`?area=code_tasks&build=`). */
export const buildPatch = (runId: string) => ({ area: "code_tasks", build: runId, run: null, view: null, role: null });
/** Cards for work that stopped, and the face each wears: a failed step or failed checks FAILED,
 *  a budget refusal STOPPED the build. None is "stuck" (live work gone quiet). */
const STUCK_KINDS = new Map<string, "failed" | "stopped">([
  ["failed_step", "failed"], ["gate_override", "failed"], ["budget_refused", "stopped"], ["build_failed", "failed"]]);

/** Where a system-health option's "open" answer goes: a guide in a new tab, an area in place. */
function openTarget(target: string) {
  if (/^https?:/i.test(target)) { window.open(target, "_blank", "noopener"); return; }
  const area = new URLSearchParams(target.replace(/^\?/, "")).get("area");
  if (area) navigate({ area, view: null, role: null });
}

/** An infra item's home (`?area=infra&view=deploys&deploy=…`) as a console patch: every param
 *  it names, and the other drawers closed. */
export function infraOpenPatch(open: string): Record<string, string | null> {
  const patch: Record<string, string | null> = { view: null, role: null, host: null, target: null, deploy: null, preview: null, app: null };
  new URLSearchParams(open.replace(/^[^?]*\?/, "")).forEach((v, k) => { patch[k] = v; });
  return patch;
}

export function AttentionCard({ item, projectId, actor, density = "card", focusKey, enter, still, onDone, onRefresh, orgId, dim, twin }: AttentionCardProps) {
  useIdentityVersion();
  // Approve/Reject pre-greyed for a viewer who may not decide (P1-18); A/R do nothing either.
  const decideGate = useGate("decision:approve");
  const titleId = useId();
  const hintId = useId();
  const box = useRef<HTMLDivElement>(null);
  const now = useNow(30_000);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState<Busy>(null);
  const [error, setError] = useState("");
  const [confirming, setConfirming] = useState<AttentionAction | null>(null);
  const [skipping, setSkipping] = useState<AttentionAnswer | null>(null);
  // STOPPING A RUN ENDS IT: asked once, like Reject (a refused gate offers Stop, never Skip).
  const [stopping, setStopping] = useState<AttentionAnswer | null>(null);
  const [skipWhy, setSkipWhy] = useState("");
  const [leaving, setLeaving] = useState(false);
  const [pulse, setPulse] = useState(false);
  const [waiving, setWaiving] = useState(false);
  // A system-health option that stops something a person started asks first, like Stop.
  const [confirmingOpt, setConfirmingOpt] = useState<AttentionAnswer | null>(null);
  // What the option did, said in place ("Freed 1.2 GB, pressure 12% → 1%").
  const [done, setDone] = useState("");
  // Why it is a no (optional chips, sent with the reject): the same reasons as a build's rating.
  const [why, setWhy] = useState<string[]>([]);

  useEffect(() => {
    if (!focusKey || !box.current) return undefined;
    box.current.scrollIntoView?.({ block: "center", behavior: "smooth" });
    box.current.focus({ preventScroll: true });
    setPulse(true);
    const t = window.setTimeout(() => setPulse(false), 600);
    return () => window.clearTimeout(t);
  }, [focusKey]);

  const who = cardWho(item);
  const inline = item.kind === "approval" && item.decideInline
    && item.actions.some((a) => a.action === "approve" || a.action === "reject");
  const direct = inline ? item.actions.filter((a) => !a.needs.length && (a.action === "approve" || a.action === "reject")) : [];
  const decisionId = item.decisionId ?? (item.kind === "approval" ? item.id : undefined);
  const run = item.run;
  const k = run?.stepIndex;
  const subject = run ? (run.subject || "Run") : "";

  function finish(message: string) {
    showToast("success", message);
    setLeaving(true);
    notifyChanged("decisions");
    window.setTimeout(() => onDone?.(), 200);
  }

  async function decide(action: AttentionAction) {
    if (!decisionId || busy) return;
    setConfirming(null);
    setBusy(action.action);
    setError("");
    const form = new FormData();
    form.set("decision_id", decisionId);
    form.set("project_id", projectId);
    form.set("actor", actor);
    form.set("action", action.action);
    if (item.contentHash) form.set("content_hash", item.contentHash);
    if (run?.id) form.set("workflow_run_id", run.id);
    try {
      const result = await callAction(resolveDecisionAction, undefined, "decision:approve")(form);
      if (result.ok) {
        if (action.action === "reject") {
          void sendReasons(projectId, actor, "reject", decisionId, why,
                           rejectKind(item.decisionKind, run?.stepId, item.build?.where));
        }
        finish(action.action === "approve"
          ? (run ? `Approved, ${subject} continues` : "Approved")
          : (run ? "Rejected, step failed" : "Rejected"));
      } else {
        setError(result.error || couldNot(action.action === "reject" ? "reject" : "approve"));
        onRefresh?.();
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  }

  async function answer(a: AttentionAnswer, why?: string, sure = false) {
    if (!run?.id || busy || !a.enabled) return;
    if (a.key === "stop" && !sure) { setStopping(a); return; }
    setStopping(null);
    // GOING ON WITHOUT A STEP IS A DECISION: Skip asks why first, like Reject asks to confirm.
    if (a.key === "skip_step" && !(why ?? "").trim()) { setSkipping(a); return; }
    setSkipping(null);
    setBusy(a.key);
    setError("");
    try {
      const r = await sendRunAnswer(projectId, actor, run.id,
        { key: a.key, label: a.label, enabled: a.enabled, reason: null,
          step_id: a.stepId ?? run.stepId } as RunAction,
        // Stop keeps a reason on the run like the run view's Stop does (cancel 422s without).
        a.key === "stop" ? "Stopped from Agents › Live after a refused approval" : why);
      if (r.ok) {
        finish(a.key === "retry_step" ? `Retrying step ${k ?? ""}`.trim()
          : a.key === "skip_step" ? `Skipped step ${k ?? ""}`.trim()
          : a.key === "stop" ? "Run stopped" : a.label);
      } else {
        setError(answerRefusal(a.key, k, r.error, a.label));
        onRefresh?.();
      }
    } catch (e) {
      setError(answerRefusal(a.key, k, reasonOf(e), a.label));
    } finally {
      setBusy(null);
    }
  }

  async function retryBuild() {
    const b = item.build;
    if (!b || busy || !b.retryable) return;
    setBusy("retry");
    setError("");
    const form = new FormData();
    form.set("run_id", b.runId);
    form.set("project_id", projectId);
    form.set("actor", actor);
    try {
      const r = await callAction(retryBuildAction, undefined, "code_task:retry")(form);
      if (r.ok) finish(r.attempt ? `Attempt ${r.attempt} started` : "Retrying");
      else { setError(r.error || couldNot("retry the build")); onRefresh?.(); }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  }

  async function choose(a: AttentionAnswer, sure = false) {
    if (!item.findingId || busy) return;
    if (a.confirm && !sure) { setConfirmingOpt(a); return; }
    setConfirmingOpt(null);
    setBusy(a.key);
    setError("");
    const form = new FormData();
    form.set("finding_id", item.findingId);
    form.set("option", a.key);
    form.set("actor", actor);
    try {
      const r = await callAction(actOnSystemFindingAction, undefined, "system:operate")(form);
      if (r.ok) {
        if (r.open) openTarget(r.open);
        setDone(r.result || a.label);
        showToast("success", r.result || a.label);
        notifyChanged("decisions");
        onRefresh?.();
      } else {
        setError(answerRefusal(a.key, undefined, r.error, a.label));
        onRefresh?.();
      }
    } catch (e) {
      setError(answerRefusal(a.key, undefined, reasonOf(e), a.label));
    } finally {
      setBusy(null);
    }
  }

  async function chooseInfra(a: AttentionAnswer) {
    if (busy || !a.enabled) return;
    setBusy(a.key);
    setError("");
    const form = new FormData();
    form.set("id", item.id);
    form.set("option", a.key);
    form.set("actor", actor);
    form.set("project_id", projectId);
    try {
      const r = await callAction(actOnInfraAttentionAction, undefined, "deployment:rollback")(form);
      if (r.ok) {
        if (r.open) navigate(infraOpenPatch(r.open));
        setDone(r.result || a.label);
        showToast("success", r.result || a.label);
        notifyChanged("infra");
        onRefresh?.();
      } else {
        setError(answerRefusal(a.key, undefined, r.error, a.label));
        onRefresh?.();
      }
    } catch (e) {
      setError(answerRefusal(a.key, undefined, reasonOf(e), a.label));
    } finally {
      setBusy(null);
    }
  }

  function press(a: AttentionAction) {
    if (a.action === "reject") setConfirming(a); else void decide(a);
  }

  function onKey(e: React.KeyboardEvent) {
    if (!inline || e.altKey || e.metaKey || e.ctrlKey || !decideGate.allowed) return;
    const t = e.target as HTMLElement;
    if (t.closest("input, textarea, select")) return;
    const key = e.key.toLowerCase();
    const approve = direct.find((a) => a.action === "approve");
    const reject = direct.find((a) => a.action === "reject");
    if (key === "a" && approve) { e.preventDefault(); press(approve); }
    if (key === "r" && reject) { e.preventDefault(); press(reject); }
  }

  const approveFx = item.actions.find((a) => a.action === "approve")?.effect;
  const rejectFx = item.actions.find((a) => a.action === "reject")?.effect;
  const named = who.roleKey ? nameOf(who.roleKey).name : who.variant === "boss" ? "BOSS" : "You";
  const age = ago(item.at, now);
  const runHref = run?.id ? linkTo(runPatch(run.id), orgId) : "";
  const build = item.build;
  const buildHref = build ? linkTo(buildPatch(build.runId), orgId) : "";
  const stuck = STUCK_KINDS.get(item.kind) ?? null;
  const planHref = build?.planUrl && /^https?:/i.test(build.planUrl) ? build.planUrl : buildHref;

  return (
    <div ref={box} className="ag-att" role="group" aria-labelledby={titleId} tabIndex={-1}
         aria-describedby={inline ? hintId : undefined}
         data-testid={`ag-att-${item.id}`} data-att-card data-att-id={item.id} data-kind={item.kind}
         data-density={density} data-severity={item.severity || undefined} data-enter={enter || undefined} data-leaving={leaving || undefined}
         data-pulse={pulse || undefined} data-still={still || undefined} onKeyDown={onKey}>
      <div className="ag-att-head">
        <span className="ag-att-face" title={named} data-dim={dim ? "true" : undefined}>
          {who.roleKey
            ? <AgFace roleKey={who.roleKey} size={density === "row" ? 24 : 32}
                      state={stuck ?? "needs_you"} />
            : <RunFace roleKey={null} variant={who.variant} size={density === "row" ? 24 : 32}
                       state={stuck ?? "needs_you"} standalone />}
        </span>
        <span id={titleId} className="ag-att-title" title={item.title} data-user-text>{item.title}</span>
        {age ? <span className="ag-att-age" title={`Waiting since ${localTime(item.at)}`}>{age}</span> : null}
      </div>

      <div className="ag-att-context">
        {build && !run?.id ? (
          <a className="ag-att-run" href={buildHref} data-testid="ag-att-build"
             onClick={(e) => { if (plainClick(e)) { e.preventDefault(); navigate(buildPatch(build.runId)); } }}>
            <span data-user-text>{build.app}</span>
            {build.where ? <span className="ag-att-step">, {build.where}</span> : null}
          </a>
        ) : run?.id ? (
          <a className="ag-att-run" href={runHref}
             onClick={(e) => { if (plainClick(e)) { e.preventDefault(); navigate(runPatch(run.id)); } }}>
            <span data-user-text>{subject}</span>
            {k && run.stepCount ? <span className="ag-att-step">, step {k} of {run.stepCount}</span> : null}
          </a>
        ) : <span className="ag-att-kind">{kindWord(item)}</span>}
        {run?.id && item.kind === "failed_step" ? <span className="ag-att-failed">, Failed</span> : null}
        {run?.id && item.kind === "approval" ? <span className="ag-att-kind">, {kindWord(item)}</span> : null}
        {twin ? <span className="ag-att-step" data-testid="ag-att-twin" title={twin.title} data-user-text>, {twin.text}</span> : null}
      </div>

      {density === "row" && item.detail ? (
        <span className="ag-att-detail ag-trunc" title={item.detail} data-user-text>{item.detail}</span>
      ) : null}

      {error ? (
        <span className="ag-att-error" role="alert" data-testid="ag-att-error" data-user-text>{error}</span>
      ) : null}

      <div className="ag-att-actions">
        {direct.map((a) => (
          <GatedButton key={a.action} permission="decision:approve" type="button" className="ag-btn" data-tone={a.tone || undefined}
                  data-testid={`ag-att-${a.action}`} title={a.effect || undefined}
                  disabled={busy !== null} aria-busy={busy === a.action || undefined}
                  onClick={() => press(a)}>
            {busy === a.action ? <SpinnerGap size={12} className="ag-spin" aria-hidden /> : null}
            <span data-user-text>{a.label}</span>
          </GatedButton>
        ))}
        {item.kind === "approval" && item.decisionKind === "storage_delete" && decisionId && !done ? (
          <div className="ag-att-storage" data-testid="ag-att-storage-delete">
            <StorageDeleteByDecision decisionId={decisionId} projectId={projectId} actor={actor} density="card"
                                     onAnswered={() => finish(`Answered: ${item.title}`)} />
          </div>
        ) : null}
        {item.kind === "approval" && !inline && decisionId && item.decisionKind !== "storage_delete" ? (
          <a className="ag-btn" href={linkTo(decisionPatch(decisionId), orgId)} data-testid="ag-att-review"
             title="Needs a closer look in Approvals"
             onClick={(e) => { if (plainClick(e)) { e.preventDefault(); navigate(decisionPatch(decisionId)); } }}>
            Review ↗
          </a>
        ) : null}
        {item.kind === "approval" && build?.prUrl ? (
          <a className="ag-btn" href={changeHref(build.prUrl)} {...linkTarget(build.prUrl)} data-testid="ag-att-open-pr">{isLocalChangeUrl(build.prUrl) ? reviewChangeWords(build.prUrl) ?? "Open change set" : "Open PR ↗"}</a>
        ) : null}
        {item.kind === "approval" && build?.previewUrl ? (
          <a className="ag-btn" href={build.previewUrl} target="_blank" rel="noreferrer" data-testid="ag-att-open-preview">Open preview ↗</a>
        ) : null}
        {/* A failed build's fix first (it says "then retry"), Retry beside it. */}
        {item.kind === "build_failed" && build?.fix ? (
          build.fix.href ? (
            <a className="ag-btn" data-tone="primary" href={linkTo(Object.fromEntries(new URLSearchParams(build.fix.href.replace(/^[^?]*\?/, ""))), orgId)}
               data-testid="ag-att-fix" title={build.fix.detail}
               onClick={(e) => { if (plainClick(e)) { e.preventDefault(); navigate(Object.fromEntries(new URLSearchParams(build.fix!.href.replace(/^[^?]*\?/, "")))); } }}>
              {build.fix.label}
            </a>
          ) : <span className="ag-att-kind" data-testid="ag-att-fix" title={build.fix.detail}>{build.fix.label}{build.fix.command ? <>: <code>{build.fix.command}</code></> : null}</span>
        ) : null}
        {(item.kind === "gate_override" || item.kind === "budget_refused" || item.kind === "build_failed") && build ? (
          <GatedButton permission="code_task:retry" type="button" className="ag-btn" data-testid="ag-att-retry"
                  disabled={!build.retryable || busy !== null} title={!build.retryable ? build.retryReason : undefined}
                  aria-busy={busy === "retry" || undefined} onClick={() => void retryBuild()}>
            {busy === "retry" ? <SpinnerGap size={12} className="ag-spin" aria-hidden /> : null}
            Retry
          </GatedButton>
        ) : null}
        {item.kind === "build_failed" && build ? (
          <a className="ag-btn" href={buildHref} data-testid="ag-att-see"
             title="Open the build: its steps, its log and the error in full"
             onClick={(e) => { if (plainClick(e)) { e.preventDefault(); navigate(buildPatch(build.runId)); } }}>
            See what happened
          </a>
        ) : null}
        {item.kind === "gate_override" && build ? (
          <GatedButton permission="code_task:override" type="button" className="ag-btn" data-testid="ag-att-waive" disabled={busy !== null}
                  title="Open the PR anyway. The merge still needs you." onClick={() => setWaiving(true)}>
            Waive…
          </GatedButton>
        ) : null}
        {item.kind === "budget_refused" ? (
          <a className="ag-btn" data-testid="ag-att-raise-budget" href={linkTo({ area: "budget", view: null, role: null }, orgId)}
             title="Raise the build budget in Cost"
             onClick={(e) => { if (plainClick(e)) { e.preventDefault(); navigate({ area: "budget", view: null, role: null }); } }}>
            Raise budget ↗
          </a>
        ) : null}
        {item.kind === "failed_step" ? item.answers.map((a) => (
          <GatedButton key={a.key} permission={RUN_ANSWER_PERMISSION} type="button" className="ag-btn" data-testid={`ag-att-answer-${a.key}`}
                  disabled={!a.enabled || busy !== null} title={!a.enabled ? a.reason : undefined}
                  aria-busy={busy === a.key || undefined} onClick={() => void answer(a)}>
            {busy === a.key ? <SpinnerGap size={12} className="ag-spin" aria-hidden /> : null}
            <span data-user-text>{a.label}</span>
          </GatedButton>
        )) : null}
        {item.kind === "system_health" && !done ? item.answers.map((a) => (
          <GatedButton key={a.key} permission="system:operate" type="button" className="ag-btn" data-testid={`ag-att-option-${a.key}`}
                  disabled={!a.enabled || busy !== null} title={a.reason || undefined}
                  aria-busy={busy === a.key || undefined} onClick={() => void choose(a)}>
            {busy === a.key ? <SpinnerGap size={12} className="ag-spin" aria-hidden /> : null}
            <span data-user-text>{a.label}</span>
          </GatedButton>
        )) : null}
        {item.kind === "infra" && !done ? item.answers.filter((a) => a.key !== "open").map((a) => (
          <GatedButton key={a.key} permission="deployment:rollback" type="button" className="ag-btn" data-testid={`ag-att-infra-${a.key}`}
                  disabled={!a.enabled || busy !== null} title={a.reason || undefined}
                  aria-busy={busy === a.key || undefined} onClick={() => void chooseInfra(a)}>
            {busy === a.key ? <SpinnerGap size={12} className="ag-spin" aria-hidden /> : null}
            <span data-user-text>{a.label}</span>
          </GatedButton>
        )) : null}
        {item.kind === "infra" && item.open ? (
          <a className="ag-btn" data-testid="ag-att-infra-open" href={linkTo(infraOpenPatch(item.open), orgId)}
             onClick={(e) => { if (plainClick(e)) { e.preventDefault(); navigate(infraOpenPatch(item.open!)); } }}>
            Open
          </a>
        ) : null}
        {(item.kind === "system_health" || item.kind === "infra") && done ? (
          <span className="ag-att-done" role="status" data-testid="ag-att-done" data-user-text>{done}</span>
        ) : null}
        {item.kind === "readiness" ? (
          <a className="ag-btn" data-testid="ag-att-fix" href={linkTo({ area: item.fix?.area || "setup", view: item.fix?.view ?? null, role: null }, orgId)}
             title={item.whatToDo || undefined}
             onClick={(e) => { if (plainClick(e)) { e.preventDefault(); navigate({ area: item.fix?.area || "setup", view: item.fix?.view ?? null, role: null }); } }}>
            {item.fix?.view && item.fix.label ? `${item.fix.label} ↗` : "Fix ↗"}
          </a>
        ) : null}
        <button type="button" className="ag-link ag-att-more" aria-expanded={open} data-testid="ag-att-details"
                onClick={() => setOpen((v) => !v)}>
          Details {open ? <CaretDown size={10} weight="bold" aria-hidden /> : <CaretRight size={10} weight="bold" aria-hidden />}
        </button>
        {/* Read by aria-describedby, never shown: hidden text can still describe. */}
        {inline ? <span id={hintId} hidden>Press A to approve or R to reject.</span> : null}
      </div>

      {confirming ? (
        <div className="ag-att-confirm" role="alertdialog" aria-label="Reject this?" data-testid="ag-att-confirm">
          <span>Reject this?</span>
          <GatedButton permission="decision:approve" type="button" className="ag-btn" data-tone="reject" data-testid="ag-att-confirm-reject"
                  title={confirming.effect || undefined} onClick={() => void decide(confirming)}>Reject</GatedButton>
          <button type="button" className="ag-link" onClick={() => setConfirming(null)}>Cancel</button>
          <ReasonChips value={why} onChange={setWhy} testId="ag-att-why" />
        </div>
      ) : null}

      {stopping ? (
        <div className="ag-att-confirm" role="alertdialog" aria-label="Stop this run?" data-testid="ag-att-stop">
          <span>Stop this run?</span>
          <GatedButton permission={RUN_ANSWER_PERMISSION} type="button" className="ag-btn" data-tone="reject" data-testid="ag-att-stop-confirm"
                  title="It ends here; nothing after the refused approval runs"
                  onClick={() => void answer(stopping, undefined, true)}>Stop</GatedButton>
          <button type="button" className="ag-link" onClick={() => setStopping(null)}>Cancel</button>
        </div>
      ) : null}

      {confirmingOpt ? (
        <div className="ag-att-confirm" role="alertdialog" aria-label={`${confirmingOpt.label}?`}
             data-testid="ag-att-option-confirm">
          <span data-user-text>{confirmingOpt.label}?</span>
          <GatedButton permission="system:operate" type="button" className="ag-btn" data-tone="reject" data-testid="ag-att-option-confirm-yes"
                  title={confirmingOpt.reason || undefined}
                  onClick={() => void choose(confirmingOpt, true)}>
            <span data-user-text>{confirmingOpt.label}</span>
          </GatedButton>
          <button type="button" className="ag-link" onClick={() => setConfirmingOpt(null)}>Cancel</button>
        </div>
      ) : null}

      {skipping ? (
        <form className="ag-att-confirm" role="alertdialog" aria-label="Why skip?" data-testid="ag-att-skip"
              onSubmit={(e) => { e.preventDefault(); if (skipWhy.trim()) void answer(skipping, skipWhy); }}>
          <label className="ag-att-why">
            <span>Why skip?</span>
            <input type="text" value={skipWhy} autoFocus maxLength={200} data-testid="ag-att-skip-why"
                   aria-label="Why skip?" onChange={(e) => setSkipWhy(e.target.value)} />
          </label>
          <GatedButton permission={RUN_ANSWER_PERMISSION} type="submit" className="ag-btn" data-testid="ag-att-skip-confirm" disabled={!skipWhy.trim()}
                  title="Kept on the step and in the run's history">Skip</GatedButton>
          <button type="button" className="ag-link" onClick={() => setSkipping(null)}>Cancel</button>
        </form>
      ) : null}

      {open ? (
        <dl className="ag-att-details" data-testid="ag-att-details-body">
          {whyOf(item) ? <><dt>Why</dt><dd data-user-text>{whyOf(item)}</dd></> : null}
          {approveFx ? <><dt>If approved</dt><dd data-user-text>{approveFx}</dd></> : null}
          {rejectFx ? <><dt>If rejected</dt><dd data-user-text>{rejectFx}</dd></> : null}
          {run?.id ? (
            <><dt>Blocks</dt><dd>
              <a href={runHref} onClick={(e) => { if (plainClick(e)) { e.preventDefault(); navigate(runPatch(run.id)); } }}>
                <span data-user-text>{subject}</span>
              </a>
              {k && run.stepCount ? <span>, step {k} of {run.stepCount}</span> : null}
            </dd></>
          ) : null}
          {item.preview ? <><dt>Preview</dt><dd data-user-text>{item.preview}</dd></> : null}
          {build && build.failing.length ? (
            <><dt>Failed</dt><dd>{build.failing.map((g) => g.label).join(", ")}</dd></>
          ) : null}
          {build && item.kind === "approval" && item.decisionKind !== "pull_request" ? (
            <><dt className="ag-sr">Plan</dt><dd>
              <a className="ag-link" href={planHref} data-testid="ag-att-open-plan"
                 onClick={(e) => { if (planHref === buildHref && plainClick(e)) { e.preventDefault(); navigate(buildPatch(build.runId)); } }}>
                Open plan ↗
              </a>
            </dd></>
          ) : null}
          {typeof item.riskTier === "number" ? (
            <><dt>Risk</dt><dd><span title="Higher tiers need a closer look before approving">Tier {item.riskTier}</span></dd></>
          ) : null}
          {decisionId ? (
            <><dt className="ag-sr">Approvals</dt><dd>
              <a className="ag-link" href={linkTo(decisionPatch(decisionId), orgId)}
                 onClick={(e) => { if (plainClick(e)) { e.preventDefault(); navigate(decisionPatch(decisionId)); } }}>
                Open in Approvals ↗
              </a>
            </dd></>
          ) : null}
        </dl>
      ) : null}

      {waiving && build ? (
        <WaiveSheet runId={build.runId} app={build.app} failing={build.failing} projectId={projectId} actor={actor}
                    onClose={() => setWaiving(false)} onDone={() => { setLeaving(true); window.setTimeout(() => onDone?.(), 200); }} />
      ) : null}
    </div>
  );
}
