// @vitest-environment happy-dom
/**
 * BOSSAPP-581 (JEV-0c): Visual typed_decision branching in Workflow Studio.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { EditorAction, EditorState, Spec } from "../lib/workflow-editor-types";
import { overBudget, paragraphs } from "./_helpers/copy-budget";

vi.mock("../lib/workflow-editor-types", async (orig) => {
  const real = await orig<typeof import("../lib/workflow-editor-types")>();
  return { ...real, fetchLibrary: vi.fn(async () => []) };
});

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const { Inspector } = await import("../app/workflows/editor/inspector/inspector");
const { StepPalette, paletteEntries } = await import("../app/workflows/editor/palette");
const { placeTypedDecisionBranch } = await import("../lib/workflow-blocks");
const { editorReducer } = await import("../lib/workflow-editor-store");
const {
  attachPairedCondition,
  findPairedCondition,
  validateTypedDecisionBranch,
} = await import("../app/workflows/typed-decision-branch-editor");
const { PALETTE, makeState, setValue, q } = await import("./_helpers/workflow-editor-fakes");

let root: Root | null = null;
let host: HTMLElement | null = null;

afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  document.body.innerHTML = "";
  root = null;
  host = null;
});

function apply(state: EditorState, ...actions: EditorAction[]): EditorState {
  return actions.reduce(editorReducer, state);
}

async function mountInspector(initial: EditorState) {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  let current = initial;
  const renderNow = async () => {
    await act(async () => {
      root!.render(
        <div className="wf-editor">
          <Inspector
            state={current}
            palette={PALETTE}
            dispatch={(action) => {
              current = editorReducer(current, action);
              root!.render(
                <div className="wf-editor">
                  <Inspector
                    state={current}
                    palette={PALETTE}
                    dispatch={dispatchLive}
                    projectId="p1"
                    actor="ceo"
                    onClose={() => {}}
                    refreshPalette={async () => {}}
                  />
                </div>,
              );
            }}
            projectId="p1"
            actor="ceo"
            onClose={() => {}}
            refreshPalette={async () => {}}
          />
        </div>,
      );
    });
  };
  const dispatchLive = (action: EditorAction) => {
    current = editorReducer(current, action);
    root!.render(
      <div className="wf-editor">
        <Inspector
          state={current}
          palette={PALETTE}
          dispatch={dispatchLive}
          projectId="p1"
          actor="ceo"
          onClose={() => {}}
          refreshPalette={async () => {}}
        />
      </div>,
    );
  };
  await renderNow();
  return {
    host: host!,
    getState: () => current,
  };
}

describe("palette and placement for typed_decision branches", () => {
  it("offers Typed decision in the Flow group of StepPalette", async () => {
    const entries = paletteEntries(PALETTE);
    const td = entries.find((e) => e.key === "typed-decision-branch");
    expect(td).toBeDefined();
    expect(td?.label).toBe("Typed decision");
    expect(td?.group).toBe("flow");
    expect(td?.item).toEqual({ typedDecisionBranch: true });

    const picked: unknown[] = [];
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    await act(async () => {
      root!.render(
        <div className="wf-editor">
          <StepPalette
            palette={PALETTE}
            onPick={(item) => picked.push(item)}
            onNewStep={() => {}}
            onEditStep={() => {}}
          />
        </div>,
      );
    });
    const btn = q<HTMLButtonElement>(host, "wf-pal-typed-decision-branch");
    expect(btn).not.toBeNull();
    await act(async () => { btn!.click(); });
    expect(picked).toEqual([{ typedDecisionBranch: true }]);
  });

  it("places a paired typed_decision + condition + yes/no arms via PLACE_TYPED_DECISION and supports undo", () => {
    const base: Spec = {
      entry_step: "intake",
      steps: [
        { id: "intake", kind: "capability", next: ["ship"], binding: { capability: "research", inputs: {} } },
        { id: "ship", kind: "capability", next: [], binding: { capability: "deploy", inputs: {} } },
      ],
    };
    const placed = apply(makeState(base), { type: "PLACE_TYPED_DECISION", at: 1 });
    expect(placed.selection).toBe("typed_decision");

    const byId = new Map(placed.spec.steps.map((s) => [s.id, s]));
    expect(byId.get("intake")?.next).toEqual(["typed_decision"]);
    expect(byId.get("typed_decision")?.next).toEqual(["typed_decision_branch"]);

    const cond = byId.get("typed_decision_branch")!;
    expect(cond.kind).toBe("condition");
    expect(cond.expression).toEqual({
      path: "steps.typed_decision.output.answer",
      op: "eq",
      value: "yes",
    });
    expect(cond.on_true).toBe("if_yes");
    expect(cond.on_false).toBe("if_no");
    expect(byId.get("if_yes")?.next).toEqual(["ship"]);
    expect(byId.get("if_no")?.next).toEqual(["ship"]);
    expect(placed.spec.input_schema).toBeDefined();

    // Undo restores the original 2-step linear workflow cleanly
    const undone = editorReducer(placed, { type: "UNDO" });
    expect(undone.spec.steps.map((s) => s.id)).toEqual(["intake", "ship"]);
  });

  it("places cleanly into an empty workflow spec", () => {
    const { spec, head, conditionId } = placeTypedDecisionBranch({ steps: [] }, -1);
    expect(head).toBe("typed_decision");
    expect(conditionId).toBe("typed_decision_branch");
    expect(spec.entry_step).toBe("typed_decision");
    expect(spec.steps.map((s) => s.id)).toEqual(["typed_decision", "typed_decision_branch", "if_yes", "if_no"]);
  });
});

describe("TypedDecisionBranchEditor in StepInspector", () => {
  it("edits question, options, synced key rename, match option, on_true/on_false targets, and live preview", async () => {
    const start = apply(makeState({ steps: [] }), { type: "PLACE_TYPED_DECISION", at: -1 });
    const { host: el, getState } = await mountInspector(start);

    expect(q(el, "wf-td-editor")).not.toBeNull();
    expect(q(el, "wf-td-validation")).toBeNull();

    // Edit question
    await act(async () => {
      setValue(q<HTMLTextAreaElement>(el, "wf-td-question")!, "Is this ticket a bug?");
    });
    const td1 = (getState().spec.steps[0].binding as { typed_decision: { question: string } }).typed_decision;
    expect(td1.question).toBe("Is this ticket a bug?");

    // Rename option 0 key from "yes" -> "bug" and verify paired condition's expression.value stays in sync
    await act(async () => {
      setValue(q<HTMLInputElement>(el, "wf-td-option-key-0")!, "bug");
    });
    const condAfterRename = findPairedCondition(getState().spec, "typed_decision")!;
    expect(condAfterRename.expression).toEqual({
      path: "steps.typed_decision.output.answer",
      op: "eq",
      value: "bug",
    });

    // Add a 3rd option and verify remove becomes enabled
    expect(q<HTMLButtonElement>(el, "wf-td-option-remove-0")!.disabled).toBe(true);
    await act(async () => { q<HTMLButtonElement>(el, "wf-td-add-option")!.click(); });
    expect(q(el, "wf-td-option-row-2")).not.toBeNull();
    expect(q<HTMLButtonElement>(el, "wf-td-option-remove-2")!.disabled).toBe(false);

    // Change match option to "no" and swap on_true / on_false targets
    await act(async () => { setValue(q<HTMLSelectElement>(el, "wf-td-true-value")!, "no"); });
    await act(async () => { setValue(q<HTMLSelectElement>(el, "wf-td-on-true")!, "if_no"); });
    await act(async () => { setValue(q<HTMLSelectElement>(el, "wf-td-on-false")!, "if_yes"); });

    const condUpdated = findPairedCondition(getState().spec, "typed_decision")!;
    expect(condUpdated.expression).toEqual({
      path: "steps.typed_decision.output.answer",
      op: "eq",
      value: "no",
    });
    expect(condUpdated.on_true).toBe("if_no");
    expect(condUpdated.on_false).toBe("if_yes");

    // Live branch preview reflects updated match value and targets
    expect(q(el, "wf-td-preview-summary")!.textContent).toContain('answer == "no"');
    expect(q(el, "wf-td-preview-arms")!.textContent).toContain("If no");
    expect(q(el, "wf-td-preview-arms")!.textContent).toContain("If yes");
    expect(q(el, "wf-td-preview-json")!.textContent).toContain('"on_true": "if_no"');

    // Copy budget compliance: <= 6 words per UI label and zero <p> elements
    expect(overBudget(el)).toEqual([]);
    expect(paragraphs(el)).toEqual([]);
  });

  it("can attach a paired condition branch onto a standalone typed_decision step", async () => {
    const standalone: Spec = {
      entry_step: "route",
      steps: [
        {
          id: "route",
          kind: "capability",
          next: [],
          binding: {
            typed_decision: {
              question: "Priority level?",
              options: { high: "Urgent", low: "Normal" },
            },
            inputs: { state: { from_input: "ticket" } },
          },
        },
      ],
    };
    const { host: el, getState } = await mountInspector({ ...makeState(standalone), selection: "route" });
    expect(q(el, "wf-td-create-branch")).not.toBeNull();
    await act(async () => { q<HTMLButtonElement>(el, "wf-td-create-branch")!.click(); });

    const paired = findPairedCondition(getState().spec, "route");
    expect(paired).not.toBeNull();
    expect(paired?.expression).toEqual({
      path: "steps.route.output.answer",
      op: "eq",
      value: "high",
    });
    expect(q(el, "wf-td-true-value")).not.toBeNull();

    // Idempotent attach helper
    const again = attachPairedCondition(getState().spec, "route");
    expect(again).toBe(getState().spec);
  });

  it("surfaces inline validation errors when question or state is missing", () => {
    const broken: Spec = {
      entry_step: "route",
      steps: [
        {
          id: "route",
          kind: "capability",
          next: [],
          binding: {
            typed_decision: { question: "", options: { only_one: "Solo" }, min_confidence: 1.5 },
            inputs: {},
          },
        },
      ],
    };
    const errs = validateTypedDecisionBranch(broken, "route");
    expect(errs).toContain("Question required");
    expect(errs).toContain("At least 2 options required");
    expect(errs).toContain("Confidence must be 0 to 1");
    expect(errs).toContain("State input required");
  });
});
