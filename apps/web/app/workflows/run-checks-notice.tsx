"use client";

/**
 * THE RUN PAGE SAYS WHEN ITS CHECKS NEVER JUDGED THE FILE (BOSSAPP-1593, gaps 5 and 6).
 *
 * "Checker settings broken: .boss/validators.yaml does not parse (line 3, column 9). Fix …" or
 * "Not validated here: its program is not installed here." — from the build step's output
 * (lib/checks-notice). Before, a broken validators.yaml was only logged and a checker that could
 * not run went to the merge without a word. Nothing to say → nothing drawn.
 */
import React from "react";
import { WarningCircle } from "@phosphor-icons/react";

import { checksNoticeOf } from "../../lib/checks-notice";

const NEXT: Record<string, string> = {
  config_error: "The run stopped before the merge. Fix the file on the default branch; boss check-onboarding checks it.",
  unvalidated: "The file was not judged here. Whoever approves the merge and the deploys decides knowing it.",
  error: "The file was not judged. Whoever approves the merge and the deploys decides knowing it.",
  unavailable: "Open the run's steps before approving.",
};

export function RunChecksNotice({ steps }: { steps: ReadonlyArray<{ output?: unknown; completed_at?: string | null }> | null | undefined }) {
  const n = checksNoticeOf(steps);
  if (!n) return null;
  return (
    <div className="dw-blocked dw-stopped" role="status" data-testid="dw-run-checks-notice" data-state={n.state}>
      <p>
        <WarningCircle size={14} weight="bold" aria-hidden /> <strong>{n.words}</strong>
        {n.reason ? <span data-copy="data">: {n.reason.replace(/^couldn't validate here:\s*/i, "")}</span> : null}
      </p>
      <p className="detail">{NEXT[n.state]}</p>
    </div>
  );
}
