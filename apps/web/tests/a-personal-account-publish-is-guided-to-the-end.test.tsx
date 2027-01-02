// @vitest-environment happy-dom
/**
 * First-run blocker (2027-01): Publish to GitHub for a PERSONAL account never dead-ends.
 *
 * The engine's guide (GET …/github-repository/guide) is mocked through its states, and the sheet
 * walks them: cannot create → "Create helpdesk on GitHub" (github.com/new prefilled, private) and
 * "I created it, continue" → no access → the installation's configure page and the one line
 * → access granted (asked again when the person comes back to the tab; no timer) → published, into the
 * existing repo (create: false), on its own. At 375 and 1280 px; the CSS lets the guide wrap.
 * Synthetic accounts only.
 */
import fs from "node:fs";
import path from "node:path";
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { PublishGuide } from "../lib/local-first";

const OWNER = "demo-student";
const REPO = "helpdesk";
const NEW_URL = `https://github.com/new?owner=${OWNER}&name=${REPO}&visibility=private`;
const FIX_URL = "https://github.com/settings/installations/4242";

const asked: { created: boolean }[] = [];
const published: Record<string, unknown>[] = [];
let granted = false;

const guideOf = (over: Partial<PublishGuide>): PublishGuide => ({
  full_name: `${OWNER}/${REPO}`, state: "create_by_hand", words: "", instruction: "", via: null, new_repo_url: null,
  fix_url: null, owner_type: "User", tip: "For a personal account, choose “All repositories” when you install BOSS.", created: false, ...over,
});

vi.mock("../components/identity/identity-provider", () => ({
  useGuardedCall: () => async (_reason: string, call: () => Promise<unknown>) => call(),
}));
vi.mock("../app/start-project/import-repo", () => ({ useRegistry: () => ({ registry: null }) }));
vi.mock("../lib/add-project", async (original) => {
  const real = await original<typeof import("../lib/add-project")>();
  return { ...real, addProjectApi: { ...real.addProjectApi,
    checkRepo: async (_p: string, owner: string, repo: string) => ({
      ok: false, full_name: `${owner}/${repo}`, reason: "personal_account", exists: false, owner_type: "User",
      words: `${owner} is a personal GitHub account, and a GitHub App cannot create repositories in one.` }) } };
});
vi.mock("../lib/local-first", async (original) => {
  const real = await original<typeof import("../lib/local-first")>();
  return { ...real, localFirstApi: { ...real.localFirstApi,
    guide: async (_p: string, q: { created: boolean }) => {
      asked.push({ created: q.created });
      if (!q.created) return guideOf({ state: "create_by_hand", new_repo_url: NEW_URL,
        words: "BOSS can't create repositories in demo-student: a personal GitHub account.",
        instruction: "Create demo-student/helpdesk on GitHub (private, empty: no README), then come back." });
      if (!granted) return guideOf({ state: "needs_access", created: true, fix_url: FIX_URL,
        instruction: "On that page, under Repository access, add helpdesk to boss-demo App's access and press Save.",
        words: "boss-demo App can't see demo-student/helpdesk yet: it is installed for selected repositories only." });
      return guideOf({ state: "ready", created: true, via: "the boss-demo App", words: "BOSS reaches it." });
    },
    publish: async (_p: string, body: Record<string, unknown>) => {
      published.push(body);
      return { ok: true, data: { project_id: "p1", status: "published", full_name: `${OWNER}/${REPO}`, steps: [
        { key: "push", ok: true, words: "Pushed 1 branch(es)." }], words: `Published to ${OWNER}/${REPO}.` } };
    } } };
});

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const { PublishSheet } = await import("../app/projects/publish-sheet");

let root: Root | null = null;
let host: HTMLElement | null = null;
const wait = (ms: number) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });
const settle = async () => { for (let i = 0; i < 8; i += 1) await wait(0); };
const $ = (id: string) => document.querySelector<HTMLElement>(`[data-testid="${id}"]`);

