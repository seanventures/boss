"use client";
/**
 * QA sampling (SPEC J5, §8.2): the week's sample, each item scored against the checklist. A QA
 * reviewer reads and scores; they never change a decision — a `fail` only raises a finding.
 */
import { useState } from "react";

import type { QaItem, QaReviewInput, QaSample } from "../lib/api/types";
import { errorText, useApp, useLoad } from "../lib/app-context";
import { Dialog, Empty, Failed, Loading, Time } from "./ui";

const RESULT: Record<string, string> = { pass: "Pass", pass_with_comments: "Pass, comments", fail: "Fail" };

export function QaSampling() {
  const { api, me } = useApp();
  const load = useLoad(() => api.qaSamples(), "qa");
  const [reviewing, setReviewing] = useState<{ sample: QaSample; item: QaItem } | null>(null);
  const canReview = me.roles.includes("qa");
  return (
    <section className="cm-page" aria-labelledby="qa-title">
      <div className="cm-page-head"><h1 id="qa-title">QA sampling</h1></div>
      {load.status === "loading" && <Loading what="samples" />}
      {load.status === "error" && <Failed message={load.message} onRetry={load.reload} />}
      {load.status === "ready" && !load.data.length && <Empty>No sample drawn yet. The sampler runs every Monday.</Empty>}
      {load.status === "ready" && load.data.map((s) => {
        const done = s.items.filter((i) => i.review).length;
        const failed = s.items.filter((i) => i.review?.result === "fail").length;
        return (
          <section key={s.sample_id} className="cm-card" aria-labelledby={`qa-${s.sample_id}`}>
            <h2 id={`qa-${s.sample_id}`} className="cm-h3">{s.period} <span className="cm-sub" title={s.rule}>· {done}/{s.items.length} reviewed{failed ? ` · ${failed} fail` : ""}</span></h2>
            <table className="cm-table">
              <thead><tr><th scope="col">Item</th><th scope="col">Maker</th><th scope="col">Closed</th><th scope="col">Outcome</th><th scope="col">Result</th><th scope="col"><span className="cm-sr">Actions</span></th></tr></thead>
              <tbody>
                {s.items.map((i) => (
                  <tr key={i.item_ref}>
                    <td data-label="Item" className="cm-mono">{i.item_ref}</td>
                    <td data-label="Maker">{i.maker_display}</td>
                    <td data-label="Closed"><Time iso={i.closed_at} /></td>
                    <td data-label="Outcome">{i.outcome}</td>
                    <td data-label="Result">{i.review ? <span className={`cm-badge ${i.review.result === "fail" ? "cm-band-critical" : "cm-ok"}`}>{RESULT[i.review.result]} · {i.review.score}</span> : <span className="cm-muted">Open</span>}</td>
                    <td className="cm-actions-cell"><div className="cm-actions">
                      {canReview && !i.review && i.maker_display !== me.display_name && (
                        <button type="button" className="cm-btn" onClick={() => setReviewing({ sample: s, item: i })}>Review</button>
                      )}
                    </div></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </section>
        );
      })}
      {reviewing && (
        <ReviewDialog item={reviewing.item} onClose={() => setReviewing(null)} onSubmit={async (input) => {
          const updated = await api.submitQaReview(reviewing.sample.sample_id, input);
          if (load.status === "ready") load.set(load.data.map((s) => s.sample_id === updated.sample_id ? updated : s));
          setReviewing(null);
        }} />
      )}
    </section>
  );
}

function ReviewDialog(props: { item: QaItem; onClose: () => void; onSubmit: (i: QaReviewInput) => Promise<void> }) {
  const { config } = useApp();
  const [answers, setAnswers] = useState<Record<string, boolean>>({});
  const [result, setResult] = useState<QaReviewInput["result"] | "">("");
  const [finding, setFinding] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const needsFinding = result === "fail" || result === "pass_with_comments";
  const ok = result && (!needsFinding || finding.trim());
  return (
    <Dialog title={`Review ${props.item.item_ref}`} onClose={props.onClose}>
      <form className="cm-form" onSubmit={async (e) => {
        e.preventDefault();
        if (!ok) return;
        try { await props.onSubmit({ item_ref: props.item.item_ref, answers, result: result as QaReviewInput["result"], finding: finding.trim() }); }
        catch (er) { setErr(errorText(er)); }
      }}>
        <fieldset>
          <legend>Checklist</legend>
          {config.qa_checklist.map((q) => (
            <label key={q.id} className="cm-check">
              <input type="checkbox" checked={!!answers[q.id]} onChange={(e) => setAnswers((a) => ({ ...a, [q.id]: e.target.checked }))} /> {q.label}
            </label>
          ))}
        </fieldset>
        <fieldset>
          <legend>Result</legend>
          {(["pass", "pass_with_comments", "fail"] as const).map((r) => (
            <label key={r} className="cm-radio"><input type="radio" name="qa-result" checked={result === r} onChange={() => setResult(r)} /> {RESULT[r]}</label>
          ))}
        </fieldset>
        <label>Finding{needsFinding && " (required)"}<textarea rows={3} value={finding} onChange={(e) => setFinding(e.target.value)} /></label>
        {result === "fail" && <p className="cm-hint">A fail notifies the maker and the MLRO, who can reopen the item.</p>}
        {err && <p className="cm-flash cm-flash-err" role="alert">{err}</p>}
        <div className="cm-form-actions">
          <button type="button" className="cm-btn cm-btn-ghost" onClick={props.onClose}>Cancel</button>
          <button type="submit" className="cm-btn cm-btn-primary" disabled={!ok}>Submit</button>
        </div>
      </form>
    </Dialog>
  );
}
