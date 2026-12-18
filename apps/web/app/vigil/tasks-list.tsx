"use client";

/**
 * TASKS LIST (wireframe screen 2) and one task.
 *
 *   Task                                 Regions            Schedule        Last run                   Next run   Outputs        Budget
 *   Checkout weekly health & anomaly     Highest traffic, Newest regions    Mondays 07:00   Watch 84 · 3 problems      Dec 15     HTML Confluence  $6   [Run now]
 *
 * Tasks are S4's (GET /v1/vigil/tasks): each owns a workflow schedule in the org's Operations
 * project. A row's last grade is its last report's (GET /v1/vigil/reports/{run}/json). One task
 * (`task=`) shows its runs, its versions (restorable) and the run controls: Run now, Rerun a
 * period (idempotent: one run per period and definition version), Dry run, Pause / Resume.
 */
import React, { useState } from "react";
import { Archive, ArrowLeft, ArrowCounterClockwise, ArrowRight, Flask, FloppyDisk, FlowArrow, Pause, PencilSimple, Play, Plus, Repeat, ShieldCheck } from "@phosphor-icons/react";

import { Empty, Skeleton } from "../infra/kit";
import {
  periodText, selectorText, shortDate, taskRunsUrl, taskUrl, taskVersionsUrl, tasksUrl, workflowParams, workflowRunParams,
  type ScheduleAuthority, type StartedRun, type TaskRun, type VigilTask,
} from "../../lib/vigil";
import { Btn, Card, Chip, GradePill, Pill, ReadError, useHere, useVigilRead } from "./kit";
import { countsText, useReport } from "./health-home";
import { actorWords } from "../../lib/actor-words";
import { useIdentity } from "../../components/identity/identity-provider";
import { vgWrite } from "./write";
import { couldNot } from "../../lib/action-result";
import { TaskConnectorAccess } from "./task-connector-access";
import { GettingStarted } from "./getting-started";
import { SampleTaskCard } from "./sample-task";
import { EditTask } from "./task-edit";
import { ConfirmSheet } from "./sources";

export function TasksTab({ selected, onRun, onNew, onSelect }: {
  projectId: string; selected: string | null; onRun: (runId: string | null, workflowRunId?: string | null) => void; onNew: () => void;
  onSelect: (taskId: string | null) => void;
}) {
  const tasks = useVigilRead<{ tasks: VigilTask[] }>(tasksUrl(), 15_000);
  const [showArchived, setShowArchived] = useState(false);
  const archived = useVigilRead<{ tasks: VigilTask[] }>(showArchived ? `${tasksUrl()}?include_archived=true` : null, 60_000);
  const all = tasks.data?.tasks ?? [];
  const gone = (archived.data?.tasks ?? []).filter((t) => t.status === "archived");
  if (tasks.loading) return <Skeleton testId="vg-tasks-loading" />;
  if (selected) return <TaskDetail taskId={selected} onBack={() => onSelect(null)} onRun={onRun} onChanged={tasks.refresh} />;
  return (
    <div className="vg-col" data-testid="vg-tasks-list">
      <ReadError error={tasks.error} onRetry={tasks.refresh} what="Tasks" />
      {!all.length ? (
        <GettingStarted onNewTask={onNew} testId="vg-start" fallback={
          <Empty testId="vg-tasks-empty">
            <div className="vg-col" style={{ alignItems: "flex-start" }}>
              <b>No tasks yet.</b>
              <span>A task reviews your regions on a schedule: it rates health, finds anomalies with statistics, has a second
                agent confirm them, and sends the report where you choose.</span>
              <Btn icon={Plus} primary permission="vigil:manage" testId="vg-tasks-empty-new" onClick={onNew}>New task</Btn>
            </div>
          </Empty>} />
      ) : (
        <section className="vg-card">
          <div className="vg-table-wrap">
            <table className="vg-table">
              <thead><tr><th>Task</th><th>Regions</th><th>Schedule</th><th>Last run</th><th>Next run</th><th>Outputs</th><th>Budget</th><th /></tr></thead>
              <tbody>{all.map((t) => <TaskRow key={t.id} task={t} onOpen={() => onSelect(t.id)} onChanged={tasks.refresh} />)}</tbody>
            </table>
          </div>
        </section>
      )}
      <div className="vg-head">
        <Chip on={showArchived} testId="vg-tasks-show-archived" onClick={() => setShowArchived(!showArchived)}>Show archived</Chip>
      </div>
      {showArchived ? (
        <section className="vg-card vg-pad" data-testid="vg-tasks-archived">
          {gone.length ? gone.map((t) => (
            <div key={t.id} className="vg-head" style={{ gap: 8 }} data-testid={`vg-archived-${t.id}`}>
              <b>{t.name}</b><Pill tone="mut">Archived</Pill><span className="vg-s">v{t.version}</span>
              <span className="vg-spacer" />
              <Btn icon={ArrowRight} testId={`vg-archived-open-${t.id}`} onClick={() => onSelect(t.id)}>Open</Btn>
            </div>
          )) : <p className="vg-note">No archived task.</p>}
        </section>
      ) : null}
      <SampleTaskCard opsProjectId={all[0]?.project_id ?? null} onUsed={(id) => { tasks.refresh(); onSelect(id); }} />
    </div>
  );
}

