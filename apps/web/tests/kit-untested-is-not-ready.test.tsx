// @vitest-environment happy-dom
/**
 * Ready means a test passed (tester K8, K21). An ability that is set up and held but has never
 * passed a test is `Not tested`, its one button is Test, it is not counted as ready, and Test all
 * runs it. Every press says what happened: a card's Test toasts its result, Turn on toasts.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { $, cleanup, click, render } from "./_helpers/kit-render";
import { ability, clone, installKitApi, KITS } from "./_helpers/kit-api";

vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }) }));
const { KitHome } = await import("../app/skills/kit-home");
const { PILL, BUTTON, kitSummary } = await import("../app/skills/kit-copy");
const { ACTION_OF } = await import("../app/skills/ability-card");

const said: string[] = [];
window.addEventListener("boss:toast", (e) => said.push((e as CustomEvent<{ message: string }>).detail.message));
afterEach(() => { cleanup(); vi.unstubAllGlobals(); said.length = 0; window.history.replaceState(null, "", "/"); });

describe("Not tested", () => {
  it("has its own words and its action is Test", () => {
    expect(PILL.untested).toBe("Not tested");
    expect(BUTTON.untested).toBe("Test");
    expect(ACTION_OF.untested).toBe("test");
  });

  it("a never-tested ability shows Not tested, is not counted ready, and its Test toasts the result", async () => {
    const kit = clone(KITS.fresh);
    const watch = ability(kit, "watch_health");
    watch.status = "untested"; watch.last_test = null;
    kit.ready = kit.abilities.filter((a) => a.status === "ready").length;
    const calls = installKitApi(kit);
    window.history.replaceState(null, "", "/?area=skills");
    await render(<KitHome projectId="p1" actor="ceo" />);
    const card = $('[data-testid="kit-card-watch_health"]')!;
    expect(card.querySelector('[data-testid="kit-pill"]')!.textContent).toBe("Not tested");
    expect($('[data-testid="kit-progress"]')!.textContent).toContain("1 not tested yet");
    expect($('[data-testid="kit-progress"]')!.textContent).toContain(`${kit.ready} ready`);
    await click('[data-testid="kit-action-watch_health"]');
    expect(calls.some((c) => c.body?.action === "test" && c.body?.ability === "watch_health")).toBe(true);
    expect(said).toContain("Test passed, ok");
  });

  it("the summary never counts never-tested as not ready (re-walk 5: '0 of 12 ready', none failing)", () => {
    const all = (st: string, k = 12) => Array.from({ length: k }, () => ({ status: st as never }));
    expect(kitSummary(all("untested"))).toMatchObject({ text: "12 not tested yet" });
    expect(kitSummary(all("untested")).text).not.toMatch(/0 .*ready|not ready/);
    expect(kitSummary(all("ready"))).toMatchObject({ text: "All 12 ready", tone: "green" });
    expect(kitSummary([...all("ready", 3), ...all("untested", 8), ...all("failing", 1)]))
      .toMatchObject({ text: "1 failing · 3 ready · 8 not tested yet", tone: "red" });
    expect(kitSummary([...all("setup", 2), ...all("unheld", 1)]).text).toBe("2 to set up · 1 not given to agents");
  });

  it("an all-untested kit reads '12 not tested yet · Test all', and Test all tests them", async () => {
    const kit = clone(KITS.fresh);
    for (const a of kit.abilities) { a.status = "untested"; a.last_test = null; }
    kit.ready = 0;
    const calls = installKitApi(kit);
    window.history.replaceState(null, "", "/?area=skills");
    await render(<KitHome projectId="p1" actor="ceo" />);
    expect($('[data-testid="kit-progress"]')!.textContent).toBe(`${kit.abilities.length} not tested yet`);
    expect($('[data-testid="kit-test-all"]')!.textContent).toContain("Test all");
    await click('[data-testid="kit-test-all"]');
    expect(calls.some((c) => c.method === "POST" && (c.body?.action === "test_all" || c.url.includes("test")))).toBe(true);
  });

  it("Turn on says so", async () => {
    const kit = clone(KITS.fresh);
    ability(kit, "render_docs").status = "off";
    installKitApi(kit);
    window.history.replaceState(null, "", "/?area=skills");
    await render(<KitHome projectId="p1" actor="ceo" />);
    await click('[data-testid="kit-action-render_docs"]');
    expect(said).toContain("Render docs on");
  });
});
