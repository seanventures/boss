"use client";

/**
 * TASKS LIST (wireframe screen 2).
 *
 *   Task                                   Regions           Schedule        Last run                  Next run  Outputs   Cost/mo
 *   Checkout weekly health & anomaly       Big-6, Frontier   Mondays 07:00   Watch 84 · 3 problems     Dec 15    HTML …    $6.40  [Run now]
 *
 * Every task's runs are in the run index (/v1/vigil/runs); the newest one gives the row its last
 * grade and verdict, and opens the run view.
 */
import React from "react";
import { ArrowRight, Plus } from "@phosphor-icons/react";

import { Empty, Skeleton } from "../infra/kit";
import { keptText, periodText, runsUrl, type VigilRun } from "../../lib/vigil";
import { Btn, ReadError, useVigilRead } from "./kit";
import { RunState, countsText } from "./health-home";

export function TasksTab({ onRun, onNew }: {
  projectId: string; selected: string | null; onRun: (runId: string) => void; onNew: () => void; onSelect: (taskId: string) => void;
}) {
  const runs = useVigilRead<{ runs: VigilRun[] }>(runsUrl({ limit: 200 }), 15_000);
  const all = runs.data?.runs ?? [];
  const byTask = new Map<string, VigilRun[]>();
  for (const r of all) byTask.set(r.task_id, [...(byTask.get(r.task_id) ?? []), r]);
  if (runs.loading) return <Skeleton testId="vg-tasks-loading" />;
  return (
    <div className="vg-col" data-testid="vg-tasks-list">
      <ReadError error={runs.error} onRetry={runs.refresh} what="Tasks" />
      {!byTask.size ? (
        <Empty testId="vg-tasks-empty">
          <div className="vg-col" style={{ alignItems: "flex-start" }}>
            <b>No tasks yet.</b>
            <span>A task reviews your regions on a schedule: it rates health, finds anomalies with statistics, has a second
              agent confirm them, and sends the report where you choose.</span>
            <Btn icon={Plus} primary permission="workflow:create" testId="vg-tasks-empty-new" onClick={onNew}>New task</Btn>
          </div>
        </Empty>
      ) : (
        <section className="vg-card">
          <div className="vg-table-wrap">
            <table className="vg-table">
              <thead><tr><th>Task</th><th>Last run</th><th>Found</th><th>Runs</th><th>Data</th><th /></tr></thead>
              <tbody>
                {[...byTask.entries()].map(([task, rs]) => {
                  const last = rs[0];
                  return (
                    <tr key={task} data-testid={`vg-task-${task}`} data-clickable="true" onClick={() => onRun(last.run_id)}>
                      <td><div className="vg-t vg-mono">{task}</div></td>
                      <td><RunState run={last} /><div className="vg-s">{periodText(last.period_start, last.period_end)} · v{last.version}</div></td>
                      <td className="vg-s">{countsText(last.counts)}</td>
                      <td className="vg-mono">{rs.length}</td>
                      <td className="vg-s">{keptText(last)}</td>
                      <td onClick={(e) => e.stopPropagation()}>
                        <Btn icon={ArrowRight} testId={`vg-task-open-${task}`} onClick={() => onRun(last.run_id)}>Open run</Btn>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </div>
  );
}
