"use client";

/**
 * WHAT A PERSON DOES WITH A PROBLEM (S5; DESIGN §7, §10).
 *
 *   Is this right?   [✓ Confirm] [Not an anomaly ▾] [Wrong cause]        (POST /runs/{run}/feedback)
 *   Root cause       [Investigate] … cause → first failure → impact  [Create fix]
 *   Where root cause looks   repos · logs · hosts (vault refs) · runbooks · owners   (from the health skill)
 *
 * Feedback tunes Vigil: "not an anomaly" adjusts that series in Vigil settings (an exclusion window
 * for maintenance, else a lower sensitivity), a confirmed cause is written to the knowledge graph.
 * Investigate runs root cause on the root-cause engine from Vigil settings and re-renders the
 * report as the period's next version. Create fix opens a governed BOSS code task on the owning
 * repository with the root-cause card as its brief: sandbox, tests, review, a PR a person merges.
 */
import React, { useState } from "react";
import { BookOpen, Check, GitBranch, HardDrives, MagnifyingGlass, Prohibit, Scroll, UserCircle, Wrench, X } from "@phosphor-icons/react";

import { Sheet } from "../infra/kit";
import { problemRootCauseUrl, skillContextFor, turnView, type AgentTurn, type HealthSkillModel, type ReportProblem, type RootCauseAttempt } from "../../lib/vigil";
import { Btn, Card, Chip, Pill, useVigilRead } from "./kit";
import { vgWrite } from "./write";
import { couldNot } from "../../lib/action-result";

const V = "/v1/vigil";
const enc = encodeURIComponent;

const REASONS: { key: string; label: string; tip: string }[] = [
  { key: "expected", label: "Expected", tip: "A launch, a sale, a known batch: tunes this series to be less sensitive" },
  { key: "maintenance", label: "Maintenance", tip: "Planned work: this window is excluded from now on" },
  { key: "data_issue", label: "Data issue", tip: "The metric was wrong, not the service" },
];

export type FeedbackTarget = { target: "problem" | "finding"; id: string; title: string };

/** One answer about a problem or a finding: confirm, not an anomaly (why, and whether it repeats), or wrong cause. */
export function FeedbackSheet({ runId, about, verdict, onClose, onDone }: {
  runId: string; about: FeedbackTarget; verdict: "confirm" | "not_anomaly" | "wrong_cause"; onClose: () => void; onDone: () => void;
}) {
  const [reason, setReason] = useState<string>("expected");
  const [every, setEvery] = useState<string | null>(null);
  const [correction, setCorrection] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const title = verdict === "confirm" ? "Confirm it" : verdict === "not_anomaly" ? "Not an anomaly" : "Wrong cause";
  const send = async () => {
    setBusy(true);
    const body: Record<string, unknown> = { target: about.target, id: about.id, verdict, note: note.trim() };
    if (verdict === "not_anomaly") { body.reason = reason; if (reason === "maintenance" && every) body.every = every; }
    if (verdict === "wrong_cause") body.correction = correction.trim();
    const got = await vgWrite(`${V}/runs/${enc(runId)}/feedback`, body, title, "POST",
                              { done: verdict === "not_anomaly" ? "Noted: Vigil settings are tuned for this series" : "Noted, thank you" });
    setBusy(false);
    if (got.ok) onDone();
  };
  return (
    <Sheet title={`${title}: ${about.title}`} testId="vg-feedback-sheet" onClose={onClose}>
      <div className="vg-col">
        {verdict === "not_anomaly" ? (
          <>
            <p className="vg-note">Why it is not one. Vigil changes this series' settings so it is not raised again for the same reason; the change shows in Settings › History.</p>
            <div className="vg-chips">{REASONS.map((r) => (
              <Chip key={r.key} on={reason === r.key} title={r.tip} onClick={() => setReason(r.key)} testId={`vg-feedback-reason-${r.key}`}>{r.label}</Chip>))}</div>
            {reason === "maintenance" ? (
              <div className="vg-chips" aria-label="Does it repeat">
                <Chip on={every === null} onClick={() => setEvery(null)} testId="vg-feedback-every-once">Just this time</Chip>
                <Chip on={every === "day"} onClick={() => setEvery("day")} testId="vg-feedback-every-day">Every day</Chip>
                <Chip on={every === "week"} onClick={() => setEvery("week")} testId="vg-feedback-every-week">Every week</Chip>
              </div>
            ) : null}
          </>
        ) : verdict === "wrong_cause" ? (
          <label className="field"><span>What the cause really was</span>
            <textarea className="textarea" rows={3} maxLength={2000} value={correction} onChange={(e) => setCorrection(e.target.value)}
                      placeholder="e.g. the payment provider's outage, not our deploy" data-testid="vg-feedback-correction" />
          </label>
        ) : <p className="vg-note">Confirming a problem with a root cause writes that cause to the knowledge graph, so the next investigation starts from it.</p>}
        <label className="field"><span>Note (optional)</span>
          <input className="input" maxLength={500} value={note} onChange={(e) => setNote(e.target.value)} data-testid="vg-feedback-note" />
        </label>
        <div className="vg-acts">
          <Btn icon={Check} primary busy={busy} permission="vigil:manage" testId="vg-feedback-send"
               disabled={verdict === "wrong_cause" && !correction.trim()} onClick={send}>Send</Btn>
        </div>
      </div>
    </Sheet>
  );
}

