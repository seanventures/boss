"use client";

/**
 * Visual Typed-Decision Branch Editor (BOSSAPP-581 / JEV-0c).
 *
 * Lets workflow authors visually configure a `typed_decision` step (question, option labels
 * and meanings, optional `min_confidence`), pair and edit its `condition` step (`true_value`,
 * `on_true`, `on_false`), and inspect the generated branch preview — all via the editor store
 * (`PATCH_STEP` / `SET_SPEC` / `SELECT`) so visual, JSON, and undo stay in lockstep.
 */
import { ArrowRight, GitBranch, Plus, Trash } from "@phosphor-icons/react";
import React, { useMemo, type Dispatch } from "react";

import { HelpTip } from "../help-tip";
import type {
  EditorAction, Palette, Problem, Spec, SpecStep,
} from "../../lib/workflow-editor-types";
import { freeStepId, stepTitle } from "../../lib/step-view";
import { nextOf } from "../../lib/workflow-graph";
import { Editable } from "./editor/inspector/editable";
import { FieldError } from "./editor/inspector/block-settings";

type Obj = Record<string, unknown>;

const asObj = (value: unknown): Obj =>
  value && typeof value === "object" && !Array.isArray(value) ? (value as Obj) : {};

export type TypedDecisionOptionRow = { key: string; meaning: string };

export type TypedDecisionSpec = {
  question: string;
  options: Record<string, string>;
  min_confidence?: number;
};

export function isTypedDecisionStep(step: SpecStep | undefined): boolean {
  if (!step || step.kind !== "capability") return false;
  const binding = asObj(step.binding);
  return "typed_decision" in binding && typeof binding.typed_decision === "object" && binding.typed_decision !== null;
}

export function readTypedDecisionSpec(step: SpecStep): TypedDecisionSpec {
  const td = asObj(asObj(step.binding).typed_decision);
  const rawOptions = asObj(td.options);
  const options: Record<string, string> = {};
  for (const [k, v] of Object.entries(rawOptions)) {
    options[k] = typeof v === "string" ? v : String(v ?? "");
  }
  const floor = typeof td.min_confidence === "number" && Number.isFinite(td.min_confidence)
    ? td.min_confidence : undefined;
  return {
    question: typeof td.question === "string" ? td.question : "",
    options,
    ...(floor !== undefined ? { min_confidence: floor } : {}),
  };
}

/** Find the `condition` step paired with a `typed_decision` step (via `next` or expression path). */
export function findPairedCondition(spec: Spec, decisionStepId: string): SpecStep | null {
  const steps = Array.isArray(spec.steps) ? spec.steps : [];
  const decision = steps.find((s) => s.id === decisionStepId);
  const directNext = decision ? nextOf(decision) : [];
  for (const id of directNext) {
    const candidate = steps.find((s) => s.id === id);
    if (candidate?.kind === "condition") return candidate;
  }
  const expectedPath = `steps.${decisionStepId}.output.answer`;
  return steps.find((s) => {
    if (s.kind !== "condition") return false;
    const expr = asObj(s.expression);
    return expr.path === expectedPath;
  }) ?? null;
}

export function readConditionTrueValue(condition: SpecStep | null, decisionStepId: string): string {
  if (!condition) return "";
  const expr = asObj(condition.expression);
  if (expr.path === `steps.${decisionStepId}.output.answer` && expr.op === "eq" && expr.value !== undefined) {
    return String(expr.value);
  }
  return "";
}

/** Update a paired `condition` step's match value (`true_value`) and/or `on_true` / `on_false` targets. */
export function updatePairedCondition(
  spec: Spec,
  decisionStepId: string,
  conditionId: string,
  patch: { trueValue?: string; onTrue?: string; onFalse?: string },
): Spec {
  const steps = spec.steps.map((s) => {
    if (s.id !== conditionId) return s;
    const nextStep: SpecStep = { ...s };
    if (patch.trueValue !== undefined) {
      nextStep.expression = {
        path: `steps.${decisionStepId}.output.answer`,
        op: "eq",
        value: patch.trueValue,
      };
    }
    if (patch.onTrue !== undefined) nextStep.on_true = patch.onTrue;
    if (patch.onFalse !== undefined) nextStep.on_false = patch.onFalse;
    nextStep.next = [];
    return nextStep;
  });
  return { ...spec, steps };
}

