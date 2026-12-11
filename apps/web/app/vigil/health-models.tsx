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
import { ArrowSquareOut, ChatCircleDots, GitBranch, Plus, SlidersHorizontal } from "@phosphor-icons/react";

import { Empty, Sheet, Skeleton } from "../infra/kit";
import { openDockAbout } from "../../lib/dock-subject";
import {
  GRADE_TONE, getIn, settingsUrl, type Cutoffs, type SettingsView,
} from "../../lib/vigil";
import { Btn, Card, Pill, ReadError, useHere, useVigilRead } from "./kit";

type SkillItem = { id: string; kind: string; enabled: boolean; source: string; description: string;
                   provenance?: Record<string, unknown>; publisher?: Record<string, unknown> };

export const HEALTH_SKILL_KIND = "health_model";
const WEIGHT_WORDS: [string, string][] = [
  ["availability", "Availability"], ["latency", "Latency"], ["errors", "Errors"], ["saturation", "Saturation"], ["anomaly_load", "Anomalies"],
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

export function HealthModelsTab({ projectId }: { projectId: string }) {
  const here = useHere();
  const settings = useVigilRead<SettingsView>(settingsUrl(), 120_000);
  const skills = useVigilRead<{ items: SkillItem[] }>(projectId ? `/v1/skills?project_id=${encodeURIComponent(projectId)}` : null, 120_000);
  const [adding, setAdding] = useState(false);
  const health = (getIn(settings.data?.effective, "health") ?? null) as null | {
    weights: Record<string, number>; grade_cutoffs: Cutoffs; availability_cap: number | null };
  const mine = (skills.data?.items ?? []).filter((s) => s.kind === HEALTH_SKILL_KIND);
  const max = Math.max(...WEIGHT_WORDS.map(([k]) => Number(health?.weights?.[k] ?? 0)), 0.0001);
  const c = health?.grade_cutoffs;

  return (
    <div className="vg-col" data-testid="vg-models">
      <div className="vg-head">
        <h2 className="vg-h3" style={{ fontSize: "1.05rem" }}>Health models</h2>
        <span className="vg-sub">the standard model, and health skills for services that define health their own way</span>
        <span className="vg-spacer" />
        <Btn icon={ChatCircleDots} testId="vg-draft-with-boss"
             title="A BOSS agent drafts it with you: it can read your metrics, dashboards, repos and logs, and proposes the skill as a diff"
             onClick={() => draftWithBoss()}>Draft with BOSS</Btn>
        <Btn icon={Plus} primary permission="skill:manage" testId="vg-add-skill" title="Add a health skill" onClick={() => setAdding(true)}>Health skill</Btn>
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
                Missing data: Unknown. Roll-up by traffic; tier 0 groups use worst-of.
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
          <div className="vg-head"><h3 className="vg-h3">Health skills</h3><span className="vg-sub">{mine.length} in this project</span></div>
          <ReadError error={skills.error} onRetry={skills.refresh} what="Health skills" />
          {skills.loading ? <Skeleton testId="vg-skills-loading" /> : !mine.length ? (
            <Empty testId="vg-skills-empty">
              No health skills yet: every service uses the standard model. A skill overrides availability for the services it
              names and tells root cause where to look (repos, logs, hosts by vault reference, runbook, owner).
              <div className="vg-acts" style={{ marginTop: 10 }}>
                <Btn icon={ChatCircleDots} primary testId="vg-draft-empty" onClick={() => draftWithBoss()}>Draft with BOSS</Btn>
              </div>
            </Empty>
          ) : (
            <div className="vg-table-wrap">
              <table className="vg-table">
                <thead><tr><th>Skill</th><th>Source</th><th>State</th><th /></tr></thead>
                <tbody>
                  {mine.map((s) => (
                    <tr key={s.id} data-testid={`vg-skill-${s.id}`}>
                      <td><div className="vg-t">{s.id}</div><div className="vg-s">{s.description}</div></td>
                      <td className="vg-s">{s.source}</td>
                      <td><Pill tone={s.enabled ? "ok" : "mut"}>{s.enabled ? "In use" : "Off"}</Pill></td>
                      <td>
                        <Btn icon={ChatCircleDots} testId={`vg-skill-change-${s.id}`}
                             title="Ask the skill's BOSS agent for a change: it proposes a diff you approve"
                             onClick={() => draftWithBoss(`Propose a change to the health skill ${s.id}: `)}>Change with BOSS</Btn>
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
      {adding ? <AddSkillSheet onClose={() => setAdding(false)} /> : null}
    </div>
  );
}

/** + Health skill: the three ways in (decision 9). Whatever the origin, a BOSS agent owns it. */
function AddSkillSheet({ onClose }: { onClose: () => void }) {
  const here = useHere();
  return (
    <Sheet title="Add a health skill" testId="vg-add-skill-sheet" onClose={onClose}>
      <div className="vg-col">
        <p className="vg-note">Whatever the origin, a BOSS agent owns the skill: it normalises it, checks it against live data, and proposes it as a diff for you to approve.</p>
        <div className="vg-acts">
          <Btn icon={ChatCircleDots} primary testId="vg-add-skill-draft" onClick={() => { onClose(); draftWithBoss(); }}>Draft with BOSS</Btn>
          <a className="button secondary vg-sm" data-testid="vg-add-skill-repo" title="Skills from a repository: Skills & MCP › Library › sources"
             href={here({ area: "skills", tab: "library", view: null })}>
            <GitBranch size={15} aria-hidden />From a repository <ArrowSquareOut size={12} aria-hidden />
          </a>
        </div>
      </div>
    </Sheet>
  );
}