/** "Is this right?": the three answers about a problem. */
export function FeedbackBar({ runId, p, hasCause, onDone }: { runId: string; p: ReportProblem; hasCause: boolean; onDone: () => void }) {
  const [open, setOpen] = useState<"confirm" | "not_anomaly" | "wrong_cause" | null>(null);
  return (
    <div className="vg-acts" data-testid="vg-feedback">
      <span className="vg-sub">Is this right?</span>
      <Btn icon={Check} permission="vigil:manage" testId="vg-feedback-confirm" onClick={() => setOpen("confirm")}
           title="Yes: a real problem (and, with a root cause, the right cause)">Confirm</Btn>
      <Btn icon={Prohibit} permission="vigil:manage" testId="vg-feedback-not" onClick={() => setOpen("not_anomaly")}
           title="Expected, maintenance or a data issue: Vigil tunes this series">Not an anomaly</Btn>
      {hasCause ? (
        <Btn icon={X} permission="vigil:manage" testId="vg-feedback-wrong" onClick={() => setOpen("wrong_cause")}
             title="The root cause is wrong: say what it was">Wrong cause</Btn>
      ) : null}
      {open ? <FeedbackSheet runId={runId} about={{ target: "problem", id: p.id, title: p.title }} verdict={open}
                             onClose={() => setOpen(null)} onDone={() => { setOpen(null); onDone(); }} /> : null}
    </div>
  );
}

/** Investigate: root cause on demand, for any severity. The report comes back as a new version. */
export function InvestigateButton({ runId, problemId, again = false, onDone }: { runId: string; problemId: string; again?: boolean; onDone: () => void }) {
  // N-2: the server answers 202 at once and the agent runs on the worker; this polls until the attempt is in.
  const [busy, setBusy] = useState(false);
  const [running, setRunning] = useState<string | null>(null);
  const polled = useVigilRead<{ status?: string; attempt?: RootCauseAttempt }>(
    running ? problemRootCauseUrl(runId, problemId, running) : null, 5_000);
  React.useEffect(() => {
    if (running && polled.data?.status === "done") { setRunning(null); onDone(); }
  }, [running, polled.data?.status, onDone]);
  const go = async () => {
    setBusy(true);
    const got = await vgWrite<{ agent_run_id: string }>(`${V}/runs/${enc(runId)}/problems/${enc(problemId)}/investigate`, {}, "Investigate", "POST",
                                                        { done: "Investigating: the root cause appears here when the agent is done" });
    setBusy(false);
    if (got.ok && got.body?.agent_run_id) setRunning(got.body.agent_run_id);
  };
  return (
    <>
      <Btn icon={MagnifyingGlass} primary={!again} busy={busy || Boolean(running)} permission="vigil:manage" testId="vg-problem-investigate" onClick={go}
           title="Runs root cause now on the root-cause engine and model in Vigil settings, with the health skill's repos, logs and hosts">
        {running ? "Investigating…" : again ? "Investigate again" : "Investigate"}</Btn>
      {running ? <span className="vg-sub" data-testid="vg-problem-investigating">Agent run {running}{polled.data?.status ? ` · ${polled.data.status}` : ""}</span> : null}
    </>
  );
}

