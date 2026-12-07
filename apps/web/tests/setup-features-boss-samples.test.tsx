// @vitest-environment happy-dom
/**
 * Setup › Features › BOSS samples (sample setup wireframes G11): the switch reads the org's value
 * from the Library list (boss_samples), On/Off sends PUT /v1/settings/boss_samples through
 * /api/setup (op boss_samples), and the new value is read back — it stays after a reload.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../components/gated", () => ({
  GatedButton: ({ permission: _p, ...rest }: Record<string, unknown>) => React.createElement("button", rest),
}));
vi.mock("../app/setup/parts", () => ({ toast: vi.fn() }));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const { FeaturesRow } = await import("../app/setup/features-row");

let stored = "on";
let writes: Record<string, unknown>[] = [];

function fakeFetch(input: unknown, init?: RequestInit): Promise<Response> {
  const url = new URL(String(input), "http://console.test");
  if ((init?.method ?? "GET").toUpperCase() === "GET") {
    return Promise.resolve(Response.json({ items: [], projects: [], boss_samples: stored === "on" }));
  }
  const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
  writes.push({ path: url.pathname, ...body });
  if (body.op === "boss_samples") stored = String(body.value);
  return Promise.resolve(Response.json({ key: "boss_samples", value: stored, source: "org" }));
}

let root: Root | null = null;
let host: HTMLElement | null = null;
const settle = async () => { for (let i = 0; i < 10; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 0)); }); };
async function mount() {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(<FeaturesRow projectId="p1" />));
  await settle();
}
const $ = (sel: string) => host!.querySelector<HTMLElement>(sel);

beforeEach(() => { stored = "on"; writes = []; vi.stubGlobal("fetch", vi.fn(fakeFetch)); });
afterEach(() => { act(() => root?.unmount()); host?.remove(); vi.unstubAllGlobals(); });

describe("BOSS samples switch", () => {
  it("is on by default, turns off through the settings route, and stays off after a reload", async () => {
    await mount();
    expect($('[data-testid="su-boss-samples-on"]')?.getAttribute("aria-checked")).toBe("true");
    await act(async () => { $('[data-testid="su-boss-samples-off"]')!.click(); });
    await settle();
    expect(writes).toEqual([{ path: "/api/setup", op: "boss_samples", project_id: "p1", value: "off" }]);
    expect($('[data-testid="su-boss-samples-off"]')?.getAttribute("aria-checked")).toBe("true");
    expect($('[data-testid="su-boss-samples-line"]')?.textContent).toContain("Hidden");
    act(() => root?.unmount());
    host?.remove();
    await mount();
    expect($('[data-testid="su-boss-samples-off"]')?.getAttribute("aria-checked")).toBe("true");
  });
});
