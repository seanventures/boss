// @vitest-environment happy-dom
/**
 * UI RE-WALK 2 (main f9e5b81c8): the start form's layout (M-2), Infra Fleet's one app count (M-9)
 * and Add a project › More ways' cut items (M-11). Rules on the stylesheet are checked as rules,
 * since the test DOM lays nothing out; behaviour is checked on the components.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it } from "vitest";

import { stepWords, timelineOf } from "../app/workflows/compose-plan";
import { appsTitle } from "../app/infra/infra-home";
import { parseFleet } from "../lib/infra-view";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const { FileUpload } = await import("../app/workflows/new-project-composer");

const css = (rel: string) => readFileSync(join(__dirname, "..", rel), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
const block = (source: string, at: string) => {
  const start = source.indexOf(at);
  expect(start, at).toBeGreaterThan(-1);
  let depth = 0;
  for (let i = source.indexOf("{", start); i < source.length; i++) {
    if (source[i] === "{") depth++;
    if (source[i] === "}" && --depth === 0) return source.slice(start, i + 1);
  }
  return "";
};

describe("M-2 · the workflow start form at 1680 / 1280 / 768 / 400", () => {
  const compose = css("app/workflows/compose.css");
  it("a workflow's own form gives the plan the wider column (1680, 1280)", () => {
    expect(compose).toMatch(/\.np\[data-mode="form"\] \.np-body \{ grid-template-columns: minmax\(0, 1fr\) minmax\(0, 1\.25fr\); \}/);
  });
  it("at 1080 px and under (768 included) the panes stack, so the rail is never a strip", () => {
    const tablet = block(compose, "@media (max-width: 1080px)");
    expect(tablet).toMatch(/\.np-body, \.np\[data-mode="form"\] \.np-body \{ grid-template-columns: minmax\(0, 1fr\); \}/);
    // The phone rules (400) still come after, and stack too.
    expect(compose.indexOf("@media (max-width: 1080px)")).toBeLessThan(compose.indexOf("@media (max-width: 720px)"));
  });
  it("the rail sizes its rows by its own width: narrow, the agent goes under the step", () => {
    expect(compose).toMatch(/\.np-plan \{ container-type: inline-size; \}/);
    const narrow = block(compose, "@container (max-width: 380px)");
    expect(narrow).toMatch(/\.np-timeline li \{ grid-template-columns: 1\.47368rem minmax\(0, 1fr\)/);
    expect(narrow).toMatch(/\.np-timeline li > \.np-who \{ grid-column: 2; white-space: normal; \}/);
  });
  it("a step with no label is said in words, never its raw key", () => {
    expect(stepWords("investigate_incident")).toBe("Investigate incident");
    const t = timelineOf({ steps: [{ id: "investigate_incident", kind: "capability" } as never], mode: "new" });
    expect(t[0].name).toBe("Investigate incident");
  });
  it("the file field is the console's button with an icon, not the browser's bare Choose File", async () => {
    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => { root.render(<FileUpload id="f1" name="" onFile={() => {}} />); });
    const input = host.querySelector("#f1") as HTMLInputElement;
    expect(input.type).toBe("file");
    expect(input.className).toContain("sr-only");
    const label = host.querySelector('label[for="f1"]')!;
    expect(label.className).toContain("np-btn");
    expect(label.querySelector("svg")).not.toBeNull();
    expect(label.textContent).toContain("Choose file");
    await act(async () => { root.render(<FileUpload id="f1" name="lumen-pay.yaml" onFile={() => {}} />); });
    expect(host.querySelector('label[for="f1"]')!.textContent).toContain("Replace");
    act(() => root.unmount());
    host.remove();
  });
});

describe("M-9 · Infra Fleet: one counting rule for apps", () => {
  it("the header reads the racks' count, with this project's share in its tooltip", () => {
    const f = parseFleet({ counts: { ready: 1, apps: 18, apps_here: 0 } });
    expect(f.counts.apps).toBe(18);
    expect(f.counts.appsHere).toBe(0);
    expect(appsTitle(18, 0)).toBe("On the machines shown: 0 in this project, 18 in your other projects");
    expect(appsTitle(2, 2)).toBe("Apps on the machines shown");
    // An older server without apps_here: its apps are all this project's.
    expect(parseFleet({ counts: { apps: 3 } }).counts.appsHere).toBe(3);
  });
});

describe("M-11 · Add a project › More ways never cuts an item", () => {
  it("its items wrap and carry their full text as a tooltip", () => {
    const add = css("app/start-project/add-project.css");
    expect(add).toMatch(/\.npx-ways > \.npx-opt \{ flex-wrap: wrap;/);
    expect(add).toMatch(/\.npx-ways > \.npx-opt b, \.npx-ways > \.npx-opt small \{ white-space: normal; overflow: visible;/);
    const src = readFileSync(join(__dirname, "..", "app/start-project/add-project.tsx"), "utf8");
    for (const id of ["ap-way-blank", "ap-way-kg", "ap-way-presets", "ap-way-plan"]) {
      expect(src).toMatch(new RegExp(`data-testid="${id}" title="[^"]+"`));
    }
    expect(src).toContain('title="Knowledge-graph project · type, description"');
  });
});