/** Attach a paired `condition` step (and starter arms if none exist) to an existing `typed_decision` step. */
export function attachPairedCondition(spec: Spec, decisionStepId: string): Spec {
  if (findPairedCondition(spec, decisionStepId)) return spec;
  const decision = spec.steps.find((s) => s.id === decisionStepId);
  if (!decision) return spec;
  const td = readTypedDecisionSpec(decision);
  const firstOption = Object.keys(td.options)[0] ?? "yes";
  const existingNext = nextOf(decision);
  const after = existingNext[0] ?? null;
  const then = after ? [after] : [];

  let working: Spec = spec;
  const alloc = (base: string): string => {
    const id = freeStepId(working, base);
    working = { ...working, steps: [...working.steps, { id, kind: "capability" }] };
    return id;
  };
  const conditionId = alloc(`${decisionStepId}_branch`);
  const yesId = alloc("if_yes");
  const noId = alloc("if_no");

  const conditionStep: SpecStep = {
    id: conditionId,
    kind: "condition",
    title: "Route branch",
    expression: {
      path: `steps.${decisionStepId}.output.answer`,
      op: "eq",
      value: firstOption,
    },
    on_true: yesId,
    on_false: noId,
    next: [],
    binding: {},
  };
  const yesStep: SpecStep = {
    id: yesId,
    kind: "capability",
    title: "If yes",
    next: then,
    binding: { agent_work: true, inputs: { instructions: { from_input: "instructions" } } },
  };
  const noStep: SpecStep = {
    id: noId,
    kind: "capability",
    title: "If no",
    next: then,
    binding: { agent_work: true, inputs: { instructions: { from_input: "instructions" } } },
  };

  const steps = spec.steps.flatMap((s) => {
    if (s.id !== decisionStepId) return [s];
    return [{ ...s, next: [conditionId] }, conditionStep, yesStep, noStep];
  });
  return { ...spec, steps };
}

/** Update options on the decision step and keep paired condition's `true_value` in sync if renamed/removed. */
export function applyTypedDecisionUpdate(
  spec: Spec,
  decisionStepId: string,
  nextTd: TypedDecisionSpec,
  renamed?: { from: string; to: string },
): Spec {
  const paired = findPairedCondition(spec, decisionStepId);
  const optionKeys = Object.keys(nextTd.options);
  const steps = spec.steps.map((s) => {
    if (s.id === decisionStepId) {
      const binding = asObj(s.binding);
      const tdPayload: Obj = {
        question: nextTd.question,
        options: { ...nextTd.options },
      };
      if (nextTd.min_confidence !== undefined && Number.isFinite(nextTd.min_confidence)) {
        tdPayload.min_confidence = nextTd.min_confidence;
      }
      return { ...s, binding: { ...binding, typed_decision: tdPayload } };
    }
    if (paired && s.id === paired.id) {
      const currentVal = readConditionTrueValue(s, decisionStepId);
      let nextVal = currentVal;
      if (renamed && currentVal === renamed.from) {
        nextVal = renamed.to;
      } else if (currentVal && !optionKeys.includes(currentVal) && optionKeys.length > 0) {
        nextVal = optionKeys[0];
      }
      if (nextVal !== currentVal) {
        return {
          ...s,
          expression: {
            path: `steps.${decisionStepId}.output.answer`,
            op: "eq",
            value: nextVal,
          },
        };
      }
    }
    return s;
  });
  return { ...spec, steps };
}