/** Every root-cause attempt for a problem, newest first, each with its status, reason, engine, cost and agent run (N-3). */
export function RootCauseAttempts({ runId, problemId }: { runId: string; problemId: string }) {
  const got = useVigilRead<{ attempts?: RootCauseAttempt[] }>(problemRootCauseUrl(runId, problemId), 15_000);
  const [open, setOpen] = useState<string | null>(null);
  const list = got.data?.attempts ?? [];
  if (!list.length) return null;
  const [latest, ...older] = list;
  const line = (a: RootCauseAttempt) => (
    <span>{a.status === "proposed" ? "Found a root cause" : a.status === "failed" ? "Could not run" : "No root cause"}
      {a.agent_reason ? `: ${a.agent_reason}` : ""} ({a.engine ?? "?"}{a.model ? ` · ${a.model}` : ""}
      {a.cost?.usd ? ` · $${Number(a.cost.usd).toFixed(2)}` : ""})</span>
  );
  const link = (a: RootCauseAttempt, testId?: string) => a.agent_run_id ? (
    <> · <a href="#" data-testid={testId} onClick={(e) => { e.preventDefault(); setOpen(a.agent_run_id ?? null); }}>agent run {a.agent_run_id}</a></>
  ) : null;
  return (
    <div className="vg-col" style={{ gap: 4 }} data-testid="vg-rca-attempts">
      <span className="vg-sub"><b>Latest attempt:</b> {line(latest)}{link(latest, "vg-rca-agent-run-link")}</span>
      {older.length ? (
        <details><summary className="vg-sub">Earlier attempts ({older.length})</summary>
          {older.map((a, i) => <div key={i} className="vg-sub">{line(a)}{link(a)}</div>)}
        </details>) : null}
      {open ? <AgentRunSheet id={open} onClose={() => setOpen(null)} /> : null}
    </div>
  );
}

type AgentRunView = { id: string; status?: string; role?: string; engine?: string; model?: string; tokens?: number; usd?: number;
                      answer?: string; error?: string | null;
                      turns?: { step?: number; tool?: string; tool_name?: string; args?: unknown; result_preview?: string; preview?: string }[] };

/** One Vigil agent run's turns: each tool call and (trimmed) result, and how it ended. */
export function AgentRunSheet({ id, onClose }: { id: string; onClose: () => void }) {
  const got = useVigilRead<{ agent_run: AgentRunView }>(`${V}/agent-runs/${enc(id)}`, 10_000);
  const r = got.data?.agent_run;
  return (
    <Sheet title={`Agent run ${id}`} testId="vg-agent-run" onClose={onClose} wide>
      {!r ? <p className="vg-note">{got.error ?? "Loading…"}</p> : (
        <div className="vg-col">
          <p className="vg-sub">{r.role} · {r.engine}{r.model ? ` · ${r.model}` : ""} · {r.status} · {(r.tokens ?? 0).toLocaleString("en-US")} tokens · ${Number(r.usd ?? 0).toFixed(2)}</p>
          {r.error ? <p className="vg-err">{r.error}</p> : null}
          <ol className="vg-col vg-turns" style={{ gap: 6, margin: 0, paddingLeft: 0, listStyle: "none" }} data-testid="vg-agent-turns">
            {(r.turns ?? []).map((t, i) => {
              const v = turnView(t as AgentTurn, i);
              return (
                <li key={i} className="vg-turn" data-failed={v.failed || undefined} data-testid="vg-agent-turn">
                  <div className="vg-head" style={{ gap: 6 }}>
                    <span className="vg-mono vg-s">{v.n}</span>
                    <Pill tone={v.failed ? "bad" : v.role === "answer" ? "ok" : "mut"}>{v.role}</Pill>
                    {v.tool ? <b className="vg-mono">{v.tool}</b> : null}
                    {v.args ? <span className="vg-s vg-mono" title={v.args}>{v.args}</span> : null}
                    <span className="vg-spacer" />
                    {v.tokens !== null ? <span className="vg-s">{v.tokens.toLocaleString("en-US")} tok</span> : null}
                  </div>
                  {v.result ? <div className={v.failed ? "vg-err" : "vg-s"}>→ {v.result}</div> : null}
                  <details><summary className="vg-s">show raw</summary><pre className="vg-code" style={{ whiteSpace: "pre-wrap" }}>{v.raw}</pre></details>
                </li>
              );
            })}
          </ol>
          {r.answer ? <pre className="vg-code">{r.answer}</pre> : null}
        </div>
      )}
    </Sheet>
  );
}