function TaskRow({ task, onOpen, onChanged }: { task: VigilTask; onOpen: () => void; onChanged: () => void }) {
  const full = useVigilRead<{ task: VigilTask }>(taskUrl(task.id), 120_000);
  const d = full.data?.task.definition;
  const last = task.last_run;
  const report = useReport(last && last.status === "complete" ? last.run_id : null);
  const conf = d?.outputs?.confluence;
  return (
    <tr data-testid={`vg-task-${task.id}`} data-clickable="true" onClick={onOpen}>
      <td style={{ minWidth: 180 }}>
        <div className="vg-t">{task.name}</div>
        <div className="vg-s">v{task.version}{task.status === "paused" ? " · paused" : ""}{d?.description ? ` · ${d.description.slice(0, 60)}` : ""}</div>
      </td>
      <td>{d ? selectorText(d.region_selector) : <span className="vg-s" aria-busy="true">…</span>}</td>
      <td>{task.schedule ? task.schedule.describes : "On demand"}
        {task.schedule?.last_error ? <div className="vg-s vg-err" title={task.schedule.last_error}>last firing failed</div> : null}</td>
      <td>
        {last ? (
          <>
            {report.data ? <GradePill score={report.data.fleet.score} grade={report.data.fleet.grade} />
              : report.loading && last.status === "complete" ? <span className="vg-s" title="Reading the report">grade …</span> : null}{" "}
            {last.status === "running" ? <Pill tone="info">Running</Pill> : last.status === "failed" ? <Pill tone="bad">Failed</Pill>
              : (last.counts.problems_new ?? 0) > 0 ? <Pill tone="bad">{last.counts.problems_new} new problem{last.counts.problems_new === 1 ? "" : "s"}</Pill>
              : <Pill tone="ok">All clear</Pill>}
            <div className="vg-s">{last.period_end ? `to ${shortDate(last.period_end)}` : ""} · v{last.version}</div>
          </>
        ) : <Pill tone="mut">Never run</Pill>}
      </td>
      <td className="vg-mono vg-nowrap">{task.status === "paused" ? "paused" : task.schedule?.next_run_at ? `${shortDate(task.schedule.next_run_at)} ${task.schedule.next_run_at.slice(11, 16)} UTC` : "—"}</td>
      <td><span className="vg-tags"><span className="vg-tag">HTML</span>{conf ? <span className="vg-tag" title={`space ${conf.space}`}>Confluence</span> : null}</span></td>
      <td className="vg-mono">{d?.budget_usd !== null && d?.budget_usd !== undefined ? `$${d.budget_usd}` : "—"}</td>
      <td onClick={(e) => e.stopPropagation()}><RunNow task={task} onChanged={onChanged} /></td>
    </tr>
  );
}

function RunNow({ task, onChanged }: { task: VigilTask; onChanged: () => void }) {
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    const got = await vgWrite<{ run: StartedRun }>(`${taskUrl(task.id)}/run`, {}, `Run ${task.name} now`, "POST",
                                                  { done: `${task.name}: started for the latest period` });
    setBusy(false);
    if (got.ok) onChanged();
  };
  return <Btn icon={Play} permission="vigil:manage" busy={busy} testId={`vg-run-now-${task.id}`}
              title="A new run of the current definition for the latest period" onClick={run}>Run now</Btn>;
}

