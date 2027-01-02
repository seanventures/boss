// @vitest-environment happy-dom
/**
 * A STEADY CONSOLE (console-no-jank, 2027-01-02). The operator watched recordings of the console:
 * "many screens just show loading, and content shakes" as panels arrive. Fixed as classes:
 *
 *   * a loading placeholder holds its room from the first frame and is only SEEN after 200 ms, so a
 *     fast answer never flashes a skeleton (app/no-jank.css, `data-skeleton` on every shared one);
 *   * the console's web fonts never swap in under text that is already on screen (display=optional:
 *     a font that is not ready at first paint is used from the next page, not mid-page);
 *   * a poll that reads the same answer again draws nothing again: the data it hands the screen is
 *     the same object, so lists do not re-render, re-sort or remount every cadence.
 *
 * The browser-side measure is tests/e2e/layout_stability (CLS per key page, in the core smoke).
 * Breaks if a shared placeholder loses `data-skeleton`, the reveal stops holding room (display:
 * none) or loses its delay, a global stylesheet imports a font with display=swap, or an unchanged
 * poll hands the screen a new object.
 */
import fs from "node:fs";
import path from "node:path";
import React, { act } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { mount, settle, unmount } from "./_helpers/live-render";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/",
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const WEB = path.resolve(__dirname, "..");
const read = (rel: string) => fs.readFileSync(path.join(WEB, rel), "utf8");

describe("a loading placeholder holds its room and is not seen for the first 200 ms", () => {
  const css = read("app/no-jank.css");

  it("reveals [data-skeleton] after 200 ms with visibility, never display (the room stays held)", () => {
    const rule = css.slice(css.indexOf("[data-skeleton] {"), css.indexOf("}", css.indexOf("[data-skeleton] {")));
    expect(rule).toMatch(/animation:\s*boss-skeleton-reveal\s+0s\s+linear\s+200ms\s+both/);
    const frames = css.slice(css.indexOf("@keyframes boss-skeleton-reveal"));
    expect(frames).toMatch(/from\s*\{\s*visibility:\s*hidden;\s*\}/);
    expect(frames).toMatch(/to\s*\{\s*visibility:\s*visible;\s*\}/);
    expect(css).not.toMatch(/\[data-skeleton\][^{]*\{[^}]*display:\s*none/);
  });

  it("is loaded on every page (the root layout imports it)", () => {
    expect(read("app/layout.tsx")).toContain('import "./no-jank.css";');
  });

  it.each([
    ["app/projects/kit.tsx", 'data-testid="px-loading" data-skeleton'],
    ["app/infra/kit.tsx", "data-testid={testId} data-skeleton"],
    ["app/projects/nav.tsx", 'aria-label="Loading projects" data-skeleton'],
    ["app/knowledge/kg-states.tsx", 'data-testid="kg-loading" aria-busy="true" data-skeleton'],
    ["app/knowledge/kg-states.tsx", 'data-testid="kg-canvas-loading" aria-busy="true" data-skeleton'],
  ])("the shared placeholder in %s carries data-skeleton", (file, marker) => {
    expect(read(file)).toContain(marker);
  });

  it("the project pages' Loading renders one data-skeleton box with its reserved rows", async () => {
    await mount(<Loading rows={3} />);
    const box = document.querySelector<HTMLElement>("[data-testid=px-loading]");
    expect(box?.hasAttribute("data-skeleton")).toBe(true);
    const rows = [...(box?.querySelectorAll<HTMLElement>(".px-skel") ?? [])];
    expect(rows).toHaveLength(3);
    for (const r of rows) expect(Number.parseInt(r.style.minHeight, 10)).toBeGreaterThan(0);
    unmount();
  });
});

describe("fonts load without a shift", () => {
  it.each(["app/globals.css", "app/design-system.css", "components/v2/tokens.css"])(
    "%s imports its web fonts with display=optional, never swap", (file) => {
      const imports = read(file).match(/@import url\([^)]*fonts\.googleapis\.com[^)]*\)/g) ?? [];
      expect(imports.length).toBeGreaterThan(0);
      for (const i of imports) {
        expect(i).toContain("display=optional");
        expect(i).not.toContain("display=swap");
      }
    });
});

const cache = await import("../lib/px-cache");
const { usePxRead, answerSignature } = await import("../lib/project-experience");
const { notifyChanged } = await import("../app/changed");
const { Loading } = await import("../app/projects/kit");

describe("an unchanged poll draws nothing again", () => {
  const URL_ = "/api/boss/v1/projects/summary?no-jank=1";

  let body: unknown = { items: [{ id: "a", name: "Alpha" }, { id: "b", name: "Beta" }] };
  let calls = 0;
  beforeEach(() => {
    calls = 0;
    cache.resetPxCache();
    window.sessionStorage.clear();
    cache.setPxCacheScope("prn_operator");
    vi.stubGlobal("fetch", vi.fn(async () => {
      calls += 1;
      return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
    }));
  });
  afterEach(() => { unmount(); vi.unstubAllGlobals(); });

  it("keeps the same data object (and parses nothing) when the answer is the same JSON", async () => {
    const seen: unknown[] = [];
    const parse = vi.fn((raw: unknown) => ({ ...(raw as object) }));
    function Reader() {
      const r = usePxRead(URL_, parse, { everyMs: 60_000 });
      if (r.data && seen[seen.length - 1] !== r.data) seen.push(r.data);
      return <span data-testid="r">{r.state}</span>;
    }
    await mount(<Reader />);
    expect(calls).toBe(1);
    expect(seen).toHaveLength(1);
    const parsedOnce = parse.mock.calls.length;

    await act(async () => { notifyChanged("test"); });
    await settle();
    expect(calls).toBe(2);
    expect(seen).toHaveLength(1);                        // the very same object on screen
    expect(parse.mock.calls.length).toBe(parsedOnce);    // and no parse for an identical answer

    body = { items: [{ id: "a", name: "Alpha" }] };      // a real change is drawn
    await act(async () => { notifyChanged("test"); });
    await settle();
    expect(calls).toBe(3);
    expect(seen).toHaveLength(2);
  });

  it("an answer's signature is its JSON, and nothing for what cannot be serialised", () => {
    expect(answerSignature({ a: 1 })).toBe('{"a":1}');
    expect(answerSignature(undefined)).toBeNull();
    const loop: Record<string, unknown> = {}; loop.self = loop;
    expect(answerSignature(loop)).toBeNull();
  });
});
