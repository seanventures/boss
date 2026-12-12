"use client";

/**
 * HEALTH MODELS (wireframe screen 8; DESIGN §6; BUILD.md decision 9).
 *
 *   Health models                                        [Draft with BOSS] [+ Health skill]
 *   Standard model                       │ Skill · checkout-availability   v4 · approved
 *   Availability ▇▇▇▇▇▇▇▇▇▇ 0.50         │ services, availability (control/data plane), targets,
 *   Latency      ▇▇▇▇ 0.20  …            │ depends_on, investigate: repos, logs, hosts (vault refs)
 *   Missed availability caps at 69 …     │
 *   ● Healthy ≥90 ● Watch ● At risk ● Unhealthy
 *
 * The standard model is the org's live settings (weights, cutoffs, cap). Health skills are BOSS
 * skills of kind `health_model`; a BOSS agent owns each one (drafts it with the person, validates
 * it against live data, proposes every change as a diff), so "Draft with BOSS" opens that agent.
 */
import React, { useState } from "react";
import { ChatCircleDots, FileArrowUp, GitBranch, PencilSimple, Plus, SlidersHorizontal } from "@phosphor-icons/react";

import { Empty, Sheet, Skeleton } from "../infra/kit";
import { openDockAbout } from "../../lib/dock-subject";
import {
  GRADE_TONE, getIn, healthSkillJobsUrl, healthSkillsUrl, settingsUrl, type Cutoffs, type HealthSkillItem,
  type RecentSkillJob, type SettingsView,
} from "../../lib/vigil";
import { Btn, Card, Pill, ReadError, useHere, useVigilRead } from "./kit";
import { DraftSheet, RepoSheet, SkillEditor } from "./skill-editor";


export const HEALTH_SKILL_KIND = "health_model";
const WEIGHT_WORDS: [string, string][] = [
  ["availability", "Availability"], ["latency", "Latency"], ["errors", "Errors"], ["saturation", "Saturation"], ["anomaly", "Anomalies"],
];

/** The opening a BOSS agent gets for drafting a health skill (decision 9): it has every MCP
 *  connection, so it can look at the metrics, dashboards, repos and logs itself. */
export const DRAFT_QUESTION = "Draft a health skill with me for Operation Vigil: which services it covers, how availability "
  + "is measured for each (control plane and data plane), the targets and what counts as an outage, maintenance "
  + "windows, dependencies, and where to investigate (repos and paths, log queries, hosts by vault reference, "
  + "runbook, owner). Check it against the live metrics and propose it as a diff for me to approve.";

export function draftWithBoss(question = DRAFT_QUESTION): void {
  openDockAbout({ subject: null, question, role: null, history: "push" });
}

const JOB_TONE: Record<RecentSkillJob["status"], "ok" | "warn" | "bad"> = { running: "warn", proposed: "ok", failed: "bad" };
const JOB_WORD: Record<RecentSkillJob["status"], string> = { running: "Working", proposed: "Waiting for approval", failed: "Failed" };

/** The newest drafts and imports and how each ended: a failed one says why here, not only to
 *  whoever was watching its sheet (#549 re-test P-2). */
export function RecentSkillJobs() {
  const jobs = useVigilRead<{ jobs: RecentSkillJob[] }>(healthSkillJobsUrl(), 15_000);
  const rows = jobs.data?.jobs ?? [];
  if (!rows.length) return null;
  return (
    <section className="vg-card vg-pad vg-col" data-testid="vg-skill-jobs">
      <div className="vg-head"><h3 className="vg-h3">Drafts and imports</h3><span className="vg-sub">the newest, and how each ended</span></div>
      {rows.map((j) => (
        <div key={j.job_id} className="vg-col" style={{ gap: 2 }} data-testid={`vg-skill-job-${j.job_id}`}>
          <div className="vg-head" style={{ gap: 6 }}>
            <Pill tone={JOB_TONE[j.status]}>{JOB_WORD[j.status]}</Pill>
            <span className="vg-t">{j.name || (j.draft ? "A draft with BOSS" : "An import")}</span>
            <span className="vg-s">{j.origin ?? ""}</span>
          </div>
          {j.status === "failed" ? (
            <p className="vg-err" data-testid={`vg-skill-job-error-${j.job_id}`}>{j.error ?? "It could not be proposed."}
              {j.problems && j.problems.length > 1 ? ` (${j.problems.length} problems: ${j.problems.slice(1, 3).join("; ")})` : ""}</p>
          ) : null}
        </div>
      ))}
    </section>
  );
}

