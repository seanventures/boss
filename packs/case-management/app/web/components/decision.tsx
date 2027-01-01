"use client";
/**
 * The maker's proposal dialog and the checker's review (SPEC J1 steps 6–7, §5.3).
 *
 * The four-eyes rule reads from lib/rules.canApprove, so the button is disabled with the reason
 * ("You are the maker") before a press; the API refuses the same call with 409 regardless.
 */
import { useState } from "react";

import type { CaseDetail, CaseOutcome, Decision, Verdict } from "../lib/api/types";
import { errorText, useApp } from "../lib/app-context";
import { fmtMoney, label } from "../lib/format";
import { canApprove, outcomeBlocked, proposeBlockers, tierName } from "../lib/rules";
import { Dialog, Time } from "./ui";

export function DecisionDialog(props: { c: CaseDetail; onClose: () => void; onDone: (d: Decision) => void }) {
  const { api, config } = useApp();
  const { c } = props;
  const [outcome, setOutcome] = useState<CaseOutcome | "">("");
  const [reason, setReason] = useState("");
  const [checks, setChecks] = useState<Record<string, boolean>>({});
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const blockers = proposeBlockers(c);
  const items = outcome ? config.case_checklist.filter((i) => i.required_for_outcomes.includes(outcome)) : [];
  const checklistDone = items.every((i) => checks[i.id]);
  const codes = config.reason_codes.filter((r) => r.applies_to.includes("case"));
  const ready = !blockers.length && outcome && reason && checklistDone && !busy;

  async function submit() {
    if (!outcome) return;
    setBusy(true); setErr(null);
    try {
      props.onDone(await api.propose(c.case_id, { proposed_outcome: outcome, reason_code: reason, checklist: checks }));
    } catch (e) {
      setErr(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog title={`Propose a decision on ${c.case_id}`} onClose={props.onClose}>
      <form className="cm-form" onSubmit={(e) => { e.preventDefault(); if (ready) void submit(); }}>
        {blockers.length > 0 && (
          <div className="cm-blockers" role="alert">
            <strong>Before you propose</strong>
            <ul>{blockers.map((b) => <li key={b}>{b}</li>)}</ul>
          </div>
        )}
        <fieldset>
          <legend>Outcome</legend>
          {config.outcomes.map((o) => {
            const blocked = outcomeBlocked(o.id, c.screening);
            return (
              <label key={o.id} className="cm-radio" title={blocked ?? undefined}>
                <input type="radio" name="outcome" value={o.id} checked={outcome === o.id} disabled={!!blocked}
                  aria-describedby={blocked ? `why-${o.id}` : undefined} onChange={() => setOutcome(o.id)} />
                {o.label}
                {blocked && <span id={`why-${o.id}`} className="cm-sub">{blocked}</span>}
              </label>
            );
          })}
        </fieldset>
        <label>Reason
          <select required value={reason} onChange={(e) => setReason(e.target.value)}>
            <option value="">Choose…</option>
            {codes.map((r) => <option key={r.code} value={r.code}>{r.label}</option>)}
          </select>
        </label>
        {items.length > 0 && (
          <fieldset>
            <legend>Checklist</legend>
            {items.map((i) => (
              <label key={i.id} className="cm-check">
                <input type="checkbox" checked={!!checks[i.id]} onChange={(e) => setChecks((s) => ({ ...s, [i.id]: e.target.checked }))} />
                {i.label}
              </label>
            ))}
          </fieldset>
        )}
        <p className="cm-hint">Exposure {fmtMoney(c.exposure_amount, c.currency)}, {c.risk_band} risk. The limits matrix picks the approver.</p>
        {err && <p className="cm-flash cm-flash-err" role="alert">{err}</p>}
        <div className="cm-form-actions">
          <button type="button" className="cm-btn cm-btn-ghost" onClick={props.onClose}>Cancel</button>
          <button type="submit" className="cm-btn cm-btn-primary" disabled={!ready}>Propose</button>
        </div>
      </form>
    </Dialog>
  );
}

/** The checker's side-by-side review of the open decision, with approve / return / reject. */
export function ApprovalPanel(props: { c: CaseDetail; decision: Decision; onDone: (d: Decision) => void }) {
  const { api, me, config } = useApp();
  const { c, decision: d } = props;
  const [comment, setComment] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const check = canApprove(me, d, c.narrative?.edited_by ?? [], c.exposure_amount);
  const outcomeLabel = config.outcomes.find((o) => o.id === d.proposed_outcome)?.label ?? label(d.proposed_outcome);
  const isApprover = me.roles.includes("checker") || me.roles.includes("mlro");

  async function send(v: Verdict) {
    if (v !== "approve" && !comment.trim()) { setErr("A comment is required to return or reject"); return; }
    setBusy(true); setErr(null);
    try {
      props.onDone(await api.verdict(d.decision_id, v, comment.trim()));
    } catch (e) {
      setErr(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="cm-approval" aria-labelledby={`ap-${d.decision_id}`}>
      <h3 id={`ap-${d.decision_id}`}>Proposal waiting on {tierName(d.required_tier)}</h3>
      <div className="cm-side-by-side">
        <dl>
          <dt>Proposed</dt><dd>{outcomeLabel}</dd>
          <dt>Reason</dt><dd>{d.reason_code}</dd>
          <dt>Maker</dt><dd>{d.maker_display}, <Time iso={d.made_at} /></dd>
          <dt>Rule</dt><dd>{d.limit_rule}</dd>
          <dt>Tiers</dt><dd>{d.tiers.map(tierName).join(" → ")}</dd>
        </dl>
        <dl>
          <dt>Exposure</dt><dd>{fmtMoney(c.exposure_amount, c.currency)}</dd>
          <dt>Risk</dt><dd>{label(c.risk_band)}</dd>
          <dt>Screening</dt><dd>{c.screening.filter((h) => h.disposition === "true_match").length} true match · {c.screening.length} hits</dd>
          <dt>Narrative</dt><dd>{c.narrative ? `${c.narrative.sentences.length} sentences, v${c.narrative.version}` : "None"}</dd>
        </dl>
      </div>
      {d.approvals.length > 0 && (
        <ol className="cm-approvals">
          {d.approvals.map((a) => <li key={a.at + a.approver_id}>{tierName(a.tier as "checker" | "mlro")}: {a.approver_display} {a.verdict}d{a.comment ? `: “${a.comment}”` : ""}</li>)}
        </ol>
      )}
      {isApprover && d.final_state === "proposed" && (
        <div className="cm-form">
          <label>Comment
            <textarea rows={2} value={comment} onChange={(e) => setComment(e.target.value)} placeholder="Needed to return or reject" />
          </label>
          {err && <p className="cm-flash cm-flash-err" role="alert">{err}</p>}
          <div className="cm-form-actions">
            <button type="button" className="cm-btn" disabled={busy} onClick={() => send("return")}>Return</button>
            <button type="button" className="cm-btn cm-btn-danger" disabled={busy} onClick={() => send("reject")}>Reject</button>
            <button type="button" className="cm-btn cm-btn-primary" disabled={!check.ok || busy}
              aria-describedby={!check.ok ? `why-ap-${d.decision_id}` : undefined}
              onClick={() => send("approve")}>{check.ok ? check.label : "Approve"}</button>
          </div>
          {!check.ok && <p id={`why-ap-${d.decision_id}`} className="cm-why">{check.reason}</p>}
        </div>
      )}
    </section>
  );
}
