// @vitest-environment happy-dom
// @vitest-environment-options {"url": "http://console.test/?area=delivery_workflows&wf=my_flow"}

import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { readFileSync } from "node:fs";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { fakeWorkflowApi, type FakeApi } from "./_helpers/fake-workflow-api";
import { linear, PALETTE } from "./_helpers/canvas-fixtures";
import type { Palette, Spec, SpecStep } from "../lib/workflow-editor-types";

/**
 * THE ACCEPTANCE STEP IN THE WORKFLOW EDITOR (AA-L, BOSSAPP-1227; wireframe W3), click by click
 * over the whole editor: the real store, API client, save flow and inspector; only `fetch` is a
 * stand-in (_helpers/fake-workflow-api.ts), so every assertion about a write is the request the
 * console really sends.
 *
 *   - add it from the palette after a build; its panel opens with the profile defaults shown;
 *   - each control writes exactly the input the engine reads (mode, on_not_met, profile, file),
 *     and "default" writes nothing; Save publishes them;
 *   - placed with nothing before it that builds or deploys, the panel says so;
 *   - the check's "Add Acceptance" suggestion is one click, undoable, then saved;
 *   - an upgraded standard says "BOSS added Acceptance".
 */

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const { WorkflowEditor } = await import("../app/workflows/editor/workflow-editor");

const cap = (key: string, label: string, extra: Partial<Palette["capabilities"][number]> = {}) => ({
  key, label, summary: `${label} the work`, risk_tier: 1, required_inputs: [], optional_inputs: [], produces: [],
  skills: [], typical_minutes: 10, ...extra,
});
const ACC = cap("acceptance", "Acceptance", {
  summary: "Check the delivered work against the ticket, brief and PRD",
  optional_inputs: ["run_id", "preview_url", "deployment_id", "deployed_url", "mode", "budget_usd",
                    "budget_minutes", "on_not_met", "profile", "file"],
  produces: ["acceptance_check_id", "verdict", "open_gaps", "report_artifact_id"],
});
const WITH_ACCEPTANCE: Palette = {
  ...PALETTE,
  capabilities: [...PALETTE.capabilities.map((c) => (c.key === "preview" ? { ...c, produces: ["preview_url"] } : c)), ACC],
  agents: [...PALETTE.agents, { role_key: "acceptance_agent", name: "Assay", skills: [], mcp: [] }],
};
const OWN = { definition_id: "wfd_own", workflow_key: "my_flow", name: "My flow", is_catalogue: false, version: 3 };
const STANDARD = { definition_id: "wfd_std", workflow_key: "minor_feature", name: "Minor Feature",
                   is_catalogue: true, version: 4 };

let api: FakeApi;
let root: Root | null = null;
let host: HTMLElement | null = null;
const realClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");

function acceptanceAfter(spec: Spec, after: string): Spec {
  const steps = spec.steps.map((s) => ({ ...s }));
  const i = steps.findIndex((s) => s.id === after);
  const step: SpecStep = { id: "acceptance", kind: "capability", title: "Acceptance",
    binding: { capability: "acceptance", inputs: { run_id: { from_step: "build", field: "code_task_run_id" } } },
    next: steps[i].next, captain: "acceptance_agent", default_captain: "acceptance_agent" };
  steps[i] = { ...steps[i], next: ["acceptance"] };
  steps.splice(i + 1, 0, step);
  return { ...spec, steps };
}

beforeEach(() => {
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return (this as HTMLElement).classList?.contains("wf-lane-viewport") ? 4000 : 0; },
  });
  window.history.replaceState(null, "", "/?area=delivery_workflows&wf=my_flow");
  api = fakeWorkflowApi(WITH_ACCEPTANCE, [
    { ...OWN, spec: linear(4) },
    { ...STANDARD, spec: acceptanceAfter(linear(7), "preview"),
      standard: { modified: false, baseline_version: 4, changes: [], new_standard: null, boss_added: ["acceptance"] } },
  ]);
  vi.stubGlobal("fetch", vi.fn(api.fetch));
  try { window.localStorage.clear(); window.sessionStorage.clear(); } catch { /* none */ }
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await new Promise((r) => setTimeout(r, 0));
  act(() => root?.unmount());
  host?.remove();
  root = null; host = null;
  document.querySelectorAll(".wf-pop, .wf-tip").forEach((n) => n.remove());
  vi.unstubAllGlobals();
  if (realClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", realClientWidth);
  else delete (HTMLElement.prototype as { clientWidth?: number }).clientWidth;
});