export function HealthModelsTab({ projectId }: { projectId: string }) {
  const here = useHere();
  const settings = useVigilRead<SettingsView>(settingsUrl(), 120_000);
  // S5: the health skills of the org's Operations project, each with its current version.
  const skills = useVigilRead<{ skills: HealthSkillItem[] }>(healthSkillsUrl(), 120_000);
  const [adding, setAdding] = useState(false);
  const [sheet, setSheet] = useState<null | { kind: "draft"; name?: string } | { kind: "file"; key: string | null } | { kind: "repo" }>(null);
  const health = (getIn(settings.data?.effective, "health") ?? null) as null | {
    weights: Record<string, number>; grades: Cutoffs; availability_cap: number | null };
  const mine = skills.data?.skills ?? [];
  const max = Math.max(...WEIGHT_WORDS.map(([k]) => Number(health?.weights?.[k] ?? 0)), 0.0001);
  const c = health?.grades;

  return (
    <div className="vg-col" data-testid="vg-models">
      <div className="vg-head">
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>Health models</h2>
        <span className="vg-sub">the standard model, and health skills for services that define health their own way</span>
        <span className="vg-spacer" />
        <Btn icon={ChatCircleDots} testId="vg-draft-with-boss"
             title="A BOSS agent drafts it with you: it can read your metrics, dashboards, repos and logs, and proposes the skill as a diff"
             onClick={() => setSheet({ kind: "draft" })}>Draft with BOSS</Btn>
        <Btn icon={Plus} primary permission="vigil:manage" testId="vg-add-skill" title="Add a health skill" onClick={() => setAdding(true)}>Health skill</Btn>
      </div>
      <div className="vg-row">
        <Card title="Standard model" testId="vg-standard-model"
              actions={<a className="text-link" href={here({ area: "tasks", view: "settings" })} title="Change the weights, cutoffs and cap in Vigil settings">
                <SlidersHorizontal size={13} aria-hidden /> Change</a>}>
          <ReadError error={settings.error} onRetry={settings.refresh} what="The standard model" />
          {!health ? <Skeleton testId="vg-standard-loading" /> : (
            <>
              <div className="vg-weights" data-testid="vg-weights">
                {WEIGHT_WORDS.map(([k, w]) => {
                  const v = Number(health.weights?.[k] ?? 0);
                  return (
                    <React.Fragment key={k}>
                      <span>{w}</span>
                      <span className="vg-w" style={{ width: `${(v / max) * 100}%` }} aria-hidden />
                      <span className="vg-mono">{v.toFixed(2)}</span>
                    </React.Fragment>
                  );
                })}
              </div>
              <p className="vg-note">
                {health.availability_cap !== null && health.availability_cap !== undefined
                  ? <>Missed availability objective caps the score at <b>{health.availability_cap}</b>. </> : null}
                Missing data: Unknown. Roll-up by traffic; priority 0 groups use worst-of.
              </p>
              {c ? (
                <div className="vg-chips" data-testid="vg-cutoffs">
                  <Pill tone={GRADE_TONE.healthy}>Healthy ≥{c.healthy}</Pill>
                  <Pill tone={GRADE_TONE.watch}>Watch {c.watch}–{c.healthy - 1}</Pill>
                  <Pill tone={GRADE_TONE.at_risk}>At risk {c.at_risk}–{c.watch - 1}</Pill>
                  <Pill tone={GRADE_TONE.unhealthy}>Unhealthy &lt;{c.at_risk}</Pill>
                </div>
              ) : null}
            </>
          )}
        </Card>
        <section className="vg-card vg-pad vg-col" style={{ flex: "2 1 520px" }} data-testid="vg-skills">
          <div className="vg-head"><h3 className="vg-h3">Health skills</h3><span className="vg-sub">{mine.length} in the Operations project</span></div>
          <ReadError error={skills.error} onRetry={skills.refresh} what="Health skills" />
          {skills.loading ? <Skeleton testId="vg-skills-loading" /> : !mine.length ? (
            <Empty testId="vg-skills-empty">
              No health skills yet: every service uses the standard model. A skill overrides availability for the services it
              names and tells root cause where to look (repos, logs, hosts by vault reference, runbook, owner).
              <div className="vg-acts" style={{ marginTop: 10 }}>
                <Btn icon={ChatCircleDots} primary testId="vg-draft-empty" onClick={() => setSheet({ kind: "draft" })}>Draft with BOSS</Btn>
                <Btn icon={FileArrowUp} testId="vg-file-empty" onClick={() => setSheet({ kind: "file", key: null })}>From a file</Btn>
              </div>
            </Empty>
          ) : (
            <div className="vg-table-wrap">
              <table className="vg-table">
                <thead><tr><th>Skill</th><th>Services</th><th>Version</th><th>State</th><th /></tr></thead>
                <tbody>
                  {mine.map((s) => (
                    <tr key={s.skill_key} data-testid={`vg-skill-${s.skill_key}`}>
                      <td><div className="vg-t">{s.name ?? s.skill_key}</div><div className="vg-s">{s.summary}</div></td>
                      <td className="vg-s">{s.services === "*" || !s.services ? "every service" : s.services.join(", ")}</td>
                      <td className="vg-mono">{s.version ? `v${s.version}` : "—"}</td>
                      <td><Pill tone={s.enabled ? "ok" : "mut"}>{s.enabled ? "In use" : "Off"}</Pill></td>
                      <td>
                        <span className="vg-acts" style={{ flexWrap: "nowrap" }}>
                          <Btn icon={PencilSimple} permission="vigil:manage" testId={`vg-skill-edit-${s.skill_key}`}
                               title="Edit its text: checked, then proposed as a diff you approve" onClick={() => setSheet({ kind: "file", key: s.skill_key })}>Edit</Btn>
                          <Btn icon={ChatCircleDots} permission="vigil:manage" testId={`vg-skill-change-${s.skill_key}`}
                               title="Tell BOSS's skill author what to change: it redrafts and proposes a diff"
                               onClick={() => setSheet({ kind: "draft", name: s.name ?? s.skill_key })}>Change with BOSS</Btn>
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <p className="vg-note">Each report records the model version it used, so a definition change never reads as a health change.</p>
        </section>
      </div>
      <RecentSkillJobs />
      {adding ? <AddSkillSheet onClose={() => setAdding(false)} onPick={(k) => { setAdding(false); setSheet(k === "file" ? { kind: "file", key: null } : { kind: k }); }} /> : null}
      {sheet?.kind === "draft" ? <DraftSheet name={sheet.name} onClose={() => setSheet(null)} onProposed={skills.refresh} /> : null}
      {sheet?.kind === "file" ? <SkillEditor skillKey={sheet.key} onClose={() => setSheet(null)} onProposed={skills.refresh} /> : null}
      {sheet?.kind === "repo" ? <RepoSheet onClose={() => setSheet(null)} onProposed={skills.refresh} /> : null}
    </div>
  );
}

/** + Health skill: the three ways in (decision 9). Whatever the origin, BOSS checks it and proposes a diff. */
function AddSkillSheet({ onClose, onPick }: { onClose: () => void; onPick: (k: "draft" | "file" | "repo") => void }) {
  return (
    <Sheet title="Add a health skill" testId="vg-add-skill-sheet" onClose={onClose}>
      <div className="vg-col">
        <p className="vg-note">Whatever the origin, BOSS checks it (an agent fixes a file only when it has problems), checks it against live data, and proposes it as a diff for you to approve.</p>
        <div className="vg-acts">
          <Btn icon={ChatCircleDots} primary testId="vg-add-skill-draft" onClick={() => onPick("draft")}>Draft with BOSS</Btn>
          <Btn icon={FileArrowUp} testId="vg-add-skill-file" onClick={() => onPick("file")}>Paste or upload</Btn>
          <Btn icon={GitBranch} testId="vg-add-skill-repo" onClick={() => onPick("repo")}>From a repository</Btn>
        </div>
      </div>
    </Sheet>
  );
}
