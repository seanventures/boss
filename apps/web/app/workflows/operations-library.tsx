"use client";

/**
 * OPERATIONS IN THE LIBRARY (BOSSAPP-1689). Operation Vigil's workflows (the Health & Anomaly
 * Report every Vigil task runs, and the demo-fleet load) are installed only in the org's
 * Operations project, an internal project no picker lists, so no Library a person could open
 * showed them. This section lists them in every project's Library, for people who can read that
 * project (the projects summary returns it to them only: GET /v1/projects/summary
 * `internal_items`, project:read). Open takes them to the Operations project's own Workflows,
 * with the normal step view, versions and runs; what they can change there is what their role on
 * that project allows (workflow manage), so it is read-only for everyone else.
 */
import React, { useEffect, useState } from "react";
import { Buildings, FlowArrow, Plugs } from "@phosphor-icons/react";

import { consoleHref } from "../console-href";
import { fetchLibrary } from "../../lib/workflow-api";
import type { WorkflowSummary } from "../../lib/workflow-editor-types";
import { useInternalProjects } from "../../lib/project-experience";

/** Links into the Operations project's Workflows: one workflow (its steps and versions), or its runs. */
export function operationsWorkflowHref(projectId: string, key: string | null): string {
  return consoleHref({ area: "delivery_workflows", project_id: projectId, tab: key ? "library" : "runs",
                       wf: key ?? undefined, wfr: undefined, view: undefined, step: undefined });
}

export function OperationsLibrary({ projectId }: { projectId: string }) {
  const internal = useInternalProjects();
  const ops = internal[0] ?? null;
  const [items, setItems] = useState<WorkflowSummary[] | null>(null);
  const [failed, setFailed] = useState("");
  useEffect(() => {
    if (!ops || ops.id === projectId) return;
    let live = true;
    // Only Vigil's own (vigil_*): the Operations project is seeded like any project, so its
    // Library also holds the standards every project has, which this section is not about.
    fetchLibrary(ops.id).then((got) => { if (live) { setItems(got.filter((w) => w.workflow_key.startsWith("vigil_"))); setFailed(""); } })
      .catch((e) => { if (live) setFailed(e instanceof Error ? e.message : String(e)); });
    return () => { live = false; };
  }, [ops?.id, projectId]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!ops) return null;
  if (ops.id === projectId) {
    return (
      <p className="dw-notice" data-testid="dw-ops-here">
        <Buildings size={14} aria-hidden /> <b>Operations</b>: the workflows Operation Vigil runs for every task and the demo load.
        You can change them only with permission to manage workflows here.</p>
    );
  }
  return (
    <section className="dw-ops-library" data-testid="dw-ops-library" aria-label="Operations workflows"
             style={{ border: "1px solid var(--line, #ddd)", borderRadius: 8, padding: "10px 12px", margin: "0 0 12px" }}>
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
        <Buildings size={16} aria-hidden />
        <b>Operations</b>
        <span className="muted" style={{ fontSize: 12.5 }}>Vigil's workflows, in the org's Operations project: each Vigil task runs one of these.</span>
        <span style={{ flex: 1 }} />
        <a className="button secondary" data-testid="dw-ops-connections" href={consoleHref({ area: "skills", project_id: ops.id, section: "mcp",
             mcp: undefined, tab: undefined, view: undefined, wf: undefined, wfr: undefined, step: undefined })}
           title="The Operations project's MCP servers: sign in to Atlassian, Grafana and the rest">
          <Plugs size={14} aria-hidden /> Connections (MCP)</a>
        <a className="button secondary" data-testid="dw-ops-runs" href={operationsWorkflowHref(ops.id, null)}>
          <FlowArrow size={14} aria-hidden /> Runs</a>
      </div>
      {failed ? <p className="dw-notice" role="alert">Couldn't read the Operations workflows: {failed}</p> : null}
      {items === null && !failed ? <p className="muted" style={{ fontSize: 12.5 }}>Reading…</p> : null}
      {items?.length ? (
        <ul style={{ listStyle: "none", padding: 0, margin: "8px 0 0", display: "grid", gap: 6 }}>
          {items.map((w) => (
            <li key={w.workflow_key} data-testid={`dw-ops-wf-${w.workflow_key}`}
                style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
              <a className="text-link" href={operationsWorkflowHref(ops.id, w.workflow_key)}><b>{w.name}</b></a>
              <span className="muted" style={{ fontSize: 12.5 }}>
                {w.version ? `v${w.version} · ` : ""}{w.step_count} step{w.step_count === 1 ? "" : "s"} · {w.run_count} run{w.run_count === 1 ? "" : "s"}
                {w.last_run ? ` · last ${w.last_run.status}` : ""}</span>
            </li>
          ))}
        </ul>
      ) : items && !items.length ? <p className="muted" style={{ fontSize: 12.5 }}>No workflow installed there yet: Vigil installs them with its first task or demo load.</p> : null}
    </section>
  );
}