async function settle(rounds = 8) {
  for (let i = 0; i < rounds; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}
async function mount(key = "my_flow") {
  act(() => root!.render(<WorkflowEditor projectId="prj_1" workflowKey={key} onBack={() => {}} onStart={() => {}}
                                         actor="ops@example.test" />));
  await settle();
}
const q = <E extends Element = HTMLElement>(sel: string) => document.querySelector<E>(sel) as E;
const byTest = (id: string) => q(`[data-testid="${id}"]`);
const node = (id: string) => q(`.wf-lane .wf-node[data-step-id="${id}"]`);
const click = (el: Element) => act(() => (el as HTMLElement).click());
const publishes = () => api.writes.filter((w) => w.action === "publish");
const pressed = (id: string) => byTest(id).getAttribute("aria-pressed");
const checked = (id: string) => byTest(id).getAttribute("aria-checked");
const savedAcceptance = () => {
  const spec = publishes().at(-1)!.spec as Spec;
  return spec.steps.find((s) => (s.binding as { capability?: string }).capability === "acceptance")!;
};

describe("adding and configuring the Acceptance step", () => {
  it("adds it after the build, opens its panel with the defaults, and every control writes one input", async () => {
    await mount();
    click(node("build"));
    expect(byTest("wf-pal-cap:acceptance").dataset.tip).toContain("Check the delivered work");
    click(byTest("wf-pal-cap:acceptance"));
    const added = q<HTMLElement>(".wf-lane .wf-node[data-selected='true']");
    expect(added.dataset.stepId).toBe("acceptance");
    // Its own glyph, distinct from every other step's.
    expect(added.querySelector("svg")).not.toBeNull();

    const panel = byTest("wf-sec-acceptance");
    expect(panel).not.toBeNull();
    expect(byTest("wf-acc-sources").textContent).toBe("TicketBriefPRD");
    // Profile defaults shown, nothing chosen yet.
    expect(pressed("wf-acc-mode-default")).toBe("true");
    expect(pressed("wf-acc-on-not-met-default")).toBe("true");
    expect(checked("wf-acc-profile-default")).toBe("true");
    expect(pressed("wf-acc-file-default")).toBe("true");
    expect(byTest("wf-acc-profiles").textContent).toContain("≤ $0.60 · 10 min");
    expect(byTest("wf-acc-profiles").textContent).toContain("≤ $1.50 · 20 min");
    expect(byTest("wf-acc-profiles").textContent).toContain("≤ $3.00 · 35 min");
    expect(byTest("wf-acc-note").textContent).toContain("Must come after a step that builds or deploys");
    expect(byTest("wf-acc-misplaced")).toBeNull();
    // Every control has an icon and a tooltip.
    for (const b of panel.querySelectorAll<HTMLButtonElement>("button")) {
      if (!b.closest(".wf-acc")) continue;
      expect(b.querySelector("svg"), b.textContent ?? "").not.toBeNull();
      expect(b.dataset.tip, b.textContent ?? "").toBeTruthy();
    }

    click(byTest("wf-acc-mode-static"));
    click(byTest("wf-acc-on-not-met-block"));
    click(byTest("wf-acc-profile-strict"));
    click(byTest("wf-acc-file-on_click"));
    expect(pressed("wf-acc-mode-static")).toBe("true");
    expect(pressed("wf-acc-mode-default")).toBe("false");
    expect(pressed("wf-acc-on-not-met-block")).toBe("true");
    expect(checked("wf-acc-profile-strict")).toBe("true");
    expect(checked("wf-acc-profile-default")).toBe("false");
    expect(pressed("wf-acc-file-on_click")).toBe("true");
    // The panel's settings are not drawn a second time as input rows.
    for (const name of ["mode", "on_not_met", "profile", "file"]) expect(byTest(`wf-input-${name}`)).toBeNull();

    click(byTest("wf-save"));
    await settle();
    expect(publishes()).toHaveLength(1);
    const step = savedAcceptance();
    expect((step.binding as { inputs: Record<string, unknown> }).inputs).toMatchObject(
      { mode: "static", on_not_met: "block", profile: "strict", file: "on_click" });
    const build = (publishes()[0].spec as Spec).steps.find((s) => s.id === "build")!;
    expect(build.next).toEqual(["acceptance"]);
  });

  it("goes back to the defaults by writing nothing, and Undo takes a choice back", async () => {
    await mount();
    click(node("build"));
    click(byTest("wf-pal-cap:acceptance"));
    click(byTest("wf-acc-profile-balanced"));
    click(byTest("wf-acc-mode-environment"));
    click(byTest("wf-acc-profile-default"));
    click(byTest("wf-acc-mode-default"));
    expect(checked("wf-acc-profile-default")).toBe("true");
    click(byTest("wf-acc-on-not-met-decide"));
    act(() => { document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "z", ctrlKey: true, bubbles: true })); });
    expect(pressed("wf-acc-on-not-met-default")).toBe("true");
    click(byTest("wf-save"));
    await settle();
    const inputs = (savedAcceptance().binding as { inputs?: Record<string, unknown> }).inputs ?? {};
    for (const name of ["mode", "on_not_met", "profile", "file"]) expect(name in inputs, name).toBe(false);
  });

  it("says so when nothing before it builds or deploys", async () => {
    await mount();
    click(node("research"));
    click(byTest("wf-pal-cap:acceptance"));
    expect(byTest("wf-acc-misplaced").textContent).toContain("move it after a Build, Preview or Deploy");
    expect(byTest("wf-acc-note")).toBeNull();
  });
});

