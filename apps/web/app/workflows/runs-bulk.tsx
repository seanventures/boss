"use client";

/**
 * THE RUNS LIST'S TAG CHIPS AND BULK ACTIONS (BOSSAPP-1519).
 *
 * Runs were found by workflow, status and title, and stopped or removed one at a time, each with
 * a browser confirm. Here: type `key=value` to filter the list by tag (a run's own tags are chips
 * too, a click adds one), tick runs or leave none ticked to mean "everything the chips select",
 * and Stop, Run again or Purge them. Every action previews first, the count and what is left out
 * and why, in the page, and acts only for that count (the API refuses a count that has since
 * changed). Purge asks why: the reason goes in the audit log with the ids.
 *
 * The buttons are gated on the permission each action needs; the API decides every call.
 */
import React, { useState } from "react";
import { ArrowClockwise, Check, Plus, Stop, Tag, Trash, X } from "@phosphor-icons/react";

import { GatedButton } from "../../components/gated";
import type { Permission } from "../../lib/identity/permissions.gen";
import {
  BULK_VERB, addTerm, bulkFilter, parseTagTerm, previewSentence, resultSentence,
  type BulkAction, type BulkPreview,
} from "../../lib/run-tags";
import { post } from "./delivery-api";
import "./runs-bulk.css";

const PERMISSION: Record<BulkAction, Permission> = {
  cancel: "workflow_run:control",
  rerun: "workflow_run:start",
  purge: "workflow_run:delete",
};

const ICON = { cancel: Stop, rerun: ArrowClockwise, purge: Trash } as const;

/** A run's tags as small chips; pressing one filters the list by it. */
export function RunTagChips({ tags, onPick }: {
  tags?: Record<string, string> | null;
  onPick?: (term: string) => void;
}) {
  const entries = Object.entries(tags ?? {});
  if (!entries.length) return null;
  return (
    <span className="rb-tags" data-testid="dw-run-tags">
      {entries.map(([k, v]) => (
        <button key={k} type="button" className="rb-tag" data-testid="dw-run-tag"
                title={`Show runs tagged ${k}=${v}`}
                onClick={(e) => { e.stopPropagation(); onPick?.(`${k}=${v}`); }}>
          <Tag size={11} weight="bold" aria-hidden />{k}={v}
        </button>
      ))}
    </span>
  );
}

/** The tag filter: chips, and a field to add one. */
export function TagFilter({ terms, onChange }: {
  terms: string[];
  onChange: (terms: string[]) => void;
}) {
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<string | null>(null);
  const add = () => {
    const parsed = parseTagTerm(draft);
    if ("error" in parsed) { setError(parsed.error); return; }
    onChange(addTerm(terms, parsed.term));
    setDraft("");
    setError(null);
  };
  return (
    <div className="rb-filter" data-testid="dw-tag-filter">
      {terms.map((term) => (
        <span key={term} className="rb-chip" data-testid="dw-tag-chip">
          <Tag size={12} weight="bold" aria-hidden />{term}
          <button type="button" className="rb-chip-x" aria-label={`Remove ${term}`}
                  data-testid="dw-tag-chip-remove"
                  onClick={() => onChange(terms.filter((t) => t !== term))}>
            <X size={11} weight="bold" aria-hidden />
          </button>
        </span>
      ))}
      <form className="rb-add" onSubmit={(e) => { e.preventDefault(); add(); }}>
        <input value={draft} onChange={(e) => { setDraft(e.target.value); setError(null); }}
               placeholder="tag key=value" aria-label="Filter by tag" data-testid="dw-tag-input"
               aria-invalid={error ? true : undefined} />
        <button type="submit" className="wf-btn wf-btn-sm" data-testid="dw-tag-add"
                title="Show only runs with this tag">
          <Plus size={12} weight="bold" aria-hidden /> Filter
        </button>
      </form>
      {error ? <span className="rb-error" role="alert" data-testid="dw-tag-error">{error}</span> : null}
    </div>
  );
}

