"use client";

/**
 * A WORKFLOW BOSS DESIGNED, WAITING FOR A PERSON (T9, BOSSAPP-1572; wireframe in PR #466).
 *
 * Workflows › Designed by BOSS › <name>. A design meeting (or a fork of a standard) left an
 * unpublished draft; nothing it holds runs or joins the library until a person says so. This
 * screen shows the draft's steps (who proposed each and why), how the panel agreed (the
 * transcript and the dissent), the fit score with its reasons, the cost and the missing grants,
 * and answers it: Approve to library (optionally after an edit, optionally starting a run), or
 * Reject with a reason. Both answer the draft's one decision card on the server, so the card on
 * Approvals and this screen can never disagree.
 *
 * The API decides every answer. The buttons mirror it: they need workflow:publish (a member
 * with workflow_manage on an install without enforced identity), and a refused one stays
 * visible, says why in its tooltip and does nothing. An edit that drops a gate the draft had is
 * refused with a 422; its problems are shown beside the step they name, in the API's words.
 *
 * Layout (design-review.css): three columns at 1600 (steps · meeting · rail), two at 1280 (steps
 * over meeting · rail), one below 1024 with the answer as a sticky footer, and full-width
 * buttons on a phone.
 */
// React by name: the suite renders with the classic runtime.
import { actorWords } from "../../lib/actor-words";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  ArrowCounterClockwise, ArrowLeft, ArrowSquareOut, Books, BracketsCurly, CaretDown, CaretRight, CheckCircle,
  GitDiff, Info, PencilSimple, Play, ShieldCheck, Trash, TreeStructure, UserCheck, Warning, XCircle,
} from "@phosphor-icons/react";
import type { WorkflowDesignDetail, WorkflowDesignStep, WorkflowDesignSummary } from "@boss/api-client";

import { useGate } from "../../components/gated";
import { linkTo, navigate, plainClick } from "../agents/live-util";
import { get as getView } from "./delivery-api";
import { useTips } from "./flow/tip-layer";
import {
  approveDesign, getDesign, listDesigns, rejectDesign, usd, type DesignProblem, type DesignRefusal,
} from "../../lib/workflow-designs";

/** The URL parameter that opens this screen in the Workflows area: `&design=<draft id>`. */
export const DESIGN_PARAM = "design";

/** The draft the URL names, or null. */
export function readDesignParam(search: string): string | null {
  const params = new URLSearchParams(search);
  if (params.get("area") !== "delivery_workflows") return null;
  return params.get(DESIGN_PARAM)?.trim() || null;
}

/** Where this screen lives, for a link from elsewhere (the Approvals card). */
export function designHref(draftId: string, orgId?: string | null): string {
  return linkTo({ area: "delivery_workflows", [DESIGN_PARAM]: draftId }, orgId);
}

const STATUS_WORDS: Record<string, { words: string; tone: "amber" | "green" | "red" | "plain"; tip: string }> = {
  pending: { words: "Waiting for you", tone: "amber", tip: "Nothing runs from it until a person approves it" },
  approved: { words: "In the library", tone: "green", tip: "Approved and published as a library version" },
  rejected: { words: "Rejected", tone: "red", tip: "Kept out of the library, with the reason" },
  fell_back: { words: "Fell back", tone: "plain", tip: "The meeting did not finish; the standard ran instead" },
  run_once: { words: "Ran once", tone: "plain", tip: "Ran as a trial, not added to the library" },
};

type Spec = Record<string, unknown> & { steps?: Array<Record<string, unknown>> };

/** The steps a person reads: the server's list, or (while editing) the edited spec's steps
 *  joined back to who proposed each. */
function stepsOf(design: WorkflowDesignDetail, edited: Spec | null): WorkflowDesignStep[] {
  if (!edited) return design.step_list ?? [];
  const byId = new Map((design.step_list ?? []).map((s) => [s.id, s]));
  return (edited.steps ?? []).filter((s) => s && typeof s === "object" && s.id).map((s) => {
    const known = byId.get(String(s.id));
    return known ?? {
      id: String(s.id), name: String(s.name ?? s.title ?? String(s.id).replace(/_/g, " ")),
      what: String(s.kind ?? "step"), kind: String(s.kind ?? "capability"),
      gate: s.kind === "decision" || Boolean(s.approval), skills: [], next: [],
    };
  });
}