/** Client-side mirror of `typed_decisions.step_problems` + paired condition target checks. */
export function validateTypedDecisionBranch(spec: Spec, decisionStepId: string): string[] {
  const step = spec.steps.find((s) => s.id === decisionStepId);
  if (!step) return [];
  const problems: string[] = [];
  const td = readTypedDecisionSpec(step);
  if (!td.question.trim()) problems.push("Question required");
  const keys = Object.keys(td.options);
  if (keys.length < 2) problems.push("At least 2 options required");
  if (keys.some((k) => !k.trim())) problems.push("Option key required");
  if (td.min_confidence !== undefined && (td.min_confidence < 0 || td.min_confidence > 1)) {
    problems.push("Confidence must be 0 to 1");
  }
  const inputs = asObj(asObj(step.binding).inputs);
  if (inputs.state === undefined || inputs.state === null || inputs.state === "") {
    problems.push("State input required");
  }
  const paired = findPairedCondition(spec, decisionStepId);
  if (paired) {
    const val = readConditionTrueValue(paired, decisionStepId);
    if (!val || !keys.includes(val)) problems.push("Pick a match option");
    const stepIds = new Set(spec.steps.map((s) => s.id));
    if (!paired.on_true || !stepIds.has(String(paired.on_true))) problems.push("Pick an If true step");
    if (!paired.on_false || !stepIds.has(String(paired.on_false))) problems.push("Pick an If false step");
  }
  return problems;
}

/** Build the compact generated branch snippet for the live preview panel. */
export function buildBranchPreviewSpec(spec: Spec, decisionStepId: string): {
  decision: SpecStep | null;
  condition: SpecStep | null;
} {
  const decision = spec.steps.find((s) => s.id === decisionStepId) ?? null;
  const condition = findPairedCondition(spec, decisionStepId);
  return { decision, condition };
}

function freeOptionKey(options: Record<string, string>): string {
  for (let n = 1; ; n += 1) {
    const candidate = `option_${n}`;
    if (!(candidate in options)) return candidate;
  }
}

