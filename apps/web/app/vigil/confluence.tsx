"use client";

/**
 * CONFLUENCE APPROVAL VIEW (DESIGN §8; S4 GET /v1/vigil/runs/{run}/confluence/{consent}).
 *
 *   Update "Checkout weekly health" in space OPS · report v2 · Pending
 *   [ − the page as Confluence has it now / + the run's report ]           [Approve] [Reject]
 *
 * The decision and the consent hold a reference only: the diff is rendered now, from the run's
 * stored report against the page as it is. Once retention deleted the run, it says so (and the
 * publish cannot go ahead with nothing to publish). Approving needs the decision id, which the
 * approval card passes; opened without one, the view shows the change and points to Approvals.
 */
import React, { useState } from "react";
import { ArrowLeft, Check, X } from "@phosphor-icons/react";

import { Skeleton } from "../infra/kit";
import { confluenceViewUrl, type PublishView } from "../../lib/vigil";
import { Btn, Card, Pill, ReadError, useHere, useVigilRead } from "./kit";
import { vgWrite } from "./write";

const STATUS: Record<string, { word: string; tone: "warn" | "ok" | "bad" | "mut" }> = {
  pending: { word: "Waiting for approval", tone: "warn" }, approved: { word: "Approved", tone: "ok" },
  applied: { word: "Published", tone: "ok" }, rejected: { word: "Rejected", tone: "bad" }, expired: { word: "Expired", tone: "mut" },
};

/** The unified diff as lines, each marked added, removed, a hunk header or context. */
export function diffLines(diff: string): { kind: "add" | "del" | "hunk" | "ctx"; text: string }[] {
  return diff.split("\n").filter((l) => !l.startsWith("+++") && !l.startsWith("---")).map((l) => ({
    kind: l.startsWith("@@") ? "hunk" : l.startsWith("+") ? "add" : l.startsWith("-") ? "del" : "ctx", text: l,
  }));
}

export function PublishReview({ runId, consentId, decisionId, actor, onBack }: {
  runId: string; consentId: string; decisionId: string | null; actor: string; onBack: () => void;
}) {
  const here = useHere();
  const view = useVigilRead<{ publish: PublishView }>(confluenceViewUrl(runId, consentId), 60_000);
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const p = view.data?.publish ?? null;
  const decide = async (verdict: "approve" | "reject") => {
    if (!decisionId) return;
    setBusy(verdict);
    await vgWrite(`/v1/decisions/${encodeURIComponent(decisionId)}/${verdict}`,
                  { actor, note: verdict === "approve" ? "Approved from the Vigil publish view." : "Rejected from the Vigil publish view." },
                  verdict === "approve" ? "Approve the publish" : "Reject the publish", "POST",
                  { done: verdict === "approve" ? "Approved: the page is published" : "Rejected: nothing is published" });
    setBusy(null);
    view.refresh();
  };
  if (view.loading) return <Skeleton testId="vg-publish-loading" />;
  if (!p) {
    return (
      <div className="vg-col" data-testid="vg-publish">
        <span><Btn icon={ArrowLeft} onClick={onBack} testId="vg-publish-back">Report</Btn></span>
        <ReadError error={view.errorStatus === 404 ? "This publish is not there, or the run is not one you can see." : view.error ?? "not found"}
                   onRetry={view.refresh} what="The Confluence change" />
      </div>
    );
  }
  const st = STATUS[p.status] ?? { word: p.status, tone: "mut" as const };
  const lines = p.diff ? diffLines(p.diff) : [];
  const added = lines.filter((l) => l.kind === "add").length;
  const removed = lines.filter((l) => l.kind === "del").length;
  const pending = p.status === "pending";
  return (
    <div className="vg-col" data-testid="vg-publish">
      <div className="vg-head">
        <Btn icon={ArrowLeft} onClick={onBack} testId="vg-publish-back" title="Back to the report">Report</Btn>
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>{p.op === "update" ? "Update" : "Create"} “{p.title}” in {p.space}</h2>
        <Pill tone={st.tone} testId="vg-publish-status">{st.word}</Pill>
        {p.report_version ? <span className="vg-sub">report v{p.report_version}</span> : null}
        <span className="vg-spacer" />
        {pending && decisionId && p.report === "available" ? (
          <span className="vg-acts">
            <Btn icon={X} busy={busy === "reject"} disabled={busy !== null} onClick={() => decide("reject")} testId="vg-publish-reject"
                 title="Nothing is published; the report stays in BOSS">Reject</Btn>
            <Btn icon={Check} primary busy={busy === "approve"} disabled={busy !== null} onClick={() => decide("approve")} testId="vg-publish-approve"
                 title="Writes this change to the Confluence page">Approve</Btn>
          </span>
        ) : pending && !decisionId ? (
          <a className="button secondary vg-sm" href={here({ area: "approvals", view: null, run: null, publish: null })}
             data-testid="vg-publish-to-approvals">Answer in Approvals</a>
        ) : null}
      </div>
      {p.report === "report_expired" ? (
        <p className="vg-err" role="alert" data-testid="vg-publish-expired">
          This run's report was deleted by retention, so there is nothing to publish. Reject this one; the next run proposes a fresh change.</p>
      ) : p.report === "unreadable" ? (
        <p className="vg-err" role="alert" data-testid="vg-publish-unreadable">The run's report could not be read{p.detail ? `: ${p.detail}` : ""}.</p>
      ) : null}
      {p.page_unreadable ? <p className="vg-note">The page as Confluence has it now could not be read, so the change is shown against an empty page.</p> : null}
      {p.report === "available" ? (
        <Card title="The change" sub={`${added} line${added === 1 ? "" : "s"} added · ${removed} removed · the page now against the run's report`}
              testId="vg-publish-diff">
          {lines.length ? (
            <pre className="vg-code vg-diff" data-testid="vg-publish-lines">
              {lines.map((l, i) => <span key={i} className={`vg-d-${l.kind}`}>{l.text || " "}{"\n"}</span>)}
            </pre>
          ) : <p className="vg-note">The page already says exactly this.</p>}
        </Card>
      ) : null}
    </div>
  );
}