async function render(width: number) {
  (window as { innerWidth: number }).innerWidth = width;
  host = document.createElement("div");
  host.style.width = `${width}px`;
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(
    <PublishSheet projectId="p1" prefill={`${OWNER}/${REPO}`} onClose={() => undefined} onDone={() => undefined}
                  local={{ project_id: "p1", local: true, full_name: "local/helpdesk", branches: ["main"], open_change_sets: 0 }} />));
  await wait(450);      // the sheet's check waits 400 ms for typing to stop
  await settle();
}

beforeEach(() => { asked.length = 0; published.length = 0; granted = false; });
afterEach(() => { act(() => root?.unmount()); host?.remove(); document.body.innerHTML = ""; });

describe("Publish to a personal GitHub account, guided", () => {
  for (const width of [375, 1280]) {
    it(`walks cannot create → created by hand → no access → access granted → published at ${width} px`, async () => {
      await render(width);
      // cannot create: one click to GitHub's new-repository page, prefilled and private
      expect($("publish-guide")?.getAttribute("data-state")).toBe("create_by_hand");
      const create = $("publish-guide-create") as HTMLAnchorElement;
      expect(create.getAttribute("href")).toBe(NEW_URL);
      expect(create.getAttribute("target")).toBe("_blank");
      expect($("publish-guide-tip")?.textContent).toContain("All repositories");
      expect(published).toEqual([]);
      // created by hand → BOSS can't see it: the configure page and the one line
      await act(async () => { $("publish-guide-created")!.click(); });
      await settle();
      expect(asked.at(-1)).toEqual({ created: true });
      expect($("publish-guide")?.getAttribute("data-state")).toBe("needs_access");
      expect(($("publish-guide-fix") as HTMLAnchorElement).getAttribute("href")).toBe(FIX_URL);
      expect($("publish-guide-instruction")?.textContent).toContain("add helpdesk to boss-demo App's access");
      expect($("publish-guide-waiting")?.textContent).toContain("When you come back to this tab");
      // access granted on GitHub; the person comes back to the tab → asked again → published
      granted = true;
      await act(async () => { window.dispatchEvent(new Event("focus")); });
      await settle();
      expect(published).toEqual([{ owner: OWNER, repo: REPO, private: true, create: false }]);
      expect($("publish-done")?.textContent).toContain(`Published to ${OWNER}/${REPO}.`);
      expect($("publish-guide")).toBeNull();
    });
  }

  it("Check now asks again at once", async () => {
    await render(1280);
    await act(async () => { $("publish-guide-created")!.click(); });
    await settle();
    const before = asked.length;
    await act(async () => { $("publish-guide-check")!.click(); });
    await settle();
    expect(asked.length).toBe(before + 1);
    expect(published).toEqual([]);
  });

  it("uses no timer, and after 10 minutes a return to the tab no longer asks: Check now does", async () => {
    await render(1280);
    await act(async () => { $("publish-guide-created")!.click(); });
    await settle();
    const src = fs.readFileSync(path.resolve(__dirname, "../app/projects/publish-guide.tsx"), "utf8");
    expect(src).not.toMatch(/setInterval\(|setTimeout\(/);
    const real = Date.now;
    const later = real() + 11 * 60 * 1000;
    Date.now = () => later;
    try {
      const before = asked.length;
      await act(async () => { window.dispatchEvent(new Event("focus")); });
      await settle();
      expect(asked.length).toBe(before);
      expect($("publish-guide-waiting")?.textContent).toContain("Press Check now");
      await act(async () => { $("publish-guide-check")!.click(); });
      await settle();
      expect(asked.length).toBe(before + 1);
    } finally { Date.now = real; }
  });

  it("lets the guide shrink and wrap, so a phone never scrolls sideways", () => {
    const css = fs.readFileSync(path.resolve(__dirname, "../app/projects/publish.css"), "utf8");
    expect(css).toMatch(/\.pub-guide \{[^}]*min-width: 0[^}]*overflow-wrap: anywhere/);
    expect(css).toMatch(/\.pub-guide-row \{[^}]*flex-wrap: wrap/);
    expect(css).toMatch(/\.pub-guide-btn \{[^}]*max-width: 100%/);
  });
});