/** Whether a scheduled run can start its agents: the grant it acts under (purpose, scope, who
 *  linked it, until when), or Renew authority (re-test after #549: nothing said either). */
function AuthorityLine({ taskId, a, who, onChanged }: {
  taskId: string; a: ScheduleAuthority | undefined; who: (id: string | null | undefined) => string; onChanged: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);
  const renew = async () => {
    setBusy(true);
    setRefused(null);
    const got = await vgWrite(`${taskUrl(taskId)}/schedule/authority`, {}, "Renew authority", "POST",
                              { done: "Authority renewed: scheduled runs act under your grant", ownError: true });
    setBusy(false);
    if (got.ok) onChanged();
    else setRefused(couldNot("renew the schedule's authority", got.error));
  };
  if (!a) return <span className="vg-sub">—</span>;
  return (
    <span className="vg-col" style={{ gap: 4 }} data-testid="vg-task-authority" data-state={a.state}>
      {a.state === "linked" ? (
        <span>
          <Pill tone="ok">Authority linked</Pill>{" "}
          {a.purpose ? <b>{a.purpose}</b> : <span className="vg-mono">{a.grant_id}</span>}
          {a.scope ? <span className="vg-s"> · {a.scope}</span> : null}
          {a.linked_by ? <span className="vg-s"> · linked by {who(a.linked_by)}</span> : null}
          <span className="vg-s"> · {a.expires_at ? `until ${shortDate(a.expires_at)}` : "no end date"}</span>
        </span>
      ) : (
        <span className="vg-err" role="status">{a.words}</span>
      )}
      {a.state !== "linked" ? (
        <span className="vg-note" data-testid="vg-task-grant-howto">
          To set it up: in <a className="text-link" href="/account/agents">My account › Agents for me</a>, give a standing grant
          to <b>Vigil Validator</b> and <b>Vigil Root Cause</b> for the <b>Operations</b> project, then press Renew authority.</span>
      ) : null}
      {a.state !== "linked" ? (
        <span className="vg-acts">
          <Btn icon={ShieldCheck} primary busy={busy} permission="vigil:manage" testId="vg-task-renew-authority"
               title="Link your standing grant for Vigil's agents to this schedule (audited)" onClick={renew}>Renew authority</Btn>
          <a className="text-link" href="/account/agents" data-testid="vg-task-grants">My account › Agents for me</a>
        </span>
      ) : null}
      {refused ? <span className="vg-err" role="alert" data-testid="vg-task-authority-refused">{refused}</span> : null}
    </span>
  );
}