/** Create fix: a governed BOSS code task on the owning repository, the root-cause card as its brief. */
export function CreateFix({ runId, p, repos, projects = {} }: {
  runId: string; p: ReportProblem; repos: string[];
  /** The BOSS project the health skill names for each repository (investigate.repos[].project). */
  projects?: Record<string, string>;
}) {
  const [open, setOpen] = useState(false);
  const [repo, setRepo] = useState(repos[0] ?? "");
  const [project, setProject] = useState("");
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);
  const [started, setStarted] = useState<string | null>(null);
  // The server needs the project when the skill names none for this repository (re-test P-6).
  const named = projects[repo.trim()] ?? "";
  const needsProject = !named;
  // THE PROJECTS THIS PERSON CAN BUILD IN (final acceptance M1): picked, not typed blind.
  const mine = useVigilRead<{ items: { id: string; name: string; project_type?: string; archived_at?: string | null }[] }>(
    open && needsProject ? "/v1/projects" : null, 300_000);
  const buildable = (mine.data?.items ?? []).filter((x) => (x.project_type ?? "app") === "app" && !x.archived_at);
  const send = async () => {
    setBusy(true);
    setRefused(null);
    const got = await vgWrite<{ repo: string; project: string; code_task: { task_id?: string; run_id?: string } }>(
      `${V}/runs/${enc(runId)}/problems/${enc(p.id)}/fix`, { repo: repo.trim(), project: (project.trim() || named) }, "Create fix", "POST",
      { done: "Fix started: a BOSS code task, ending in a pull request you merge", ownError: true });
    setBusy(false);
    if (got.ok && got.body) { setStarted(`${got.body.repo} · ${got.body.code_task?.task_id ?? got.body.code_task?.run_id ?? "task"}`); setOpen(false); }
    else setRefused(couldNot("create the fix", got.error, "Check the repository and the project, then try again."));
  };
  return (
    <>
      {started ? <Pill tone="ok" testId="vg-fix-started" title="Follow it in Work">Fix started · {started}</Pill> : (
        <Btn icon={Wrench} permission="vigil:manage" testId="vg-problem-fix" onClick={() => setOpen(true)}
             title="A BOSS code task on the owning repository: sandbox, tests, review, a pull request a person merges">Create fix</Btn>
      )}
      {open ? (
        <Sheet title={`Create fix: ${p.title}`} testId="vg-fix-sheet" onClose={() => setOpen(false)}>
          <div className="vg-col">
            <p className="vg-note">BOSS builds the fix like any other change: in a sandbox, with tests and a review, ending in a pull request that a person merges. The root cause is its brief.</p>
            <label className="field"><span>Repository</span>
              {repos.length > 1 ? (
                <div className="vg-chips">{repos.map((r) => <Chip key={r} on={repo === r} onClick={() => setRepo(r)}>{r}</Chip>)}</div>
              ) : (
                <input className="input" value={repo} onChange={(e) => setRepo(e.target.value)} placeholder="empty: the one the health skill names"
                       data-testid="vg-fix-repo" />
              )}
            </label>
            {needsProject && buildable.length ? (
              <div className="vg-col" style={{ gap: 4 }}>
                <span className="vg-sub">The BOSS project that builds {repo.trim() || "this repository"}</span>
                <div className="vg-chips" role="radiogroup" aria-label="Project" data-testid="vg-fix-projects">
                  {buildable.slice(0, 12).map((x) => (
                    <Chip key={x.id} on={project.trim() === x.id} onClick={() => { setProject(x.id); setRefused(null); }}
                          testId={`vg-fix-project-${x.id}`}>{x.name || x.id}</Chip>
                  ))}
                </div>
              </div>
            ) : null}
            <label className="field"><span>{needsProject && buildable.length ? "Or type its id" : `BOSS project that builds it${needsProject ? "" : " (from the health skill)"}`}</span>
              <input className="input" value={project || (needsProject ? "" : named)} required={needsProject} aria-required={needsProject}
                     onChange={(e) => { setProject(e.target.value); setRefused(null); }}
                     placeholder={needsProject ? "required: the health skill names no project for this repository" : named}
                     data-testid="vg-fix-project" />
            </label>
            {refused ? <p className="vg-err" role="alert" data-testid="vg-fix-refused">{refused}</p> : null}
            <div className="vg-acts">
              <Btn icon={Wrench} primary busy={busy} permission="vigil:manage" testId="vg-fix-send" onClick={send}
                   disabled={!repo.trim() || (needsProject && !project.trim())}
                   title={needsProject && !project.trim() ? "Name the BOSS project that builds this repository first" : undefined}>Create fix</Btn>
            </div>
          </div>
        </Sheet>
      ) : null}
    </>
  );
}

