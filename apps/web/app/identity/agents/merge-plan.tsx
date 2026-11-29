"use client";

/**
 * ONE AGENT PER ROLE (BOSSAPP-1538): the merge boot proposed, never applied by itself. Each
 * project's copy of a default role can become the org's one identity for that role. An Owner
 * reviews the plan — which roles, how many copies, EVERY narrowing (abilities, "Starts others",
 * depth, children, the external limit), what waits or is kept apart and why — confirms it in a
 * second step, and the confirm names exactly what was shown: each role by the digest of its plan
 * entry. If the plan changed since (a run started, another canonical), the API merges nothing and
 * answers the fresh plan (409 plan_changed), which this panel then shows for another review.
 */
import React, { useState } from "react";
import { ArrowsMerge, CaretDown, CaretRight, Check, UsersThree, X } from "@phosphor-icons/react";

import { useGuardedCall } from "../../../components/identity/identity-provider";
import { Pill } from "../../../components/identity/kit";
import { IdentityError, idPost } from "../../../lib/identity/api";
import { permissionName } from "../../../lib/identity/words";
import type { Permission } from "../../../lib/identity/permissions.gen";
import type { AgentMergePlan, MergeNarrowing } from "../../../lib/identity/types";
import { showToast } from "../../client-forms";

const TONE = { ready: "ok", deferred: "warn", excluded: "mute" } as const;
const WORD = { ready: "ready", deferred: "waits", excluded: "kept apart" } as const;
export const OWNER_ONLY = "Only an Owner can merge agents";

/** What a merge result says, in words. */
export function mergeOutcome(report: { merged: Record<string, string[]> }): string {
  const copies = Object.values(report.merged).reduce((n, v) => n + v.length, 0);
  const roles = Object.keys(report.merged).length;
  return `${copies} ${copies === 1 ? "copy" : "copies"} merged into ${roles} ${roles === 1 ? "agent" : "agents"}`;
}

function value(v: boolean | number): string {
  return typeof v === "boolean" ? (v ? "yes" : "no") : String(v);
}

/** One narrowing in words: "Starts others: yes → no", "Read tickets, Read docs", "Children: qa". */
export function narrowingWords(n: MergeNarrowing): string {
  if (n.kind === "rule") return `${n.label}: ${value(n.from)} → ${value(n.to)}`;
  if (n.kind === "abilities") {
    return n.removed.slice(0, 3).map((k) => permissionName(k as Permission)).join(", ") + (n.removed.length > 3 ? `, +${n.removed.length - 3}` : "");
  }
  if (n.kind === "children") return `Starts no longer: ${n.removed.join(", ")}`;
  return "External limit narrows";
}

/** The confirm body: each ready role shown, by the digest of what was shown. */
export function confirmBody(plan: AgentMergePlan): { roles: Record<string, string> } {
  return { roles: Object.fromEntries(plan.roles.filter((r) => r.status === "ready").map((r) => [r.role_key, r.digest])) };
}

export function MergePlan({ plan: initial, onMerged }: { plan: AgentMergePlan; onMerged?: () => void }) {
  const [plan, setPlan] = useState(initial);
  const [open, setOpen] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const guarded = useGuardedCall();
  if (plan.off || !plan.roles.length) return null;
  const merge = async () => {
    setBusy(true); setError(null);
    try {
      const report = await guarded("One agent per role: copies merge into it.",
        () => idPost<{ merged: Record<string, string[]> }>("/v1/identity/agent-merge", confirmBody(plan)));
      showToast("success", mergeOutcome(report));
      setConfirming(false);
      if (onMerged) onMerged(); else window.location.reload();
    } catch (e) {
      if (e instanceof IdentityError && e.code === "plan_changed" && e.body && typeof e.body.plan === "object") {
        setPlan(e.body.plan as AgentMergePlan);
        setOpen(true); setConfirming(false);
        setError("The plan changed since you looked. Review it again.");
      } else {
        setError(e instanceof IdentityError && e.code === "owner_only" ? OWNER_ONLY : "The merge did not happen. Try again.");
      }
    } finally { setBusy(false); }
  };
  return (
    <section className="idn-card" aria-labelledby="idn-merge-h" data-testid="merge-plan">
      <div className="idn-card-h">
        <h2 id="idn-merge-h"><ArrowsMerge size={16} aria-hidden /> One agent per role</h2>
        <span className="idn-sub">{plan.ready_copies ? `${plan.ready_copies} copies, ${plan.ready_roles} roles`
          : `${plan.roles.length} ${plan.roles.length === 1 ? "role waits or is" : "roles wait or are"} kept apart`}</span>
        <span className="idn-spacer" />
        <button type="button" className="idn-btn sm ghost" aria-expanded={open} onClick={() => setOpen(!open)} data-testid="merge-review">
          {open ? <CaretDown size={14} aria-hidden /> : <CaretRight size={14} aria-hidden />} Review
        </button>
        {plan.ready_copies && !confirming ? (
          <button type="button" className="idn-btn primary sm" disabled={!plan.can_merge || busy}
            title={plan.can_merge ? "Review, then confirm" : OWNER_ONLY}
            onClick={() => { setConfirming(true); setOpen(true); }} data-testid="merge-start">
            <UsersThree size={14} aria-hidden /> Merge {plan.ready_copies} copies
          </button>
        ) : null}
      </div>
      <p className="idn-fine-l" data-copy="prose">
        Every project got its own copy of each default agent. Merged, each role is one agent that works in all of them.
      </p>
      {!plan.can_merge && plan.ready_copies ? <p className="idn-dim idn-small" data-testid="merge-owner-only">{OWNER_ONLY}</p> : null}
      {confirming ? (
        <div className="idn-note idn-row" role="group" aria-label="Confirm the merge" data-testid="merge-confirm-step">
          <span data-copy="prose">Merge {plan.ready_copies} copies into {plan.ready_roles} agents, with the limits below?</span>
          <span className="idn-spacer" />
          <button type="button" className="idn-btn sm ghost" onClick={() => setConfirming(false)} disabled={busy} data-testid="merge-cancel">
            <X size={14} aria-hidden /> Cancel
          </button>
          <button type="button" className="idn-btn primary sm" onClick={merge} disabled={busy} data-testid="merge-confirm">
            <Check size={14} aria-hidden /> Confirm merge
          </button>
        </div>
      ) : null}
      {error ? <p className="idn-warn" role="alert" data-testid="merge-error">{error}</p> : null}
      {open ? (
        <div className="idn-scroll">
          <table className="idn-t" data-testid="merge-roles">
            <thead><tr><th>Role</th><th>Copies</th><th>Narrows</th><th>State</th></tr></thead>
            <tbody>
              {plan.roles.map((r) => (
                <tr key={r.role_key} data-status={r.status} data-testid={`merge-role-${r.role_key}`}>
                  <td><b data-copy="data">{r.name ?? r.role_key}</b>{r.kept ? <small className="idn-block idn-dim">{r.kept} kept apart</small> : null}</td>
                  <td>{r.copies}</td>
                  <td className="idn-dim" data-copy="data">
                    {(r.narrowing ?? []).length
                      ? (r.narrowing ?? []).map((n, i) => <span key={i} className="idn-block" data-testid="merge-narrowing">{narrowingWords(n)}</span>)
                      : "nothing"}
                  </td>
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
