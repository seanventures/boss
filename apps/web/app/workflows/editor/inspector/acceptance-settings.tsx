"use client";

/**
 * THE ACCEPTANCE STEP'S PANEL (AA-L, wireframe W3): what it checks against, how, what happens
 * when the work is not accepted, the profile budgets, and where the gaps go.
 *
 * One panel, the profile's defaults shown, every override optional. Each control writes one
 * input of the step (`binding.inputs`): `mode`, `on_not_met`, `profile`, `file`. "Profile
 * default" / "Project default" writes nothing, so the project's profile decides at run time
 * (acceptance/policy.for_run). The engine reads exactly these names
 * (workflow_capability_runner._start_acceptance).
 */
import {
  Cloud, Eye, FileText, Gauge, HandPointing, Lightning, ListChecks, MagicWand, Play, Prohibit,
  Question, Scales, ShieldCheck, SlidersHorizontal, Tag, TextAlignLeft, Ticket, Warning,
} from "@phosphor-icons/react";
import React from "react";

import type { Palette, SpecStep, Spec, StepPatch } from "../../../../lib/workflow-editor-types";
import { upstreamOf } from "../../../../lib/workflow-editor-types";
import { Section } from "./step-inspector";
import { producesOf, sourceOf } from "./step-facts";

/** The step inputs this panel sets; the Inputs section leaves them to it. */
export const ACCEPTANCE_INPUTS = ["mode", "on_not_met", "profile", "file"];

type Icon = typeof Play;
type Choice = { value: string; label: string; tip: string; icon: Icon };

/** `mode` (acceptance/policy.MODES). */
export const MODES: Choice[] = [
  { value: "", label: "Auto", icon: MagicWand,
    tip: "Against a deploy when one comes before it, else runs the app when it can, else reads the code" },
  { value: "exercise", label: "Run the app", icon: Play, tip: "Starts the app in a sandbox and tries every item" },
  { value: "static", label: "Read only", icon: Eye, tip: "Reads the code and tests; runs nothing" },
  { value: "environment", label: "Staging", icon: Cloud, tip: "Against staging: checks the deployed app at its URL" },
];

/** `on_not_met` (acceptance/policy.ON_NOT_MET). */
export const ON_NOT_MET: Choice[] = [
  { value: "", label: "Profile default", icon: SlidersHorizontal, tip: "What the profile below says" },
  { value: "label", label: "Label", icon: Tag, tip: "Mark it not accepted, file the gaps, and go on" },
  { value: "decide", label: "Ask", icon: Question, tip: "A person decides: send back, accept with tickets, or stop" },
  { value: "block", label: "Block", icon: Prohibit, tip: "Stops until the gaps are fixed or waived" },
];

/** `file` (acceptance/policy.FILE_MODES). */
export const FILING: Choice[] = [
  { value: "", label: "Auto-file", icon: Ticket, tip: "Files automatically: each gap becomes a ticket in the project's tracker" },
  { value: "on_click", label: "On click", icon: HandPointing, tip: "Gaps wait in the findings ledger until someone presses File" },
  { value: "ledger_only", label: "Ledger only", icon: ListChecks, tip: "Gaps are kept in the findings ledger, never filed" },
];

/** The profiles' acceptance defaults (acceptance/policy.DEFAULTS), shown, and chosen here. */
export const PROFILES: { value: string; label: string; budget: string; does: string; tone: string;
                         icon: Icon }[] = [
  { value: "lean", label: "Lean", budget: "≤ $0.60 · 10 min", does: "Label + tickets", tone: "amber", icon: Lightning },
  { value: "balanced", label: "Balanced", budget: "≤ $1.50 · 20 min", does: "1 follow-up, then ask", tone: "accent", icon: Scales },
  { value: "strict", label: "Strict", budget: "≤ $3.00 · 35 min", does: "Block", tone: "red", icon: ShieldCheck },
];

/** What a step must make for an Acceptance step after it to have something to check
 *  (acceptance/placement.CODE_FIELD, DEPLOY_FIELDS). */
const CHECKABLE = ["code_task_run_id", "deployed_url", "preview_url"];

function valueOf(step: SpecStep, name: string): string {
  const src = sourceOf(step, name);
  return src && "value" in src && typeof src.value === "string" ? src.value : "";
}

/** Whether a step before this one builds, previews or deploys the work (the order rule). */
export function hasSomethingToCheck(spec: Spec, step: SpecStep, palette: Palette): boolean {
  return upstreamOf(spec, step.id).some((id) => {
    const s = spec.steps.find((x) => x.id === id);
    return !!s && producesOf(s, palette).some((f) => CHECKABLE.includes(f));
  });
}