describe("the check's suggestion", () => {
  it("adds the step the check suggests in one click, selects it, and Save publishes it", async () => {
    api.suggest = (spec) => (spec.steps.some((s) => (s.binding as { capability?: string }).capability === "acceptance")
      ? [] : [{ id: "add_acceptance", title: "Add Acceptance after Build", tip: "An agent runs it",
                step_id: "acceptance", spec: acceptanceAfter(spec, "build") }]);
    await mount();
    click(node("research"));
    click(byTest("wf-pal-cap:notify"));       // an edit, so the auto-check runs
    await act(async () => { await new Promise((r) => setTimeout(r, 700)); });
    await settle();
    const strip = byTest("wf-suggest-add_acceptance");
    expect(strip.textContent).toContain("Add Acceptance after Build");
    expect(strip.querySelector("svg")).not.toBeNull();
    click(byTest("wf-suggest-add_acceptance-apply"));
    expect(node("acceptance").dataset.selected).toBe("true");
    expect(byTest("wf-sec-acceptance")).not.toBeNull();
    await act(async () => { await new Promise((r) => setTimeout(r, 700)); });
    await settle();
    expect(byTest("wf-suggest-add_acceptance")).toBeNull();      // nothing more to suggest
    click(byTest("wf-save"));
    await settle();
    expect(savedAcceptance().captain).toBe("acceptance_agent");
  });

  it("Not now hides it and keeps that on the workflow", async () => {
    api.suggest = () => [{ id: "add_acceptance", title: "Add Acceptance after Build", tip: "t", step_id: "acceptance",
                           spec: acceptanceAfter(linear(4), "build") }];
    await mount();
    click(byTest("wf-pal-cap:notify"));
    await act(async () => { await new Promise((r) => setTimeout(r, 700)); });
    await settle();
    click(byTest("wf-suggest-add_acceptance-hide"));
    expect(byTest("wf-suggest-add_acceptance")).toBeNull();
    await settle();
    // Kept on the workflow, not only on this page.
    expect(api.writes.find((w) => w.act === "dismiss_suggestion")).toMatchObject(
      { action: "standard", definition_id: "wfd_own", suggestion: "add_acceptance" });
  });
});

describe("an upgraded standard", () => {
  it("says BOSS added Acceptance, with why", async () => {
    window.history.replaceState(null, "", "/?area=delivery_workflows&wf=minor_feature");
    await mount("minor_feature");
    const chip = byTest("wf-std-boss-added");
    expect(chip.textContent).toBe("BOSS added Acceptance");
    expect(chip.dataset.tip).toContain("never edited");
    expect(node("acceptance")).not.toBeNull();
  });
});

describe("the panel fits", () => {
  it("wraps its four-way choices two to a row and never overflows the drawer", () => {
    const css = readFileSync("app/workflows/inspector.css", "utf8");
    expect(css).toMatch(/\.wf-acc \.wf-seg\.wf-acc-seg \{[^}]*grid-template-columns: repeat\(2, minmax\(0, 1fr\)\)/);
    expect(css).toMatch(/\.wf-acc-prow \{[^}]*flex-wrap: wrap;[^}]*min-width: 0;/);
    // Only the console's tokens: no raw colours.
    const block = css.slice(css.indexOf(".wf-acc {"));
    expect(block).not.toMatch(/#[0-9a-fA-F]{3,6}\b|rgb\(/);
  });
});
