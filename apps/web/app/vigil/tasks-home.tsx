"use client";

/**
 * TASKS (wireframe screens 2-5; DESIGN §9): Operation Vigil's scheduled health and anomaly reviews.
 *
 *   Tasks   [Tasks] [Regions 214] [Health models] [Signals] [Settings]              [+ New task]
 *
 * `view=` names the tab (tasks, regions, models, signals, settings); `new=1` opens the New task
 * flow; `run=<id>` a run's view. Regions, Health models and Settings read the org's catalogue and
 * settings (/v1/vigil); tasks, signal sets and runs are the Operations project's.
 */
import { StartFromDashboardButton } from "./start-dashboard";
import { GettingStartedButton } from "./getting-started";
import { ClockCountdown, Plus } from "@phosphor-icons/react";

import { AreaHead, useUrlState, writeUrl, type HeadTab } from "../infra/kit";
import { Btn } from "./kit";
import { RegionsTab, useCatalogue } from "./regions";
import { HealthModelsTab } from "./health-models";
import { SettingsTab } from "./settings";
import { TasksTab } from "./tasks-list";
import { SignalsTab } from "./signals";
import { NewTask } from "./new-task";
import { RunView } from "./run-view";
import "../infra/infra.css";
import "./vigil.css";

export type TasksView = "tasks" | "regions" | "models" | "signals" | "settings";
const VIEWS: TasksView[] = ["tasks", "regions", "models", "signals", "settings"];
export type TasksUrl = { view: TasksView; creating: boolean; run: string | null; task: string | null; wfr: string | null;
  /** Start from a dashboard (P1): New task prefilled with the imported signal set, its source and the noise profile. */
  from: string | null; set: string | null; also: string | null; source: string | null; noise: string | null };

export function readTasksUrl(search: string): TasksUrl {
  const q = new URLSearchParams(search);
  const v = (q.get("view") ?? "tasks") as TasksView;
  return { view: VIEWS.includes(v) ? v : "tasks", creating: q.get("new") === "1", run: q.get("run"), task: q.get("task"), wfr: q.get("wfr"),
           from: q.get("from"), set: q.get("set"), also: q.get("also"), source: q.get("source"), noise: q.get("noise") };
}

export function TasksHome({ projectId, actor }: { projectId: string; actor: string }) {
  const [url, reread] = useUrlState(readTasksUrl);
  const { regions } = useCatalogue();
  const go = (patch: Record<string, string | null>) => { writeUrl(patch, "push"); reread(); };
  const regionCount = regions.data?.regions.length;
  const tabs: HeadTab[] = [
    { key: "tasks", label: "Tasks", tip: "Scheduled and on-demand reviews: schedule, scope, last grade, next run" },
    { key: "regions", label: "Regions", tip: "The org's region catalogue: groups, tiers, traffic, status", count: regionCount || undefined },
    { key: "models", label: "Health models", tip: "The standard health model and health skills" },
    { key: "signals", label: "Signals", tip: "Signal sets imported from Grafana dashboards" },
    { key: "settings", label: "Settings", tip: "Detection tuning, models for validation and root cause, retention, parallel runs" },
  ];
  if (url.creating) {
    return (
      <div className="inf vg" data-testid="vg-tasks">
        <NewTask projectId={projectId} actor={actor} onClose={() => go({ new: null, from: null, set: null, also: null, source: null, noise: null })}
                 prefill={url.from === "dashboard" ? { setId: url.set, sourceId: url.source, noise: url.noise,
                                                       alsoSetIds: (url.also ?? "").split(",").filter(Boolean) } : null}
                 onCreated={(taskId) => go({ new: null, from: null, set: null, also: null, source: null, noise: null, view: null, task: taskId })} />
      </div>
    );
  }
  if (url.run || url.wfr) {
    return (
      <div className="inf vg" data-testid="vg-tasks">
        <RunView runId={url.run} workflowRunId={url.wfr} taskId={url.task} projectId={projectId}
                 onBack={() => go({ run: null, wfr: null })} />
      </div>
    );
  }
  return (
    <div className="inf vg" data-testid="vg-tasks">
      <div className="vg-page-h">
        <span className="vg-page-ico" aria-hidden><ClockCountdown size={22} weight="bold" /></span>
        <div className="vg-page-t">
          <h1>Tasks</h1>
          <span>Scheduled health and anomaly reviews across your regions, at zero model cost until root cause</span>
        </div>
        <div className="vg-acts">
          <GettingStartedButton />
          <StartFromDashboardButton />
          <Btn icon={Plus} primary permission="workflow:create" testId="vg-new-task"
               title="Start from a Grafana dashboard you already watch" onClick={() => go({ new: "1" })}>New task</Btn>
        </div>
      </div>
      <AreaHead area="vg" title="Tasks" tabs={tabs} active={url.view}
                onTab={(k) => go({ view: k === "tasks" ? null : k, run: null, task: null })} />
      {url.view === "tasks" ? <TasksTab projectId={projectId} selected={url.task} onRun={(id, wfr) => go({ run: id, wfr: wfr ?? null })}
                                        onNew={() => go({ new: "1" })} onSelect={(id) => go({ task: id })} /> : null}
      {url.view === "regions" ? <RegionsTab /> : null}
      {url.view === "models" ? <HealthModelsTab projectId={projectId} /> : null}
      {url.view === "signals" ? <SignalsTab projectId={projectId} onNew={() => go({ new: "1" })} /> : null}
      {url.view === "settings" ? <SettingsTab projectId={projectId} /> : null}
    </div>
  );
}