function isAcceptance(step: WorkflowDesignStep): boolean {
  return /acceptance/.test(`${step.what} ${step.id}`);
}

function said(value: unknown): string {
  if (value == null) return "";
  if (typeof value === "string") return value;
  try { return JSON.stringify(value, null, 2); } catch { return String(value); }
}

/** Whether the viewport is wide enough for the meeting to start open (≥ 1024 px). */
function useWide(): boolean {
  const [wide, setWide] = useState(true);
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const q = window.matchMedia("(min-width: 1024px)");
    const on = () => setWide(q.matches);
    on();
    q.addEventListener?.("change", on);
    return () => q.removeEventListener?.("change", on);
  }, []);
  return wide;
}

type ReviewProps = { projectId: string; draftId: string; onBack: () => void };

/**
 * A DESIGN THAT ISN'T HERE (UI walk 2026-12-07, D-1): a styled empty state with its icon, what
 * happened in words, and the ways on — the Library, Approvals (where a waiting design's card
 * lives) and, for a fault that is not "not found", Try again. Never a plain red line.
 */
export function DesignMissing({ status, error, onBack, onRetry }: { status: number; error: string; onBack: () => void; onRetry: () => void }) {
  const gone = status === 404 || /not found/i.test(error);
  return (
    <section className="wd-missing" role="status" data-testid="design-load-error" data-kind={gone ? "missing" : "failed"}>
      <span className="wd-missing-ico" aria-hidden>{gone ? <TreeStructure weight="duotone" /> : <Warning weight="duotone" />}</span>
      <h2 className="wd-missing-h">{gone ? "This design isn't here" : "This design could not be loaded"}</h2>
      <p className="wd-missing-line">{gone
        ? "It may have been approved into the library, rejected, or the link is old. Designs waiting for you are on Approvals."
        : `BOSS answered: ${error}. Try again, or open the library.`}</p>
      <div className="wd-missing-acts">
        <button type="button" className="wf-btn wf-btn-primary" onClick={onBack} data-tip="Every workflow in this project's library" data-testid="design-back">
          <Books aria-hidden /> Workflow library</button>
        <a className="wf-btn wf-btn-secondary" href={linkTo({ area: "decisions" })} data-tip="Approvals: a design waiting for you has its card there"
           data-testid="design-approvals" onClick={(e) => { if (!plainClick(e)) return; e.preventDefault(); navigate({ area: "decisions", design: null }); }}>
          <UserCheck aria-hidden /> Approvals</a>
        {!gone ? <button type="button" className="wf-btn wf-btn-secondary" onClick={onRetry} data-tip="Ask BOSS for this design again" data-testid="design-retry">
          <ArrowCounterClockwise aria-hidden /> Try again</button> : null}
      </div>
    </section>
  );
}

/** One draft's review. Keyed by the draft: Back/Forward between two drafts mounts a fresh screen,
 *  so an edit (or a reject reason) made on one is never shown on, or approved as, the other. */
export function DesignReview(props: ReviewProps) {
  return <DesignReviewScreen key={`${props.projectId}:${props.draftId}`} {...props} />;
}

