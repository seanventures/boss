"use client";

/**
 * ONE AGENT PER ROLE (BOSSAPP-1538): the merge boot proposed, never applied by itself. Each
 * project's copy of a default role can become the org's one identity for that role; an Owner
 * reviews the plan (which roles, how many copies, what the ceiling loses, what is deferred or
 * excluded and why) and confirms it. POST /v1/identity/agent-merge recomputes it under lock.
 */
import React, { useState } from "react";
import { ArrowsMerge, CaretDown, CaretRight, UsersThree } from "@phosphor-icons/react";

import { CanButton, useGuardedCall } from "../../../components/identity/identity-provider";
import { Pill } from "../../../components/identity/kit";
import { IdentityError, idPost } from "../../../lib/identity/api";
import { permissionName } from "../../../lib/identity/words";
import type { Permission } from "../../../lib/identity/permissions.gen";
import type { AgentMergePlan } from "../../../lib/identity/types";
import { showToast } from "../../client-forms";

const TONE = { ready: "ok", deferred: "warn", excluded: "mute" } as const;
const WORD = { ready: "ready", deferred: "waits", excluded: "kept apart" } as const;

/** What a merge result says, in words. */
export function mergeOutcome(report: { merged: Record<string, string[]>; deferred: Record<string, string> }): string {
  const copies = Object.values(report.merged).reduce((n, v) => n + v.length, 0);
  const roles = Object.keys(report.merged).length;
  const waiting = Object.keys(report.deferred).length;
  return `${copies} ${copies === 1 ? "copy" : "copies"} merged into ${roles} ${roles === 1 ? "agent" : "agents"}`
    + (waiting ? `; ${waiting} ${waiting === 1 ? "role waits" : "roles wait"} for a run` : "");
}

export function MergePlan({ plan, onMerged }: { plan: AgentMergePlan; onMerged?: () => void }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const guarded = useGuardedCall();
  if (plan.off || !plan.roles.length) return null;
  const merge = async () => {
    setBusy(true); setError(null);
    try {
      const report = await guarded("One agent per role: copies merge into it.",
        () => idPost<{ merged: Record<string, string[]>; deferred: Record<string, string> }>("/v1/identity/agent-merge", {}));
      showToast("success", mergeOutcome(report));
      if (onMerged) onMerged(); else window.location.reload();
    } catch (e) {
      setError(e instanceof IdentityError && e.code === "owner_only" ? "Only an Owner can merge agents" : "The merge did not happen. Try again.");
    } finally { setBusy(false); }
  };
  return (
    <section className="idn-card" aria-labelledby="idn-merge-h" data-testid="merge-plan">
      <div className="idn-card-h">
        <h2 id="idn-merge-h"><ArrowsMerge size={16} aria-hidden /> One agent per role</h2>
        <span className="idn-sub">{plan.ready_copies} copies, {plan.ready_roles} roles</span>
        <span className="idn-spacer" />
        <button type="button" className="idn-btn sm ghost" aria-expanded={open} onClick={() => setOpen(!open)} data-testid="merge-review">
          {open ? <CaretDown size={14} aria-hidden /> : <CaretRight size={14} aria-hidden />} Review
        </button>
        {plan.ready_copies ? (
          <CanButton permission="agent_passport:manage" className="idn-btn primary sm" onClick={merge} disabled={busy}
            tip="An Owner confirms; each role keeps the preset's limit" data-testid="merge-confirm">
            <UsersThree size={14} aria-hidden /> Merge {plan.ready_copies} copies
          </CanButton>
        ) : null}
      </div>
      <p className="idn-fine-l" data-copy="prose">
        Every project got its own copy of each default agent. Merged, each role is one agent that works in all of them.
      </p>
      {error ? <p className="idn-warn" role="alert">{error}</p> : null}
      {open ? (
        <div className="idn-scroll">
          <table className="idn-t" data-testid="merge-roles">
            <thead><tr><th>Role</th><th>Copies</th><th>Limit loses</th><th>State</th></tr></thead>
            <tbody>
              {plan.roles.map((r) => (
                <tr key={r.role_key} data-status={r.status}>
                  <td><b data-copy="data">{r.name ?? r.role_key}</b>{r.kept ? <small className="idn-block idn-dim">{r.kept} kept apart</small> : null}</td>
                  <td>{r.copies}</td>
                  <td className="idn-dim" data-copy="data">{r.removed.length ? r.removed.slice(0, 3).map((k) => permissionName(k as Permission)).join(", ") + (r.removed.length > 3 ? ", …" : "") : "nothing"}</td>
                  <td><Pill tone={TONE[r.status]} tip={r.reason ?? undefined}>{WORD[r.status]}</Pill></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </section>
  );
}