/** Stop / Run again / Purge for the ticked runs, or for every run the chips select. */
export function BulkBar({ projectId, actor, terms, selected, onClearSelection, onDone }: {
  projectId: string;
  actor: string;
  terms: string[];
  selected: string[];
  onClearSelection: () => void;
  /** After an action ran: reload the list. */
  onDone: () => void;
}) {
  const [preview, setPreview] = useState<BulkPreview | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const scope = bulkFilter(projectId, terms, selected);
  // Only once something narrows the list: a bulk stop or purge of every run is not offered.
  if (!terms.length && !selected.length && !preview && !notice) return null;

  const ask = async (action: BulkAction) => {
    setBusy(true);
    setNotice(null);
    const r = await post("bulk_preview", { ...scope, bulk_action: action, actor });
    setBusy(false);
    if (!r.ok) { setNotice(r.error ?? "The preview was refused."); return; }
    setReason("");
    setPreview(r.data as BulkPreview);
  };
  const confirm = async () => {
    if (!preview) return;
    setBusy(true);
    const r = await post(`bulk_${preview.action}`, {
      ...scope, actor, expect: preview.count, reason: reason.trim(),
      ...(preview.limit ? { limit: preview.limit } : {}),
    });
    setBusy(false);
    if (!r.ok) {
      // THE SELECTION CHANGED: the API sends the new preview; show it and ask again.
      const body = r as { status?: number; error?: string };
      if (body.status === 409) {
        const again = await post("bulk_preview", { ...scope, bulk_action: preview.action, actor });
        if (again.ok) setPreview(again.data as BulkPreview);
      }
      setNotice(r.error ?? "Refused.");
      return;
    }
    setNotice(resultSentence(preview.action, r.data as Record<string, unknown>));
    setPreview(null);
    onClearSelection();
    onDone();
  };
  const needsReason = preview?.action === "purge" && reason.trim().length < 3;

  return (
    <div className="rb-bar" data-testid="dw-bulk-bar">
      <span className="detail rb-scope" data-testid="dw-bulk-scope">
        {selected.length ? `${selected.length} ticked` : "Every run these tags select"}
        {selected.length ? (
          <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm" onClick={onClearSelection}
                  data-testid="dw-bulk-clear">
            <X size={12} weight="bold" aria-hidden /> Clear
          </button>
        ) : null}
      </span>
      {(["cancel", "rerun", "purge"] as const).map((action) => {
        const Icon = ICON[action];
        return (
          <GatedButton key={action} permission={PERMISSION[action]} projectId={projectId}
                       type="button" disabled={busy || !!preview}
                       className={`wf-btn wf-btn-sm${action === "rerun" ? "" : " dw-stop"}`}
                       data-testid={`dw-bulk-${action}`} onClick={() => void ask(action)}
                       title={`${BULK_VERB[action]} the selected runs: shows how many first`}>
            <Icon size={13} weight="bold" aria-hidden /> {BULK_VERB[action]}…
          </GatedButton>
        );
      })}
      {preview ? (
        <div className="rb-confirm" role="group" aria-label="Confirm" data-testid="dw-bulk-confirm"
             data-action={preview.action} data-count={preview.count}>
          <p data-testid="dw-bulk-sentence">{previewSentence(preview)}</p>
          {preview.refused.length ? (
            <ul className="rb-refused detail" data-testid="dw-bulk-refused">
              {preview.refused.slice(0, 5).map((r) => <li key={r.id}><code>{r.id}</code> {r.reason}</li>)}
            </ul>
          ) : null}
          {preview.action !== "rerun" && preview.count ? (
            <input value={reason} onChange={(e) => setReason(e.target.value)} className="rb-reason"
                   data-testid="dw-bulk-reason"
                   placeholder={preview.action === "purge" ? "Why (kept in the audit log)" : "Why (optional)"}
                   aria-label="Reason" />
          ) : null}
          <span className="rb-confirm-actions">
            {preview.count ? (
              <GatedButton permission={PERMISSION[preview.action]} projectId={projectId}
                           type="button" disabled={busy || needsReason}
                           className={`wf-btn wf-btn-sm${preview.action === "rerun" ? " wf-btn-primary" : " dw-stop"}`}
                           data-testid="dw-bulk-go" onClick={() => void confirm()}
                           title={needsReason ? "Say why first" : undefined}>
                <Check size={13} weight="bold" aria-hidden />
                {busy ? "Working…" : `${BULK_VERB[preview.action]} ${preview.count}`}
              </GatedButton>
            ) : null}
            <button type="button" className="wf-btn wf-btn-ghost wf-btn-sm" data-testid="dw-bulk-back"
                    onClick={() => setPreview(null)} disabled={busy}>
              <X size={13} weight="bold" aria-hidden /> Cancel
            </button>
          </span>
        </div>
      ) : null}
      {notice ? <span className="detail rb-notice" role="status" data-testid="dw-bulk-notice">{notice}</span> : null}
    </div>
  );
}