function DesignReviewScreen({ projectId, draftId, onBack }: ReviewProps) {
  useTips();
  const wide = useWide();
  // Both answers need workflow:publish (the API's check; workflow_manage without enforced identity).
  const gate = useGate("workflow:publish", projectId);
  const [design, setDesign] = useState<WorkflowDesignDetail | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [loadStatus, setLoadStatus] = useState(0);
  const [showDiff, setShowDiff] = useState(false);
  const [editing, setEditing] = useState(false);
  const [edited, setEdited] = useState<Spec | null>(null);
  const [jsonOpen, setJsonOpen] = useState(false);
  const [jsonText, setJsonText] = useState("");
  const [jsonError, setJsonError] = useState<string | null>(null);
  const [startRun, setStartRun] = useState(false);
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [refusal, setRefusal] = useState<DesignRefusal | null>(null);
  const [libraryKey, setLibraryKey] = useState<string | null>(null);

  const load = useCallback(async () => {
    const got = await getDesign(projectId, draftId);
    if (got.ok) { setDesign(got.data); setLoadError(null); } else { setLoadError(got.error); setLoadStatus(got.status); }
  }, [projectId, draftId]);
  useEffect(() => { void load(); }, [load]);

  // THE LIBRARY ENTRY: the draft names its definition; the library list names its key.
  const definitionId = design?.definition_id ?? null;
  const approved = design?.status === "approved";
  useEffect(() => {
    if (!approved || !definitionId) return;
    let live = true;
    void getView<{ items?: Array<{ definition_id?: string; workflow_key?: string }> }>("library", projectId)
      .then((got) => {
        if (!live || "error" in got) return;
        const hit = (got.items ?? []).find((w) => w.definition_id === definitionId);
        setLibraryKey(hit?.workflow_key ?? null);
      });
    return () => { live = false; };
  }, [approved, definitionId, projectId]);

  const steps = useMemo(() => (design ? stepsOf(design, edited) : []), [design, edited]);
  const problemsFor = (stepId: string | null): DesignProblem[] =>
    (refusal?.problems ?? []).filter((p) => p.step_id === stepId);

  if (loadError && !design) {
    return (
      <div className="wd" data-testid="design-review">
        <DesignMissing status={loadStatus} error={loadError} onBack={onBack} onRetry={() => void load()} />
      </div>
    );
  }
  if (!design) return <p className="wf-faint" data-testid="design-loading">Loading the design…</p>;

  const pending = design.status === "pending";
  const status = STATUS_WORDS[design.status] ?? { words: design.status, tone: "plain" as const, tip: "" };
  const fallback = design.fallback || "the standard workflow";
  const added = new Set(design.diff_vs_nearest?.added ?? []);
  const best = design.fit?.[0] ?? design.best_fit ?? null;
  const transcript = design.meeting?.transcript ?? {};
  const rounds = transcript.rounds ?? [];
  const dissenters = new Set((design.dissent ?? []).map((d) => d.seat).filter(Boolean));
  const meetingRun = design.meeting?.run_id ?? null;
  const generalProblems = (refusal?.problems ?? []).filter((p) => !p.step_id || !steps.some((s) => s.id === p.step_id));

  const startEdit = () => {
    setEditing(true);
    setEdited((prev) => prev ?? JSON.parse(JSON.stringify(design.spec ?? {})) as Spec);
  };
  const resetEdit = () => {
    setEditing(false); setEdited(null); setJsonOpen(false); setJsonError(null); setRefusal(null);
  };
  const removeStep = (id: string) => {
    setEdited((prev) => {
      const base = prev ?? (JSON.parse(JSON.stringify(design.spec ?? {})) as Spec);
      return { ...base, steps: (base.steps ?? []).filter((s) => String(s.id) !== id) };
    });
  };
  const renameStep = (id: string, name: string) => {
    setEdited((prev) => {
      const base = prev ?? (JSON.parse(JSON.stringify(design.spec ?? {})) as Spec);
      return { ...base, steps: (base.steps ?? []).map((s) => (String(s.id) === id ? { ...s, name } : s)) };
    });
  };
  const openJson = () => {
    setJsonOpen(true);
    setJsonText(JSON.stringify(edited ?? design.spec ?? {}, null, 2));
    setJsonError(null);
  };
  const applyJson = () => {
    try {
      const parsed = JSON.parse(jsonText) as Spec;
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed) || !Array.isArray(parsed.steps)) {
        setJsonError("The spec needs a steps list.");
        return;
      }
      // Each step is an object with an id: a null or a bare value would break the step list (the
      // API refuses such a spec too; this keeps the screen standing while you fix it).
      const bad = parsed.steps.findIndex((s) => !s || typeof s !== "object" || Array.isArray(s) || !String((s as { id?: unknown }).id ?? "").trim());
      if (bad >= 0) {
        setJsonError(`Step ${bad + 1} needs to be an object with an id.`);
        return;
      }
      setEdited(parsed); setJsonError(null); setJsonOpen(false);
    } catch (e) {
      setJsonError(`Not valid JSON: ${String((e as Error)?.message ?? e)}`);
    }
  };

  // JSON TYPED BUT NOT APPLIED: Approve would publish the last applied edit, not the text on
  // screen, so it waits until the person applies or discards it.
  const jsonUnapplied = editing && jsonOpen
    && jsonText !== JSON.stringify(edited ?? design.spec ?? {}, null, 2);
  const JSON_FIRST = "Apply or discard your JSON edit first";
  const approve = async () => {
    if (!gate.allowed || busy || !pending || jsonUnapplied) return;
    setBusy("approve"); setRefusal(null);
    const got = await approveDesign(projectId, draftId, { spec: edited, startRun });
    setBusy(null);
    if (!got.ok) { setRefusal(got); return; }
    if (got.data.draft) setDesign(got.data.draft); else await load();
    setEditing(false); setEdited(null); setJsonOpen(false);
  };
  const reject = async () => {
    if (!gate.allowed || busy || !pending || !reason.trim()) return;
    setBusy("reject"); setRefusal(null);
    const got = await rejectDesign(projectId, draftId, reason);
    setBusy(null);
    if (!got.ok) { setRefusal(got); return; }
    if (got.data.draft) setDesign(got.data.draft); else await load();
    setRejecting(false);
  };

  const libraryHref = libraryKey
    ? linkTo({ area: "delivery_workflows", tab: "library", wf: libraryKey })
    : linkTo({ area: "delivery_workflows", tab: "library" });
  const runId = design.started_run_id ?? null;
  const go = (patch: Record<string, string | null>) => (e: React.MouseEvent) => {
    if (!plainClick(e)) return;
    e.preventDefault();
    navigate({ [DESIGN_PARAM]: null, ...patch });
  };
  const refusedTip = gate.allowed ? "" : `${gate.reason} (a member with workflow_manage on an install without identity)`;

  return (
    <div className="wd" data-testid="design-review" data-status={design.status}>
      <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm wd-back" onClick={onBack}
              data-tip="Back to the library" data-testid="design-back">
        <ArrowLeft aria-hidden /> Workflows › Designed by BOSS
      </button>
      <header className="wd-head">
        <div className="wd-title">
          <TreeStructure aria-hidden className="wd-title-icon" />
          <h2 data-testid="design-name">{design.name || "Designed workflow"}</h2>
          <span className="wf-tag" data-tip={design.origin === "forked"
            ? `A copy of ${design.nearest_standard || "a standard"}, changed for this brief`
            : "An agent panel designed it for this brief"} tabIndex={0} data-testid="design-origin">
            {design.origin === "forked" ? `Copy of ${design.nearest_standard || "a standard"}` : "Designed by BOSS"}
          </span>
          <span className="wf-chip" data-amber={status.tone === "amber" ? "" : undefined} data-tone={status.tone}
                data-tip={status.tip} tabIndex={0} data-testid="design-status">{status.words}</span>
          {meetingRun ? (
            <a className="wf-btn wf-btn-ghost wf-btn-sm wd-meeting-link" href={linkTo({ area: "meetings", meeting: meetingRun })}
               onClick={go({ area: "meetings", meeting: meetingRun })}
               data-tip="Open the meeting that designed it" data-testid="design-meeting-link">
              <ArrowSquareOut aria-hidden /> Meeting
            </a>
          ) : null}
        </div>
        {design.brief ? <p className="wf-faint wd-brief" data-testid="design-brief">{design.brief}</p> : null}
        {pending ? (
          <p className="wf-faint" data-testid="design-fallback">Until you answer, {fallback} runs.</p>
        ) : null}
      </header>

      <div className="wd-grid">
        {/* STEPS */}
        <section className="wd-steps" aria-label="Steps">
          <div className="wf-section-title wd-section-head">
            <span>Steps ({steps.length})</span>
            <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm" aria-pressed={showDiff}
                    onClick={() => setShowDiff((v) => !v)} data-testid="design-diff-toggle"
                    data-tip={design.nearest_standard
                      ? `What changed against ${design.nearest_standard}`
                      : "What this adds: there is no standard to compare with"}>
              <GitDiff aria-hidden /> Diff
            </button>
          </div>
          {showDiff ? (
            <div className="wd-diff" data-testid="design-diff">
              {(["added", "removed", "reordered"] as const).map((k) => {
                const ids = design.diff_vs_nearest?.[k] ?? [];
                return ids.length ? (
                  <p key={k} className="wf-faint" data-testid={`design-diff-${k}`}>
                    <strong>{k === "added" ? "Adds" : k === "removed" ? "Removes" : "Reorders"}:</strong>{" "}
                    {ids.map((i) => i.replace(/_/g, " ")).join(", ")}
                  </p>
                ) : null;
              })}
              {!["added", "removed", "reordered"].some((k) => (design.diff_vs_nearest?.[k as "added"] ?? []).length) ? (
                <p className="wf-faint">No change against {design.nearest_standard || "a standard"}.</p>
              ) : null}
              {design.nearest_standard ? <p className="wf-faint">Against {design.nearest_standard}.</p> : null}
            </div>
          ) : null}
          <ol className="wd-step-list" data-testid="design-steps">
            {steps.map((step, i) => {
              const problems = problemsFor(step.id);
              return (
                <li key={step.id} className="wd-step" data-testid={`design-step-${step.id}`}
                    data-invalid={problems.length ? "" : undefined}>
                  <span className="wd-step-no" aria-hidden>{i + 1}</span>
                  <div className="wd-step-body">
                    <div className="wd-step-line">
                      {editing ? (
                        <input className="wd-step-name-input" aria-label={`Name of step ${step.id}`}
                               value={String((edited?.steps ?? []).find((s) => String(s.id) === step.id)?.name ?? step.name)}
                               onChange={(e) => renameStep(step.id, e.target.value)}
                               data-testid={`design-step-name-${step.id}`} />
                      ) : <span className="wd-step-name">{step.id}</span>}
                      <span className="wf-faint wd-step-what">{step.what}</span>
                      {added.has(step.id) ? (
                        <span className="wf-tag" data-kind="yours" tabIndex={0}
                              data-tip="Not in the nearest standard: this design adds it">+added</span>
                      ) : null}
                      {isAcceptance(step) ? (
                        <span className="wd-icon" tabIndex={0} data-tip="Acceptance: checked against the brief before it is done"
                              aria-label="Acceptance check"><ShieldCheck aria-hidden /></span>
                      ) : null}
                      {step.gate ? (
                        <span className="wd-icon wd-gate" tabIndex={0} aria-label="A person's gate"
                              data-tip="A person's gate: an edit may not remove it"
                              data-testid={`design-gate-${step.id}`}><UserCheck aria-hidden /> gate</span>
                      ) : null}
                      {step.why ? (
                        <span className="wd-icon" tabIndex={0} aria-label={`Why ${step.id}`}
                              data-tip={`${step.proposed_by ? `${step.proposed_by}: ` : ""}${step.why}`}><Info aria-hidden /></span>
                      ) : null}
                      {editing ? (
                        <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm wf-btn-icon wd-step-remove"
                                aria-label={`Remove ${step.id}`} onClick={() => removeStep(step.id)}
                                data-tip={step.gate ? "Remove this step. A gate the draft has cannot be removed: approving will refuse it"
                                  : "Remove this step from your edit"}
                                data-testid={`design-step-remove-${step.id}`}><Trash aria-hidden /></button>
                      ) : null}
                    </div>
                    {step.proposed_by || step.why ? (
                      <p className="wf-faint wd-step-why">
                        {step.proposed_by ? `by ${step.proposed_by}` : ""}{step.proposed_by && step.why ? " · " : ""}
                        {step.why ? `“${step.why}”` : ""}
                      </p>
                    ) : null}
                    {problems.map((p, k) => (
                      <p key={k} className="wf-field-error wd-problem" role="alert" data-testid={`design-problem-${step.id}`}>
                        <Warning aria-hidden /> {p.message}
                      </p>
                    ))}
                  </div>
                </li>
              );
            })}
          </ol>
          {pending ? (
            <div className="wd-edit-bar">
              {!editing ? (
                <button type="button" className="wf-btn wf-btn-sm" onClick={startEdit} data-testid="design-edit"
                        data-tip="Change the draft before you approve it. Gates the draft has cannot be removed">
                  <PencilSimple aria-hidden /> Edit before approving
                </button>
              ) : (
                <>
                  <span className="wf-chip" data-amber="" data-testid="design-edited">
                    {edited && JSON.stringify(edited) !== JSON.stringify(design.spec) ? "Edited: you approve your version" : "Editing"}
                  </span>
                  <button type="button" className="wf-btn wf-btn-sm" onClick={openJson} data-testid="design-edit-json"
                          data-tip="Edit the whole spec as JSON"><BracketsCurly aria-hidden /> JSON</button>
                  <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm" onClick={resetEdit}
                          data-testid="design-edit-reset" data-tip="Drop your changes and keep the meeting's draft">
                    <ArrowCounterClockwise aria-hidden /> Undo edits
                  </button>
                </>
              )}
            </div>
          ) : null}
          {editing && jsonOpen ? (
            <label className="wf-field wd-json" data-testid="design-json">
              <span>The spec (JSON)</span>
              <textarea value={jsonText} onChange={(e) => setJsonText(e.target.value)} rows={14} spellCheck={false}
                        aria-invalid={jsonError ? true : undefined} data-testid="design-json-text" />
              {jsonError ? <span className="wf-field-error" role="alert" data-testid="design-json-error">{jsonError}</span> : null}
              <span className="wd-row">
                <button type="button" className="wf-btn wf-btn-sm wf-btn-primary" onClick={applyJson}
                        data-testid="design-json-apply" data-tip="Use this spec as your edit"><CheckCircle aria-hidden /> Use it</button>
                <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm" onClick={() => setJsonOpen(false)}
                        data-testid="design-json-cancel" data-tip="Close without changing your edit"><XCircle aria-hidden /> Cancel</button>
              </span>
            </label>
          ) : null}
        </section>

        {/* HOW THE PANEL AGREED */}
        <details className="wd-meet" open={wide || undefined} data-testid="design-meeting">
          <summary className="wf-section-title wd-section-head" data-tip="Who proposed what, and who disagreed">
            <CaretRight aria-hidden className="wd-caret" /> How the panel agreed
          </summary>
          {rounds.length === 0 && !transcript.synthesis ? (
            <p className="wf-faint" data-testid="design-no-meeting">
              {design.origin === "forked" ? `A copy of ${design.nearest_standard || "a standard"}: no meeting was held.` : "No transcript was kept."}
            </p>
          ) : (
            <>
              <ul className="wd-flow" data-testid="design-flow">
                {(rounds[0]?.turns ?? []).map((t) => (
                  <li key={t.seat} className="wd-flow-row">
                    <span className="wf-turn-role">{t.seat}</span>
                    <span aria-hidden>→</span>
                    <span className="wd-flow-gist">{t.gist || "proposed"}</span>
                    {dissenters.has(t.seat)
                      ? <span className="wd-no" tabIndex={0} data-tip="Disagreed: see the dissent"><XCircle aria-hidden /> dissent</span>
                      : <span className="wd-yes" tabIndex={0} data-tip="Agreed with the result"><CheckCircle aria-hidden /> agreed</span>}
                  </li>
                ))}
                {transcript.synthesis ? (
                  <li className="wd-flow-row">
                    <span className="wf-turn-role">Facilitator</span><span aria-hidden>→</span>
                    <span className="wd-flow-gist">{steps.length} steps{dissenters.size ? `, ${dissenters.size} dissent` : ""}</span>
                  </li>
                ) : null}
              </ul>
              <details className="wd-transcript" data-testid="design-transcript">
                <summary data-tip="Everything each seat said, round by round">
                  <CaretDown aria-hidden /> Transcript ({rounds.length} round{rounds.length === 1 ? "" : "s"})
                </summary>
                {rounds.map((r) => (
                  <div key={r.round} className="wd-round">
                    <p className="wf-section-title">{r.round}</p>
                    {r.turns.map((t) => (
                      <div key={`${r.round}-${t.seat}`} className="wf-turn">
                        <span className="wf-turn-role">{t.seat}</span>
                        <div className="wf-turn-text">{said(t.said) || t.gist || ""}</div>
                      </div>
                    ))}
                  </div>
                ))}
                {transcript.synthesis ? (
                  <div className="wf-turn role-answer">
                    <span className="wf-turn-role">Minutes</span>
                    <div className="wf-turn-text">{said(transcript.synthesis)}</div>
                  </div>
                ) : null}
              </details>
            </>
          )}
          {(design.dissent ?? []).length ? (
            <div className="wd-dissent" data-testid="design-dissent">
              {(design.dissent ?? []).map((d, i) => (
                <p key={i} className="wf-faint">Dissent — {d.seat}: “{d.point}”</p>
              ))}
            </div>
          ) : null}
        </details>

        {/* THE RAIL: what to know, then the answer. Below 1024 px it splits (CSS). */}
        <aside className="wd-rail">
          <div className="wd-facts">
            <div className="gv-card" data-testid="design-fit">
              <p className="gv-card-title">Fit</p>
              {best ? (
                <p className="wd-fit">
                  <span>{best.key || "best standard"}</span>
                  <span className="wf-chip" data-tone={best.score != null && best.score >= 80 ? "green" : best.score != null && best.score >= 55 ? "amber" : "red"}>
                    {best.words ?? "Scored"}
                  </span>
                  <strong data-testid="design-fit-score">{best.score ?? "–"}</strong>
                  <span className="wd-icon" tabIndex={0} aria-label="Why this score" data-testid="design-fit-why"
                        data-tip={`${best.because || "No reason given"}${best.missing.length ? `; missing: ${best.missing.join(", ")}` : ""}`}>
                    <Info aria-hidden />
                  </span>
                </p>
              ) : <p className="wf-faint">No fit check ran.</p>}
              {best ? (
                <p className="wf-faint wd-fit-because" data-testid="design-fit-because">
                  {[best.because ? best.because.replace(/\.?$/, ".") : "",
                    best.missing.length ? `Missing: ${best.missing.join(", ")}.` : ""].filter(Boolean).join(" ")}
                </p>
              ) : null}
              {(design.fit ?? []).slice(1).map((f) => (
                <p key={String(f.key)} className="wf-faint wd-fit-more">{f.key}: {f.words} ({f.score ?? "–"})</p>
              ))}
            </div>
            <div className="gv-card" data-testid="design-cost">
              <p className="gv-card-title">Cost &amp; estimate</p>
              <p className="wf-faint">
                Meeting {usd(design.cost_usd_micros)}{design.model_calls ? ` · ${design.model_calls} calls` : ""}
              </p>
              {design.estimate?.minutes ? (
                <p className="wf-faint">Typical run ~{design.estimate.minutes} min
                  {design.estimate.usd != null ? ` · ~$${design.estimate.usd.toFixed(2)}` : ""}</p>
              ) : null}
            </div>
            {(design.missing_grants ?? []).length ? (
              <div className="gv-card wd-grants" data-testid="design-grants">
                <p className="gv-card-title"><Warning aria-hidden /> Missing grants ({design.missing_grants.length})</p>
                {design.missing_grants.map((g, i) => (
                  <p key={i} className="wf-faint">
                    {g.step_id} → {g.skill ? `skill ${g.skill}` : `MCP ${g.mcp}`}
                  </p>
                ))}
                <a className="wf-btn wf-btn-sm" href={linkTo({ area: "workforce", view: "directory" })}
                   onClick={go({ area: "workforce", view: "directory", tab: null })}
                   data-tip="Grant it to an agent (Agent Studio). Nothing is granted by approving"
                   data-testid="design-grants-link"><ArrowSquareOut aria-hidden /> Agent Studio</a>
              </div>
            ) : null}
          </div>

          <div className="wd-decide" data-testid="design-decide">
            {pending ? (
              <>
                <label className="wd-start" data-tip="Start a run on the new version as soon as it is approved">
                  <input type="checkbox" checked={startRun} onChange={(e) => setStartRun(e.target.checked)}
                         disabled={!gate.allowed} data-testid="design-start-run" />
                  <Play aria-hidden /> Start a run on it
                </label>
                <button type="button" className="wf-btn wf-btn-primary wd-approve"
                        title={!gate.allowed ? refusedTip : jsonUnapplied ? JSON_FIRST : undefined} {...gate.props}
                        data-tip={!gate.allowed ? refusedTip : jsonUnapplied ? JSON_FIRST
                          : edited ? "Publish your edited version to the library" : "Publish it to the project's library"}
                        aria-disabled={!gate.allowed || Boolean(busy) || jsonUnapplied || undefined}
                        onClick={() => void approve()} data-testid="design-approve">
                  <Books aria-hidden /> {busy === "approve" ? "Approving…" : "Approve to library"}
                  {gate.sr}
                </button>
                {!rejecting ? (
                  <button type="button" className="wf-btn wf-btn-danger wd-reject"
                          title={gate.allowed ? undefined : refusedTip} {...gate.props}
                          data-tip={gate.allowed ? `Keep it out of the library; ${fallback} keeps running` : refusedTip}
                          aria-disabled={!gate.allowed || Boolean(busy) || undefined}
                          onClick={() => { if (gate.allowed && !busy) setRejecting(true); }} data-testid="design-reject">
                    <XCircle aria-hidden /> Reject…
                    {gate.sr}
                  </button>
                ) : (
                  <div className="wf-field wd-reject-form" data-testid="design-reject-form">
                    <label htmlFor={`wd-why-${draftId}`}><span>Why? (kept with the draft)</span></label>
                    <textarea id={`wd-why-${draftId}`} value={reason} onChange={(e) => setReason(e.target.value)} rows={3}
                              maxLength={1000} required aria-required data-testid="design-reject-reason" />
                    <span className="wd-row">
                      <button type="button" className="wf-btn wf-btn-danger wf-btn-sm" data-testid="design-reject-send"
                              aria-disabled={!reason.trim() || Boolean(busy) || undefined}
                              data-tip={reason.trim() ? "Reject it with this reason" : "Say why first: the reason is required"}
                              title={reason.trim() ? undefined : "Say why first: the reason is required"}
                              onClick={() => void reject()}>
                        <XCircle aria-hidden /> {busy === "reject" ? "Rejecting…" : "Reject"}
                      </button>
                      <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm" data-testid="design-reject-cancel"
                              data-tip="Keep it waiting" onClick={() => { setRejecting(false); setReason(""); }}>
                        <ArrowCounterClockwise aria-hidden /> Cancel
                      </button>
                    </span>
                  </div>
                )}
              </>
            ) : approved ? (
              <div className="wd-outcome" data-testid="design-approved">
                <p><CheckCircle aria-hidden /> Approved{design.decided_by ? ` by ${actorWords(design.decided_by)}` : ""}.</p>
                <a className="wf-btn wf-btn-sm" href={libraryHref}
                   onClick={go({ area: "delivery_workflows", tab: "library", wf: libraryKey })}
                   data-tip="Open it in the library" data-testid="design-library-link">
                  <Books aria-hidden /> In the library
                </a>
                {runId ? (
                  <a className="wf-btn wf-btn-sm" href={linkTo({ area: "delivery_workflows", wfr: runId })}
                     onClick={go({ area: "delivery_workflows", wfr: runId })}
                     data-tip="The run started on the new version" data-testid="design-run-link">
                    <Play aria-hidden /> The run it started
                  </a>
                ) : null}
              </div>
            ) : design.status === "rejected" ? (
              <div className="wd-outcome" data-testid="design-rejected">
                <p><XCircle aria-hidden /> Rejected{design.decided_by ? ` by ${actorWords(design.decided_by)}` : ""}.</p>
                {design.reject_reason ? <p className="wf-faint">“{design.reject_reason}”</p> : null}
                <p className="wf-faint">{fallback} keeps running.</p>
              </div>
            ) : (
              <p className="wf-faint" data-testid="design-closed">This draft can no longer be answered.</p>
            )}
            {refusal ? (
              <div className="wf-field-error wd-refusal" role="alert" data-testid="design-refusal">
                <p className="wd-refusal-line"><Warning aria-hidden /> <span>{refusal.error}</span></p>
                {generalProblems.map((p, i) => <p key={i} data-testid="design-problem-general">{p.message}</p>)}
              </div>
            ) : null}
          </div>
        </aside>
      </div>
    </div>
  );
}