function TaskReportSettings({ task, onSaved }: { task: VigilTask; onSaved: () => void }) {
  const original = JSON.stringify({ settings: task.definition?.settings ?? {}, outputs: task.definition?.outputs }, null, 2);
  const [draft, setDraft] = useState(original);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const save = async () => {
    let patch;
    try {
      patch = JSON.parse(draft);
      if (!patch || !patch.settings || !patch.outputs ||
          Object.keys(patch).some(k => k !== "settings" && k !== "outputs")) {
        throw new Error("Enter an object with settings and outputs.");
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Check the JSON format.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const result = await vgWrite(taskUrl(task.id), {
        definition: { ...task.definition, settings: patch.settings, outputs: patch.outputs,
          approval: patch.outputs.confluence ? { publish: "person" } : task.definition?.approval },
        expected_version: task.version,
      }, "Save report settings", "PUT", { quiet: true, ownError: true });
      if (result.ok) onSaved();
      else setError(couldNot("save report settings", result.error));
    } finally {
      setBusy(false);
    }
  };
  return <details className="vg-card">
    <summary>Advanced report settings</summary>
    <label className="vg-col">Task settings and outputs (JSON)
      <textarea rows={12} spellCheck={false} value={draft} onChange={e => setDraft(e.target.value)} />
    </label>
    {error && <p role="alert" className="vg-err">{error}</p>}
    <Btn icon={FloppyDisk} permission="vigil:manage" disabled={draft === original} busy={busy} onClick={save}>Save report settings</Btn>
  </details>;
}

function TaskDetail({ taskId, onBack, onRun, onChanged }: {
  taskId: string; onBack: () => void; onRun: (runId: string | null, workflowRunId?: string | null) => void; onChanged: () => void;
}) {
  const here = useHere();
  const task = useVigilRead<{ task: VigilTask }>(taskUrl(taskId), 15_000);
  const runs = useVigilRead<{ runs: TaskRun[] }>(taskRunsUrl(taskId), 10_000);
  const versions = useVigilRead<{ versions: { version: number; created_by: string; created_at: string | null }[] }>(taskVersionsUrl(taskId), 120_000);
  const [busy, setBusy] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [archiving, setArchiving] = useState(false);

  const [periodOpen, setPeriodOpen] = useState(false);
  const [periodStart, setPeriodStart] = useState("");
  const viewer = useIdentity().me?.principal_id ?? null;
  const who = (actor: string | null | undefined) => actorWords(actor, null, viewer);
  const t = task.data?.task;
  if (task.loading) return <Skeleton testId="vg-task-loading" />;
  if (!t) return <><ReadError error={task.error} onRetry={task.refresh} what="This task" /><Empty testId="vg-task-missing">No such task.</Empty></>;
  const d = t.definition;
  const refresh = () => { task.refresh(); runs.refresh(); versions.refresh(); onChanged(); };
  const act = async (key: string, path: string, body: Record<string, unknown>, label: string, done: string) => {
    setBusy(key);
    const got = await vgWrite(path, body, label, "POST", { done });
    setBusy(null);
    if (got.ok) { setPeriodOpen(false); refresh(); }
  };
  const rerun = async () => {
    const from = periodStart;
    if (!from) return;
    const start = new Date(`${from.trim()}T00:00:00Z`);
    if (Number.isNaN(start.getTime())) return;
    const days = d?.period?.days ?? 7;
    const end = new Date(start.getTime() + days * 86_400_000);
    await act("rerun", `${taskUrl(t.id)}/rerun`, { period: { start: start.toISOString(), end: end.toISOString() } },
              `Rerun ${from}`, `Rerun of ${periodText(start.toISOString(), end.toISOString())} started (it takes the period's next report version)`);
  };
  return (
    <div className="vg-col" data-testid="vg-task-detail">
      <div className="vg-head">
        <Btn icon={ArrowLeft} onClick={onBack} testId="vg-task-back" title="Back">Tasks</Btn>
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>{t.name}</h2>
        <Pill tone={t.status === "active" ? "ok" : "mut"}>{t.status === "active" ? "Active" : t.status === "paused" ? "Paused" : "Archived"}</Pill>
        <span className="vg-sub">v{t.version} · {t.schedule ? t.schedule.describes : "on demand"}</span>
        <span className="vg-spacer" />
        <a className="button secondary vg-sm" data-testid="vg-task-workflow" href={here(workflowParams(t.project_id))}
           title="The workflow every run of this task follows: its steps, versions and runs (Operations project)">
          <FlowArrow size={15} aria-hidden />View workflow</a>
        <Btn icon={Play} primary permission="vigil:manage" busy={busy === "run"} testId="vg-task-run" disabled={t.status === "archived"}
             onClick={() => act("run", `${taskUrl(t.id)}/run`, {}, "Run now", "Started for the latest period")}>Run now</Btn>
        <Btn icon={Repeat} permission="vigil:manage" busy={busy === "rerun"} testId="vg-task-rerun" disabled={t.status === "archived"}
             title="Run a past period again: one run per period and definition version, which takes the next report version" onClick={() => setPeriodOpen(open => !open)}>Rerun a period</Btn>
        <Btn icon={Flask} permission="vigil:manage" busy={busy === "dry"} testId="vg-task-dry" disabled={t.status === "archived"}
             title="A sample of 3 regions, nothing published, kept apart from the real reports"
             onClick={() => act("dry", `${taskUrl(t.id)}/dry-run`, { sample: 3 }, "Dry run", "Dry run started on 3 regions")}>Dry run</Btn>
        {t.status === "archived" ? null : t.status === "paused"
          ? <Btn icon={Play} permission="vigil:manage" busy={busy === "resume"} testId="vg-task-resume"
                 onClick={() => act("resume", `${taskUrl(t.id)}/resume`, {}, "Resume", "Resumed: it runs on its schedule again")}>Resume</Btn>
          : <Btn icon={Pause} permission="vigil:manage" busy={busy === "pause"} testId="vg-task-pause"
                 onClick={() => act("pause", `${taskUrl(t.id)}/pause`, {}, "Pause", "Paused: no scheduled runs until resumed")}>Pause</Btn>}
        {t.status === "archived" ? (
          <Btn icon={ArrowCounterClockwise} permission="vigil:manage" busy={busy === "restore"} testId="vg-task-restore"
               onClick={() => act("restore", `${taskUrl(t.id)}/restore`, {}, "Restore", "Restored, paused: resume it to run on its schedule")}>Restore</Btn>
        ) : (
          <>
            <Btn icon={PencilSimple} permission="vigil:manage" testId="vg-task-edit-btn" onClick={() => setEditing(true)}
                 title="Name, regions, signal set, schedule, noise, outputs and root cause: saved as a new version">Edit</Btn>
            <Btn icon={Archive} permission="vigil:manage" testId="vg-task-archive" onClick={() => setArchiving(true)}
                 title="Stop it and take it off the task list; its runs and reports stay">Archive</Btn>
          </>
        )}
      </div>
      {t.status === "archived" ? (
        <p className="vg-note" role="status" data-testid="vg-task-archived">Archived: it does not run, and it is not in the task list or Getting started.
          Its runs and reports stay. Restore brings it back paused.</p>
      ) : null}
      {t.source?.archived ? (
        <p className="vg-err" role="status" data-testid="vg-task-source-archived">It reads <b>{t.source.name}</b>, an archived metric source. It keeps running on it;
          restore the source in Signals › Metric sources, or Edit the task to pick another.</p>
      ) : null}
      {editing ? <EditTask task={t} onClose={() => setEditing(false)} onSaved={() => { setEditing(false); refresh(); }} /> : null}
      {archiving ? (
        <ConfirmSheet title={`Archive ${t.name}?`} testId="vg-task-archive-confirm" confirm="Archive" busy={busy === "archive"}
                      onConfirm={async () => { await act("archive", `${taskUrl(t.id)}/archive`, {}, "Archive", "Archived: it no longer runs"); setArchiving(false); }}
                      onClose={() => setArchiving(false)}>
          Its schedule stops and it leaves the task list and Getting started. Its {(runs.data?.runs ?? []).length} run(s) and their reports stay.
          You can restore it from Tasks › Show archived; it comes back paused.
        </ConfirmSheet>
      ) : null}
      {t.status !== "archived" && periodOpen && <form className="vg-head" onSubmit={e => { e.preventDefault(); void rerun(); }}>
        <label>Period start (UTC) <input type="date" required value={periodStart} onChange={e => setPeriodStart(e.target.value)}/></label>
        <Btn icon={Play} type="submit" permission="vigil:manage" busy={busy === "rerun"} disabled={!periodStart}>Start period run</Btn>
      </form>}
      {d && t.status !== "archived" && <TaskReportSettings key={"settings:" + t.id + ":" + t.version} task={t} onSaved={refresh} />}
      <TaskConnectorAccess key={t.id + ":" + t.version} task={t} actor={viewer ?? ""} onChanged={refresh}/>
      <div className="vg-row">
        <Card title="What it covers" testId="vg-task-def">
          <dl className="vg-kv">
            <dt>Regions</dt><dd>{selectorText(d?.region_selector)}</dd>
            <dt>Period</dt><dd>{d?.period?.days ?? 7} days</dd>
            <dt>Metric sampling interval</dt><dd>{(d?.period?.step_s ?? 300) / 60} min</dd>
            <dt>Health model</dt><dd>Standard{d?.health_model?.skills?.length ? ` + ${d.health_model.skills.length} skill(s)` : ""}</dd>
            <dt>Goes to</dt><dd>HTML report{d?.outputs?.confluence ? `, Confluence space ${d.outputs.confluence.space} (approved by a person)` : ""}</dd>
            <dt>Kept for</dt><dd>{d?.retention_days ?? "—"} days</dd>
            <dt>Runs as</dt><dd>{d?.run_as === "person" ? "the person who starts it" : "the task's service identity"}</dd>
            {t.schedule ? <><dt>Scheduled runs act under</dt><dd><AuthorityLine taskId={t.id} a={t.schedule.authority} who={who}
                                                                                 onChanged={task.refresh} /></dd></> : null}
            {t.schedule?.last_error ? <><dt>Last firing</dt><dd className="vg-err">{t.schedule.last_error}</dd></> : null}
          </dl>
        </Card>
        <Card title="Versions" sub="every change is a version; restoring one makes a new one" testId="vg-task-versions">
          <ReadError error={versions.error} onRetry={versions.refresh} what="Versions" />
          {(versions.data?.versions ?? []).map((v) => (
            <div key={v.version} className="vg-head" style={{ gap: 8 }} data-testid={`vg-task-v${v.version}`}>
              <span className="vg-mono">v{v.version}</span><span className="vg-s">by {who(v.created_by)} · {shortDate(v.created_at)}</span>
              <span className="vg-spacer" />
              {v.version !== t.version ? (
                <Btn icon={ArrowCounterClockwise} permission="vigil:manage" busy={busy === `v${v.version}`}
                     onClick={() => act(`v${v.version}`, `${taskUrl(t.id)}/versions/${v.version}/restore`, {}, `Restore v${v.version}`, `v${v.version} restored as a new version`)}>
                  Restore</Btn>
              ) : <Pill tone="info">current</Pill>}
            </div>
          ))}
        </Card>
      </div>
      <Card title="Runs" testId="vg-task-runs">
        <ReadError error={runs.error} onRetry={runs.refresh} what="Runs" />
        {!(runs.data?.runs ?? []).length ? <p className="vg-note">No runs yet. Run now covers the latest period.</p> : (
          <div className="vg-table-wrap">
            <table className="vg-table">
              <thead><tr><th>Started</th><th>Why</th><th>Period</th><th>State</th><th>Found</th><th>Workflow run</th><th /></tr></thead>
              <tbody>
                {(runs.data?.runs ?? []).map((r) => (
                  <tr key={r.workflow_run_id} data-testid={`vg-task-run-${r.workflow_run_id}`} data-clickable="true"
                      onClick={() => onRun(r.vigil_run_id, r.workflow_run_id)}>
                    <td className="vg-mono vg-nowrap">{r.created_at?.replace("T", " ").slice(0, 16) ?? "—"}</td>
                    <td>{{ schedule: "Schedule", run_now: "Run now", rerun: "Rerun", dry_run: "Dry run" }[r.trigger] ?? r.trigger}
                      <div className="vg-s">{r.trigger === "schedule" ? "on schedule" : `by ${who(r.actor)}`} · v{r.task_version}</div></td>
                    <td className="vg-nowrap">{periodText(r.period_start, r.period_end)}{r.report_version ? <div className="vg-s">report v{r.report_version}</div> : null}</td>
                    <td><Pill tone={r.vigil_status === "complete" ? "ok" : r.vigil_status === "failed" || r.workflow_status === "failed" ? "bad" : "info"}>
                      {r.vigil_status ?? r.workflow_status ?? "starting"}</Pill></td>
                    <td className="vg-s">{r.vigil_status === "complete" ? countsText(r.counts) : "—"}</td>
                    <td onClick={(e) => e.stopPropagation()}>
                      <a className="text-link vg-mono" data-testid={`vg-task-run-wfr-${r.workflow_run_id}`} href={here(workflowRunParams(t.project_id, r.workflow_run_id))}
                         title="This run in Workflows: every step, its inputs and outputs">{r.workflow_run_id}</a>
                    </td>
                    <td onClick={(e) => e.stopPropagation()}>
                      <Btn icon={ArrowRight} testId={`vg-task-run-open-${r.workflow_run_id}`} title="Its steps, time, tokens and region lanes, live while it runs"
                           onClick={() => onRun(r.vigil_run_id, r.workflow_run_id)}>Open</Btn>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </div>
  );
}