export function TypedDecisionBranchEditor({
  step,
  spec,
  palette,
  dispatch,
  problems = [],
}: {
  step: SpecStep;
  spec: Spec;
  palette: Palette;
  dispatch: Dispatch<EditorAction>;
  problems?: Problem[];
}): React.JSX.Element {
  const td = useMemo(() => readTypedDecisionSpec(step), [step]);
  const optionEntries: TypedDecisionOptionRow[] = useMemo(
    () => Object.entries(td.options).map(([key, meaning]) => ({ key, meaning })),
    [td.options],
  );
  const paired = useMemo(() => findPairedCondition(spec, step.id), [spec, step.id]);
  const trueValue = useMemo(() => readConditionTrueValue(paired, step.id), [paired, step.id]);
  const validation = useMemo(() => validateTypedDecisionBranch(spec, step.id), [spec, step.id]);

  const targetChoices = useMemo(
    () => spec.steps.filter((s) => s.id !== step.id && s.id !== paired?.id),
    [spec.steps, step.id, paired?.id],
  );
  const onTrue = paired?.on_true ? String(paired.on_true) : "";
  const onFalse = paired?.on_false ? String(paired.on_false) : "";
  const preview = useMemo(() => buildBranchPreviewSpec(spec, step.id), [spec, step.id]);

  const commitTd = (nextTd: TypedDecisionSpec, renamed?: { from: string; to: string }) => {
    const nextSpec = applyTypedDecisionUpdate(spec, step.id, nextTd, renamed);
    dispatch({ type: "SET_SPEC", spec: nextSpec });
  };

  const labelFor = (id: string): string => {
    const found = spec.steps.find((s) => s.id === id);
    return found ? stepTitle(found, palette) : id || "—";
  };

  return (
    <div className="wf-td-editor" data-testid="wf-td-editor">
      <section className="wf-sec" data-testid="wf-sec-typed-decision">
        <div className="wf-sec-head">
          <h3 className="wf-sec-label">Typed decision</h3>
          <HelpTip
            label="Typed decision"
            text="A decision model picks one named option from the wired state, then the paired condition branches on its answer."
          />
        </div>
        <Editable>
          <label className="wf-field">
            <span className="wf-label">Question <span className="wf-req" aria-hidden>*</span></span>
            <textarea
              className="wf-text"
              rows={2}
              value={td.question}
              placeholder="What question does this decide?"
              aria-label="Decision question"
              data-testid="wf-td-question"
              data-user-text
              onChange={(e) => commitTd({ ...td, question: e.target.value })}
            />
          </label>

          <label className="wf-field">
            <span className="wf-label">Min confidence</span>
            <input
              className="wf-input wf-num"
              type="number"
              min={0}
              max={1}
              step={0.05}
              placeholder="0.8"
              aria-label="Minimum confidence"
              data-testid="wf-td-min-confidence"
              value={td.min_confidence === undefined ? "" : String(td.min_confidence)}
              onChange={(e) => {
                const raw = e.target.value.trim();
                if (!raw) {
                  const next = { ...td };
                  delete next.min_confidence;
                  commitTd(next);
                  return;
                }
                const num = Number(raw);
                if (Number.isFinite(num)) {
                  commitTd({ ...td, min_confidence: num });
                }
              }}
            />
          </label>

          <div className="wf-field" data-testid="wf-td-options">
            <div className="wf-row">
              <span className="wf-label">Options</span>
              <span className="wf-spacer" />
              <button
                type="button"
                className="wf-link wf-link-icon"
                data-testid="wf-td-add-option"
                onClick={() => {
                  const key = freeOptionKey(td.options);
                  commitTd({ ...td, options: { ...td.options, [key]: "" } });
                }}
              >
                <Plus size={12} weight="bold" aria-hidden /> Add option
              </button>
            </div>
            <ul className="wf-td-option-list">
              {optionEntries.map((row, index) => (
                <li key={index} className="wf-row wf-td-option-row" data-testid={`wf-td-option-row-${index}`}>
                  <input
                    className="wf-input wf-mono"
                    value={row.key}
                    aria-label={`Option ${index + 1} key`}
                    placeholder="key"
                    data-testid={`wf-td-option-key-${index}`}
                    data-user-text
                    onChange={(e) => {
                      const nextKey = e.target.value.replace(/\s+/g, "_");
                      if (!nextKey || (nextKey !== row.key && nextKey in td.options)) return;
                      const rebuilt: Record<string, string> = {};
                      for (const [k, v] of Object.entries(td.options)) {
                        rebuilt[k === row.key ? nextKey : k] = v;
                      }
                      commitTd({ ...td, options: rebuilt }, { from: row.key, to: nextKey });
                    }}
                  />
                  <input
                    className="wf-input"
                    value={row.meaning}
                    aria-label={`Option ${index + 1} meaning`}
                    placeholder="Meaning"
                    data-testid={`wf-td-option-meaning-${index}`}
                    data-user-text
                    onChange={(e) => {
                      commitTd({ ...td, options: { ...td.options, [row.key]: e.target.value } });
                    }}
                  />
                  <button
                    type="button"
                    className="wf-icon-btn"
                    aria-label={`Remove option ${index + 1}`}
                    data-testid={`wf-td-option-remove-${index}`}
                    disabled={optionEntries.length <= 2}
                    title={optionEntries.length <= 2 ? "At least 2 options required" : "Remove option"}
                    onClick={() => {
                      if (optionEntries.length <= 2) return;
                      const rebuilt = { ...td.options };
                      delete rebuilt[row.key];
                      commitTd({ ...td, options: rebuilt });
                    }}
                  >
                    <Trash size={13} weight="bold" aria-hidden />
                  </button>
                </li>
              ))}
            </ul>
          </div>
          <FieldError problems={problems} field="binding" />
        </Editable>
      </section>

      <section className="wf-sec" data-testid="wf-td-branch-section">
        <div className="wf-sec-head">
          <h3 className="wf-sec-label">Branch routing</h3>
          <HelpTip
            label="Branch routing"
            text="Paired condition checks steps.<id>.output.answer == match option and routes to on_true or on_false."
          />
          <span className="wf-spacer" />
          {paired ? (
            <button
              type="button"
              className="wf-link"
              data-testid="wf-td-open-condition"
              onClick={() => dispatch({ type: "SELECT", id: paired.id })}
            >
              Open condition
            </button>
          ) : null}
        </div>
        <Editable>
          {paired ? (
            <>
              <label className="wf-field">
                <span className="wf-label">Match option</span>
                <select
                  className="wf-select"
                  aria-label="Match option for on_true"
                  data-testid="wf-td-true-value"
                  value={trueValue}
                  onChange={(e) => {
                    const nextSpec = updatePairedCondition(spec, step.id, paired.id, {
                      trueValue: e.target.value,
                    });
                    dispatch({ type: "SET_SPEC", spec: nextSpec });
                  }}
                >
                  <option value="" disabled>Choose option…</option>
                  {optionEntries.map((opt) => (
                    <option key={opt.key} value={opt.key}>{opt.key}</option>
                  ))}
                </select>
              </label>

              <label className="wf-field">
                <span className="wf-label">If true</span>
                <span className="wf-row">
                  <select
                    className="wf-select"
                    aria-label="If true target"
                    data-testid="wf-td-on-true"
                    value={onTrue}
                    onChange={(e) => {
                      const nextSpec = updatePairedCondition(spec, step.id, paired.id, {
                        onTrue: e.target.value,
                      });
                      dispatch({ type: "SET_SPEC", spec: nextSpec });
                    }}
                  >
                    <option value="" disabled>Choose step…</option>
                    {targetChoices.map((t) => (
                      <option key={t.id} value={t.id}>{stepTitle(t, palette)} ({t.id})</option>
                    ))}
                  </select>
                  {onTrue ? (
                    <button
                      type="button"
                      className="wf-chip wf-chip-action"
                      data-testid="wf-td-jump-true"
                      title="Open If true step"
                      onClick={() => dispatch({ type: "SELECT", id: onTrue })}
                    >
                      Open
                    </button>
                  ) : null}
                </span>
              </label>

              <label className="wf-field">
                <span className="wf-label">If false</span>
                <span className="wf-row">
                  <select
                    className="wf-select"
                    aria-label="If false target"
                    data-testid="wf-td-on-false"
                    value={onFalse}
                    onChange={(e) => {
                      const nextSpec = updatePairedCondition(spec, step.id, paired.id, {
                        onFalse: e.target.value,
                      });
                      dispatch({ type: "SET_SPEC", spec: nextSpec });
                    }}
                  >
                    <option value="" disabled>Choose step…</option>
                    {targetChoices.map((t) => (
                      <option key={t.id} value={t.id}>{stepTitle(t, palette)} ({t.id})</option>
                    ))}
                  </select>
                  {onFalse ? (
                    <button
                      type="button"
                      className="wf-chip wf-chip-action"
                      data-testid="wf-td-jump-false"
                      title="Open If false step"
                      onClick={() => dispatch({ type: "SELECT", id: onFalse })}
                    >
                      Open
                    </button>
                  ) : null}
                </span>
              </label>
            </>
          ) : (
            <button
              type="button"
              className="wf-link wf-link-icon"
              data-testid="wf-td-create-branch"
              onClick={() => dispatch({ type: "SET_SPEC", spec: attachPairedCondition(spec, step.id) })}
            >
              <GitBranch size={13} weight="bold" aria-hidden /> Add paired branch
            </button>
          )}
        </Editable>
      </section>

      <section className="wf-sec" data-testid="wf-td-branch-preview">
        <div className="wf-sec-head">
          <h3 className="wf-sec-label">Branch preview</h3>
          <HelpTip
            label="Branch preview"
            text="Live preview of the typed_decision step and its paired condition edges."
          />
        </div>
        <div className="wf-td-preview-box">
          <div className="wf-row" data-testid="wf-td-preview-summary">
            <span className="wf-chip wf-mono" data-user-text>{step.id}</span>
            <ArrowRight size={12} weight="bold" aria-hidden />
            <span className="wf-chip wf-mono" data-user-text>
              {paired ? `answer == "${trueValue || "?"}"` : "no branch"}
            </span>
          </div>
          {paired ? (
            <div className="wf-td-preview-arms" data-testid="wf-td-preview-arms">
              <div className="wf-row">
                <span className="wf-path-tag">Yes</span>
                <span className="wf-mono" data-user-text>{labelFor(onTrue)}</span>
              </div>
              <div className="wf-row">
                <span className="wf-path-tag">No</span>
                <span className="wf-mono" data-user-text>{labelFor(onFalse)}</span>
              </div>
            </div>
          ) : null}
          <details className="wf-td-preview-json">
            <summary className="wf-link">Spec JSON</summary>
            <pre className="wf-mono" data-testid="wf-td-preview-json" data-user-text>
              {JSON.stringify(preview, null, 2)}
            </pre>
          </details>
        </div>
      </section>

      {validation.length > 0 ? (
        <ul className="wf-problems" role="alert" data-testid="wf-td-validation">
          {validation.map((msg) => <li key={msg}>{msg}</li>)}
        </ul>
      ) : null}
    </div>
  );
}