/** The health skills that cover any of these services (a skill for every service, `*`, covers all). */
export function skillsFor(models: HealthSkillModel[] | undefined, services: string[]): HealthSkillModel[] {
  return (models ?? []).filter((m) => m.investigate && (m.services === "*" || m.services === undefined
    || (Array.isArray(m.services) && m.services.some((s) => services.includes(s)))));
}

/** Where root cause looks for this problem, from the health skill (names and references, never a secret). */
export function SkillContextCard({ models, services }: { models: HealthSkillModel[]; services: string[] }) {
  if (!models.length) {
    return (
      <Card title="Where root cause looks" testId="vg-skill-context">
        <p className="vg-note">No health skill covers {services.length ? services.join(", ") : "these services"}, so root cause reads only the metrics and recent changes.
          A skill adds the repos, logs, hosts, runbook and owner (Health models).</p>
      </Card>
    );
  }
  const rows = models.map((m) => ({ m, c: skillContextFor(m, services) }));
  const line = (Icon: typeof GitBranch, label: string, items: string[], testId: string) => items.length ? (
    <div className="vg-head" style={{ gap: 8, alignItems: "flex-start" }} data-testid={testId}>
      <Icon size={15} aria-hidden style={{ flex: "none", marginTop: 2 }} /><b style={{ minWidth: 70 }}>{label}</b>
      <span className="vg-tags">{items.map((x, i) => <span key={i} className="vg-tag vg-mono" title={x}>{x}</span>)}</span>
    </div>
  ) : null;
  return (
    <Card title="Where root cause looks" sub={rows.map(({ m }) => `${m.name ?? m.skill_key ?? "skill"} v${m.version ?? "?"}`).join(" · ")} testId="vg-skill-context">
      {rows.map(({ m, c }) => (
        <div key={String(m.skill_key ?? m.name)} className="vg-col" style={{ gap: 6 }}>
          {line(GitBranch, "Repos", c.repos.map((r) => [r.repo ?? r.name, r.path].filter(Boolean).join(" · ")), "vg-ctx-repos")}
          {line(Scroll, "Logs", c.logs.map((l) => [l.source, l.query].filter(Boolean).join(": ")), "vg-ctx-logs")}
          {line(HardDrives, "Hosts", c.hosts.map((h) => [h.name, h.kind, h.mcp_server ? `via ${h.mcp_server}` : "", h.secret_ref ? "vault ref" : ""].filter(Boolean).join(" · ")), "vg-ctx-hosts")}
          {line(BookOpen, "Runbooks", c.runbooks.map((r) => (typeof r === "string" ? r : r.title ?? r.url ?? "")), "vg-ctx-runbooks")}
          {line(UserCircle, "Owners", c.owners.map((o) => [o.team, o.oncall, o.channel].filter(Boolean).join(" · ")), "vg-ctx-owners")}
        </div>
      ))}
    </Card>
  );
}

/** The BOSS project each repository's health skill names (investigate.repos[].project). */
export function projectsFor(models: HealthSkillModel[], services: string[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const m of models) {
    for (const r of skillContextFor(m, services).repos) {
      const repo = String(r.repo ?? r.name ?? "");
      const proj = typeof r.project === "string" ? r.project : "";
      if (repo && proj && !out[repo]) out[repo] = proj;
    }
  }
  return out;
}

/** The repositories a problem's health skills name: Create fix's choices. */
export function reposFor(models: HealthSkillModel[], services: string[]): string[] {
  return [...new Set(models.flatMap((m) => skillContextFor(m, services).repos.map((r) => String(r.repo ?? r.name ?? "")).filter(Boolean)))];
}