/** Library › Designed by BOSS: the drafts waiting for a person, each opening its review.
 *  Nothing when the switch is off or nothing waits. */
export function DesignedByBoss({ projectId, onOpen }: { projectId: string; onOpen: (draftId: string) => void }) {
  const [items, setItems] = useState<WorkflowDesignSummary[]>([]);
  useEffect(() => {
    let live = true;
    void listDesigns(projectId, "pending").then((got) => {
      if (!live) return;
      setItems(got.ok && got.data.enabled ? got.data.items ?? [] : []);
    });
    return () => { live = false; };
  }, [projectId]);
  if (!items.length) return null;
  return (
    <section className="wd-waiting" aria-label="Designed by BOSS" data-testid="designed-by-boss">
      <p className="wf-section-title"><TreeStructure aria-hidden /> Designed by BOSS · waiting for you ({items.length})</p>
      <ul>
        {items.map((d) => (
          <li key={d.id}>
            <a href={designHref(d.id)} data-testid={`designed-open-${d.id}`}
               data-tip="Review it, then approve it to the library or reject it"
               onClick={(e) => { if (!plainClick(e)) return; e.preventDefault(); onOpen(d.id); }}>
              <CaretRight aria-hidden /> {d.name || "Designed workflow"}
            </a>
            <span className="wf-faint"> · {d.steps} steps{d.best_fit?.words ? ` · ${d.best_fit.words}` : ""}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}