function Seg({ name, label, choices, value, onPick }: {
  name: string; label: string; choices: Choice[]; value: string; onPick(value: string): void;
}) {
  return (
    <span className="wf-seg wf-acc-seg" role="group" aria-label={label} data-testid={`wf-acc-${name}`}>
      {choices.map((c) => {
        const I = c.icon;
        return (
          <button key={c.value || "default"} type="button" aria-pressed={value === c.value}
                  data-tip={c.tip} aria-label={`${c.label}: ${c.tip}`}
                  data-testid={`wf-acc-${name}-${c.value || "default"}`}
                  onClick={() => { if (value !== c.value) onPick(c.value); }}>
            <I size={13} weight="bold" aria-hidden />
            <span>{c.label}</span>
          </button>
        );
      })}
    </span>
  );
}

export function AcceptanceSettings({ step, spec, palette, onPatch }: {
  step: SpecStep; spec: Spec; palette: Palette; onPatch(p: StepPatch): void;
}) {
  const set = (name: string, value: string) =>
    onPatch({ input: { name, source: value ? { value } : null } });
  const profile = valueOf(step, "profile");
  const placed = hasSomethingToCheck(spec, step, palette);

  return (
    <Section label="Acceptance" testId="wf-sec-acceptance"
             tip="Runs what was delivered and checks every item of the ticket, brief and PRD, with evidence. Gaps are tracked until a check proves them fixed.">
      <div className="wf-acc" data-testid="wf-acc">
        <div className="wf-sub-label">Checks against</div>
        <div className="wf-chips" data-testid="wf-acc-sources">
          <span className="wf-chip wf-chip-ro" data-tip="The ticket the run started from, its acceptance criteria verbatim">
            <Ticket size={12} weight="bold" aria-hidden />Ticket</span>
          <span className="wf-chip wf-chip-ro" data-tip="The brief's must-haves and the run's acceptance criteria">
            <TextAlignLeft size={12} weight="bold" aria-hidden />Brief</span>
          <span className="wf-chip wf-chip-ro" data-tip="The PRD's gating criteria, when the panel wrote one">
            <FileText size={12} weight="bold" aria-hidden />PRD</span>
        </div>

        <div className="wf-sub-label">How</div>
        <Seg name="mode" label="How" choices={MODES} value={valueOf(step, "mode")}
             onPick={(v) => set("mode", v)} />

        <div className="wf-sub-label">If not met</div>
        <Seg name="on-not-met" label="If not met" choices={ON_NOT_MET} value={valueOf(step, "on_not_met")}
             onPick={(v) => set("on_not_met", v)} />

        <div className="wf-sub-label">Profile</div>
        <div className="wf-acc-profiles" role="radiogroup" aria-label="Profile" data-testid="wf-acc-profiles">
          <button type="button" role="radio" aria-checked={profile === ""} className="wf-acc-prow"
                  data-testid="wf-acc-profile-default"
                  data-tip="The project's pipeline profile decides (Setup › Pipeline)"
                  onClick={() => { if (profile) set("profile", ""); }}>
            <Gauge size={14} weight="bold" aria-hidden />
            <b>Project default</b>
          </button>
          {PROFILES.map((p) => {
            const I = p.icon;
            return (
              <button key={p.value} type="button" role="radio" aria-checked={profile === p.value}
                      className="wf-acc-prow" data-testid={`wf-acc-profile-${p.value}`}
                      data-tip={`${p.label}: at most ${p.budget.replace("≤ ", "")}; if not met: ${p.does}`}
                      onClick={() => { if (profile !== p.value) set("profile", p.value); }}>
                <I size={14} weight="bold" aria-hidden />
                <b>{p.label}</b>
                <span className="wf-faint">{p.budget}</span>
                <span className="wf-chip" data-tone={p.tone}>{p.does}</span>
              </button>
            );
          })}
        </div>

        <div className="wf-sub-label">Tickets</div>
        <Seg name="file" label="Tickets" choices={FILING} value={valueOf(step, "file")}
             onPick={(v) => set("file", v)} />

        {placed ? (
          <p className="wf-faint wf-acc-note" data-testid="wf-acc-note">
            Must come after a step that builds or deploys. Re-checks replay the last commands first.
          </p>
        ) : (
          <p className="wf-acc-warn" role="alert" data-testid="wf-acc-misplaced">
            <Warning size={13} weight="fill" aria-hidden />
            Nothing before this step builds or deploys the work: move it after a Build, Preview or Deploy.
          </p>
        )}
      </div>
    </Section>
  );
}
