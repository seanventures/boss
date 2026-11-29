"use client";

/**
 * Govern › Limits › Workflow concurrency limits (BOSSAPP-1521).
 * Lists every configured workflow and step concurrency limit for the active project
 * with live active and queued counts from GET /v1/workflows/concurrency-limits.
 */
import React, { useEffect, useState } from "react";

export type WorkflowConcurrencyKeyStat = {
  key: string;
  active: number;
  queued: number;
  limit: number;
};

export type WorkflowConcurrencyLimitRow = {
  scope_kind: "workflow" | "step";
  workflow_definition_id: string | null;
  workflow_key: string;
  workflow_name: string;
  step_id: string | null;
  scope_key: string;
  limit: number;
  key_expression: string | null;
  active_count: number;
  queued_count: number;
  keys: WorkflowConcurrencyKeyStat[];
};

export type WorkflowConcurrencyLimitsResponse = {
  project_id: string;
  limits: WorkflowConcurrencyLimitRow[];
  total_limits: number;
  total_active: number;
  total_queued: number;
};

export function WorkflowConcurrencyLimitsCard({ projectId }: { projectId: string }) {
  const [rows, setRows] = useState<WorkflowConcurrencyLimitRow[] | null>(null);

  useEffect(() => {
    let alive = true;
    const url = `/v1/workflows/concurrency-limits?project_id=${encodeURIComponent(projectId)}`;
    void fetch(url, { cache: "no-store" })
      .then((r) => (r.ok ? (r.json() as Promise<WorkflowConcurrencyLimitsResponse>) : null))
      .then((body) => {
        if (!alive) return;
        setRows(Array.isArray(body?.limits) ? body.limits : []);
      })
      .catch(() => {
        if (alive) setRows([]);
      });
    return () => { alive = false; };
  }, [projectId]);

  return (
    <section className="gv-card" aria-labelledby="gv-wf-conc-h" data-testid="gv-wf-concurrency">
      <h3 id="gv-wf-conc-h" className="gv-card-title">Workflow concurrency limits</h3>
      {rows === null ? (
        <span className="gv-skel gv-skel-short" aria-busy="true" />
      ) : rows.length === 0 ? (
        <span className="gv-muted" data-testid="gv-wf-conc-empty">No workflow concurrency limits</span>
      ) : (
        <ul className="gv-proj-rows" data-testid="gv-wf-conc-list">
          {rows.map((row) => (
            <li key={row.scope_key} className="gv-limit-row" data-testid={`gv-wf-conc-${row.scope_key}`}>
              <span className="gv-limit-label" data-user-text>
                {row.step_id ? `${row.workflow_name} / ${row.step_id}` : row.workflow_name}
              </span>
              <span className="gv-muted" data-user-text>
                {row.key_expression ? `Key: ${row.key_expression}` : "Workflow scope"}
              </span>
              <span className="gv-limit-hint" data-testid={`gv-wf-conc-usage-${row.scope_key}`}>
                {`${row.active_count}/${row.limit} running`}
                {row.queued_count > 0 ? `, ${row.queued_count} queued` : ""}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
