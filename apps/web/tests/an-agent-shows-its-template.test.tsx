// @vitest-environment happy-dom
/**
 * The Passport's Template chip (BOSSAPP-1564): which Agency template the agent is, why, and the
 * Confirm / Change / Unlink actions — clicked one by one, at 400, 768, 1280 and 1600px.
 */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";

import { installAgentWorldApi } from "./_helpers/agent-world-api";

vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }) }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const { TemplateChip, templateChip } = await import("../app/agents/passport-template");
const { toAgentTemplate } = await import("../lib/agent-world");
const CSS = readFileSync(resolve(__dirname, "../app/agents/agent-world.css"), "utf8");

type Wire = Record<string, unknown>;
const link = (over: Wire = {}): Wire => ({
  template_id: "agency_testing_api_tester", name: "API Tester", division_label: "Testing",
  status: "suggested", how: "auto", decided_by: "rule", confidence: 0.4,
  why: "4 templates fit the QA Lead role about equally; API Tester is the closest by name and mission.",
  in_catalogue: true, ...over,
});
const SUGGESTED: Wire = {
  project_id: "p1", role_key: "qa", enabled: true, state: "suggested", template: link(), links: [link()],
  candidates: [
    { template_id: "agency_testing_api_tester", name: "API Tester", division_label: "Testing", score: 0.3 },
    { template_id: "agency_testing_test_automation_engineer", name: "Test Automation Engineer", division_label: "Testing", score: 0.28 },
  ],
  unlinked: null, none_reason: null,
};

let root: Root | null = null;
let host: HTMLElement | null = null;
afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  root = null; host = null;
  document.body.innerHTML = "";
  document.head.querySelectorAll("style[data-agw]").forEach((s) => s.remove());
  vi.unstubAllGlobals();
});
async function settle() {
  for (let i = 0; i < 10; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}
async function mount(width: number) {
  (window as unknown as { happyDOM: { setViewport: (v: { width: number; height: number }) => void } })
    .happyDOM.setViewport({ width, height: 900 });
  const style = document.createElement("style");
  style.dataset.agw = "";
  style.textContent = CSS;
  document.head.appendChild(style);
  host = document.createElement("div");
  host.className = "ag-passport-role";
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(<TemplateChip projectId="p1" actor="ceo" roleKey="qa" />));
  await settle();
}
const $ = (sel: string) => document.querySelector<HTMLElement>(sel);
async function click(el: HTMLElement | null) {
  expect(el).toBeTruthy();
  await act(async () => { el!.click(); });
  await settle();
}

/** The fake: GET answers `state`; PUT and DELETE answer what the API would after them. */
function api(state: Wire = SUGGESTED) {
  return installAgentWorldApi([(url, init, body) => {
    if (!url.includes("/v1/agents/qa/template")) return undefined;
    const method = (init.method ?? "GET").toUpperCase();
    if (method === "PUT") {
      const picked = SUGGESTED.candidates as Wire[];
      const c = picked.find((x) => x.template_id === body?.template_id) ?? picked[0];
      const t = link({ template_id: c.template_id, name: c.name, status: "linked", how: "operator",
                       decided_by: "person", confidence: 1, why: "Chosen by ceo." });
      return Response.json({ ...SUGGESTED, state: "linked", template: t, links: [t] });
    }
    if (method === "DELETE") {
      return Response.json({ ...SUGGESTED, state: "unlinked", template: null, links: [],
                             unlinked: { by: "ceo", reason: "unlinked in the console" } });
    }
    return Response.json(state);
  }]);
}

describe("the chip says which template the agent is, and why", () => {
  it("words each state from the API, the reason in the tooltip", () => {
    expect(templateChip(toAgentTemplate(SUGGESTED))).toMatchObject({ label: "Suggested · API Tester", tone: "warn" });
    const linked = toAgentTemplate({ ...SUGGESTED, state: "linked",
                                     template: link({ status: "linked", decided_by: "model", why: "Its mission is the closest." }) });
    const chip = templateChip(linked);
    expect(chip.label).toBe("Template · API Tester");
    expect(chip.tip).toContain("Its mission is the closest.");
    expect(chip.tip).toContain("decision model");
    expect(chip.tip).toContain("grants nothing");
    expect(templateChip(toAgentTemplate({ state: "none", none_reason: "No Agency template was written for the CTO role." })))
      .toMatchObject({ label: "No template", tip: "No Agency template was written for the CTO role." });
    expect(templateChip(toAgentTemplate({ state: "unlinked" })).tip).toContain("will not link one again");
  });

  it("is hidden when the install switched template links off", async () => {
    api({ ...SUGGESTED, enabled: false });
    await mount(1280);
    expect($('[data-testid="ag-template-chip"]')).toBeNull();
  });
});

describe.each([400, 768, 1280, 1600])("at %ipx", (width) => {
  it("shows the chip with a phosphor icon, a truncating label and its reason", async () => {
    api();
    await mount(width);
    const chip = $('[data-testid="ag-template-chip"]')!;
    expect(chip).toBeTruthy();
    expect(chip.dataset.state).toBe("suggested");
    expect(chip.className).toContain("ag-chip-warn");
    expect(chip.querySelector("svg")).toBeTruthy();
    expect(chip.querySelector(".ag-trunc")?.textContent).toBe("Suggested · API Tester");
    expect(chip.title).toContain("closest by name and mission");
    // It sits in the role line, which wraps rather than overflowing a phone.
    expect(getComputedStyle(host!).flexWrap).toBe("wrap");
  });

  it("Confirm links the suggestion, click by click", async () => {
    const { calls } = api();
    await mount(width);
    await click($('[data-testid="ag-template-chip"]'));
    expect($('[data-testid="ag-template-menu"]')).toBeTruthy();
    await click($('[data-testid="ag-template-confirm"]'));
    const put = calls.find((c) => c.method === "PUT");
    expect(put?.body).toMatchObject({ project_id: "p1", actor: "ceo", template_id: "agency_testing_api_tester" });
    expect($('[data-testid="ag-template-chip"]')?.dataset.state).toBe("linked");
    expect($('[data-testid="ag-template-chip"] .ag-trunc')?.textContent).toBe("Template · API Tester");
    expect($('[data-testid="ag-template-menu"]')).toBeNull();
  });

  it("Change picks another plausible template, and Unlink removes it", async () => {
    const { calls } = api();
    await mount(width);
    await click($('[data-testid="ag-template-chip"]'));
    await click($('[data-testid="ag-template-pick-agency_testing_test_automation_engineer"]'));
    expect(calls.filter((c) => c.method === "PUT").at(-1)?.body?.template_id).toBe("agency_testing_test_automation_engineer");
    expect($('[data-testid="ag-template-chip"] .ag-trunc')?.textContent).toBe("Template · Test Automation Engineer");

    await click($('[data-testid="ag-template-chip"]'));
    await click($('[data-testid="ag-template-unlink"]'));
    const del = calls.find((c) => c.method === "DELETE");
    expect(del?.url).toContain("/v1/agents/qa/template?project_id=p1");
    expect($('[data-testid="ag-template-chip"]')?.dataset.state).toBe("unlinked");
    expect($('[data-testid="ag-template-chip"] .ag-trunc')?.textContent).toBe("No template");
  });
});
