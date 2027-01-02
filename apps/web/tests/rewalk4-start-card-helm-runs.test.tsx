// @vitest-environment happy-dom
/**
 * RE-WALK 3 (main de8495457): the start card, Helm's read, Runs, "Learned so far" and Repo — each
 * gap held as a class:
 *
 *   Q-1  (P1) the Task card and what Start sends are always for the words in the box: a brief
 *        written from other words (scope the person deleted, a read still running, an answer
 *        that arrived after a newer edit) is never shown and never sent.
 *   Q-2  Helm's read has a visible deadline (READ_DEADLINE_S, the engine's READ_SECONDS): the
 *        card counts against it with a bar, and past it says Start uses the words.
 *   Q-3  the Agents chip and the panel it opens count steps from one source, and the panel opens
 *        in view (lib/open-in-view), wherever it is drawn.
 *   Q-4  a row's actions (↺ and ⇄) have a column that fits them, never spilling over PICKED.
 *   Q-5  Runs: "You" is never squeezed, and the step lane takes the row's whole width.
 *   Q-7  every Knowledge Graph read says raw run ids as words (lib/plain-ids, applied in the one
 *        name pass every graph read goes through).
 *   Q-12 the Repo tab's choices are the styled picker; no native select anywhere on the tab.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import React, { act } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

import { ProjectPage } from "../app/projects/project-page";
import { localizeNames } from "../lib/kg-view";
import {
  READ_DEADLINE_S, READ_GIVE_UP_MS, briefSource, cardStatus, currentBrief, readingPercent, readingWords, type Brief,
} from "../lib/new-work";
import { tidyIds } from "../lib/plain-ids";
import {
  FX_DEPLOYMENTS, FX_HEALTH, FX_KNOWLEDGE, FX_ONBOARDING, FX_OVERVIEW, FX_SETTINGS, FX_WORK, FX_WORK_PLAN,
} from "../lib/project-experience-fixtures";
import { chipWords, countsWords, type AgentsCard } from "../lib/start-card-agents";
import { mountAs, tid, unmount } from "./_helpers/multirepo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const read = (p: string) => readFileSync(join(__dirname, "..", p), "utf8");
const P = "helpdesk-dry-run";
const UNDERSTAND = `/v1/projects/${P}/work/understand`;
const START = `/v1/projects/${P}/work`;
const settle = async (n = 8) => { for (let i = 0; i < n; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); }); };
const press = async (el: Element | null) => { if (!el) throw new Error("nothing to press"); await act(async () => { (el as HTMLElement).click(); }); await settle(); };
const type = async (el: Element | null, value: string) => {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(el, value);
    (el as HTMLElement).dispatchEvent(new Event("input", { bubbles: true }));
  });
};
const wait = async (ms: number) => { await act(async () => { await new Promise((r) => setTimeout(r, ms)); }); await settle(); };

const WORDS = "walk-startcard: add a small React dashboard page that lists open tickets by priority";
const MORE = `${WORDS} with a filter by status and a count per queue on the home page`;
const brief = (title: string, what: string): Brief => ({
  title, what_changes: what, area: [{ path: "web/src/StatusChip.jsx", why: "status chip", new: true }],
  done_when: ["The page lists open tickets"], risk: { level: "low", why: "" }, added: [], open_questions: [],
});
const SCOPED = brief("Add dashboard page listing tickets by priority and queue", "Shown on the home page, with a filter by status and a count per queue.");
const PLAIN = brief("Add dashboard page listing tickets by priority", "A page that lists open tickets by priority.");
const understood = (b: Brief) => ({ status: "understood", brief: b, reply: "", ask: null, applied: [], settings: {},
                                    agent: { name: "Helm", role_key: "engineering_captain" }, graph: { indexed: true, files: 2 } });
const NO_MODEL = { status: "no_model", brief: null, reply: "I couldn't read it just now. Start uses your words as written.", why: "Helm took too long" };

type Held = { body: { text: string; brief: Brief | null }; answer: (v: unknown) => void };

/** The engine, with every Helm read held until the test answers it; Start's posts are kept. */
function engine() {
  const reads: Held[] = [];
  const starts: Record<string, unknown>[] = [];
  const json = (b: unknown, status = 200) => new Response(JSON.stringify(b), { status, headers: { "Content-Type": "application/json" } });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input instanceof Request ? input.url : input), "http://console.test");
    const method = (init?.method ?? "GET").toUpperCase();
    if (method === "POST" && url.pathname === UNDERSTAND) {
      return new Promise<Response>((resolve) => { reads.push({ body: JSON.parse(String(init?.body)), answer: (b) => resolve(json(b)) }); });
    }
    if (method === "POST" && url.pathname === START) { starts.push(JSON.parse(String(init?.body))); return json({ ok: true, run_id: "wfr_new" }); }
    if (method === "GET" && url.pathname === `/v1/projects/${P}/work/plan`) return json({ ...FX_WORK_PLAN });
    const m = url.pathname.match(/^\/v1\/projects\/([^/]+)\/(overview|work|knowledge|deployments|onboarding|settings|health)$/);
    if (method === "GET" && m) {
      const table: Record<string, unknown> = { overview: FX_OVERVIEW, work: FX_WORK, knowledge: FX_KNOWLEDGE, deployments: FX_DEPLOYMENTS,
                                                onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH };
      return json(table[m[2]]);
    }
    return json({ error: "not_found" }, 404);
  }));
  return { reads, starts };
}

async function openComposer() {
  window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&tab=work`);
  await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
  await settle(10);
  await press(tid("px-nw-bar-input"));
}
const answer = async (h: Held, body: unknown) => { await act(async () => { h.answer(body); }); await settle(); };
const card = () => tid("px-ub")!.getAttribute("data-state");
const title = () => tid("px-ub-v-title")?.textContent ?? null;

beforeEach(() => { window.history.replaceState(null, "", "/"); try { window.localStorage.clear(); } catch { /* none */ } });
afterEach(() => { unmount(); vi.unstubAllGlobals(); });

describe("Q-1: the Task card and Start follow the words in the box", () => {
  it("the rule: a brief is current only for the words it was written from (spacing aside)", () => {
    const src = briefSource("feature", MORE);
    expect(currentBrief({ brief: SCOPED, source: src, kind: "feature", text: MORE })).toBe(SCOPED);
    expect(currentBrief({ brief: SCOPED, source: src, kind: "feature", text: `  ${MORE.replace(/ /g, "  ")}\n` })).toBe(SCOPED);
    expect(currentBrief({ brief: SCOPED, source: src, kind: "feature", text: WORDS })).toBeNull();
    expect(currentBrief({ brief: SCOPED, source: src, kind: "bug", text: MORE })).toBeNull();
    expect(currentBrief({ brief: SCOPED, source: "", kind: "feature", text: MORE })).toBeNull(); // an old draft, source unknown
    expect(cardStatus("ready", true, true)).toBe("ready");
    expect(cardStatus("ready", false, true)).toBe("reading");
    expect(cardStatus("ready", false, false)).toBe("fallback");
    expect(cardStatus("fallback", false, true)).toBe("fallback");
  });

  it("scope typed, read, then deleted; Helm's re-read answers no_model: the card and Start use the person's words", async () => {
    const { reads, starts } = engine();
    await openComposer();
    await type(tid("px-compose-text"), MORE);
    await wait(1250);
    expect(reads).toHaveLength(1);
    await answer(reads[0], understood(SCOPED));
    expect(card()).toBe("ready");
    expect(title()).toBe(SCOPED.title);

    // The scope is deleted: the words are byte-identical to the first sentence again.
    await type(tid("px-compose-text"), WORDS);
    expect(title()).toBeNull(); // never the deleted scope, not even while Helm reads
    await wait(1250);
    expect(reads).toHaveLength(2);
    expect(reads[1].body.text).toBe(WORDS);
    expect(reads[1].body.brief).toBeNull(); // Helm is never handed the old scope to keep
    expect(card()).toBe("reading");
    await answer(reads[1], NO_MODEL);
    expect(card()).toBe("fallback");
    expect(tid("px-ub")!.textContent).not.toContain("queue");
    expect(tid("px-ub")!.textContent).not.toContain("StatusChip");

    await press(tid("px-compose-start"));
    expect(starts).toHaveLength(1);
    expect(starts[0]).toEqual({ kind: "feature", text: WORDS, infer_app: true });
    expect(JSON.stringify(starts[0])).not.toContain("queue");
  });

  it("a restored draft whose brief was written from other words is read again, and never sent", async () => {
    window.localStorage.setItem(`boss.newWork.draft.${P}`, JSON.stringify({
      id: "nw1", kind: "feature", text: WORDS, chat: [], brief: SCOPED, briefFor: briefSource("feature", MORE), confirmed: true,
      priority: null, notify: "", issue: { mode: "none" }, workflow: "", at: 1,
    }));
    const { reads, starts } = engine();
    await openComposer();
    expect(title()).toBeNull();
    await wait(1250);
    expect(reads).toHaveLength(1);
    expect(reads[0].body.brief).toBeNull();
    await answer(reads[0], NO_MODEL);
    expect(card()).toBe("fallback");
    await press(tid("px-compose-start"));
    expect(starts[0]).toEqual({ kind: "feature", text: WORDS, infer_app: true });
  });

  it("an older read that answers after a newer edit is ignored, in either order", async () => {
    const { reads, starts } = engine();
    await openComposer();
    await type(tid("px-compose-text"), MORE);
    await wait(1250);
    await type(tid("px-compose-text"), WORDS);
    await wait(1250);
    expect(reads.map((r) => r.body.text)).toEqual([MORE, WORDS]);
    // The newer read answers first; the older one lands after it.
    await answer(reads[1], understood(PLAIN));
    expect(title()).toBe(PLAIN.title);
    await answer(reads[0], understood(SCOPED));
    expect(title()).toBe(PLAIN.title);
    await press(tid("px-compose-start"));
    expect((starts[0].brief as Brief).title).toBe(PLAIN.title);
  });

  it("an answer for older words that lands before the next read is sent is never shown", async () => {
    const { reads, starts } = engine();
    await openComposer();
    await type(tid("px-compose-text"), MORE);
    await wait(1250);
    await type(tid("px-compose-text"), WORDS);
    await answer(reads[0], understood(SCOPED)); // inside the pause: the read of WORDS is not sent yet
    expect(title()).toBeNull();
    expect(card()).toBe("reading");
    await wait(1250);
    expect(reads).toHaveLength(2);
    await answer(reads[1], NO_MODEL);
    expect(card()).toBe("fallback");
    await press(tid("px-compose-start"));
    expect(starts[0]).toEqual({ kind: "feature", text: WORDS, infer_app: true });
  });
});

describe("Q-2: Helm's read has a visible deadline", () => {
  it("counts against the deadline, and past it says Start uses the words", () => {
    // Sized for a real model on a loaded laptop (understanding.HELM_READ_SECONDS says why):
    // a CLI engine's structured brief took up to 43 s there, so 15 s failed every slow read.
    expect(READ_DEADLINE_S).toBeGreaterThanOrEqual(60);
    expect(READ_GIVE_UP_MS).toBeLessThanOrEqual((READ_DEADLINE_S + 5) * 1000);
    expect(readingWords(6)).toBe(`Writing the brief · 6s of ${READ_DEADLINE_S}s`);
    expect(readingWords(READ_DEADLINE_S)).toMatch(/Start uses your words as written/);
    expect(readingPercent(0)).toBe(0);
    expect(readingPercent(READ_DEADLINE_S / 2)).toBe(50);
    expect(readingPercent(99)).toBe(100);
  });
  it("the engine bounds the read at the same number, from the read's start", () => {
    const py = read("../../engine/boss_engine/services/project_experience/understanding.py");
    expect(py).toContain(`HELM_READ_SECONDS = ${READ_DEADLINE_S}.0`);
    expect(py).toContain("READ_SECONDS = HELM_READ_SECONDS");
    expect(py).toMatch(/seconds: float = READ_SECONDS\) -> dict\[str, Any\]:/);
    expect(py).toContain("seconds=max(1.0, deadline - time.monotonic())");
  });
  it("the reading card shows the bar", async () => {
    const { reads } = engine();
    await openComposer();
    await type(tid("px-compose-text"), MORE);
    await wait(1250);
    expect(reads).toHaveLength(1);
    const bar = tid("px-brief-reading-bar");
    expect(bar?.getAttribute("role")).toBe("progressbar");
    expect(bar?.getAttribute("aria-valuemax")).toBe("100");
  });
});

describe("Q-3: the Agents chip and panel agree, and the panel opens in view", () => {
  const c = { counts: { steps: 10, agents: 5, staffed: 6, you: 2, moved: 3, weak: 0 } } as unknown as AgentsCard;
  it("both counts come from the card's one step count", () => {
    expect(chipWords(c, false)).toBe("Agents picked for 10 steps");
    expect(countsWords(c)).toBe("10 steps · 5 agents · 2 you approve");
    const tsx = read("app/projects/start-card-agents.tsx");
    expect(tsx).not.toMatch(/card\.counts\.steps\} steps/);
    expect(tsx).toContain("{countsWords(card)}");
  });
  it("the panel is revealed and focused once open, wherever it is drawn", () => {
    const tsx = read("app/projects/start-card-agents.tsx");
    expect(tsx).toContain("useOpenInView(open, panelRef);");
    expect(tsx).toMatch(/id="sca-panel"[^>]*ref=\{panelRef\} tabIndex=\{-1\}/);
  });
  it("revealInView scrolls the least and focuses without a second jump", async () => {
    const { revealInView } = await import("../lib/open-in-view");
    const el = document.createElement("div");
    const scroll = vi.fn();
    const focus = vi.fn();
    Object.assign(el, { scrollIntoView: scroll, focus });
    revealInView(el);
    expect(scroll).toHaveBeenCalledWith(expect.objectContaining({ block: "nearest" }));
    expect(focus).toHaveBeenCalledWith({ preventScroll: true });
  });
});

describe("Q-4: a row's actions never run over its tag", () => {
  it("every start-card row's last column fits what it holds", () => {
    const css = read("app/projects/start-card-agents.css");
    const grids = [...css.matchAll(/\.sca-row \{[^}]*grid-template-columns: ([^;]+);/g)].map((m) => m[1]);
    expect(grids.length).toBeGreaterThanOrEqual(4);
    for (const g of grids) expect(g).toMatch(/minmax\([^,]+, max-content\)$/);
    expect(css).toMatch(/\.sca-act \{ display: flex; justify-content: flex-end; gap: 4px; flex: none; \}/);
  });
});

describe("Q-5: Runs never squeezes an action and the lane takes the row", () => {
  it("the last column is at least the label's width; the lane spans every column after the status", () => {
    const css = read("app/projects/px.css");
    const cols = [...css.matchAll(/\.px-runs-row, \.px-runs-head \{ grid-template-columns: ([^;]+); \}/g)].map((m) => m[1]);
    expect(cols.length).toBe(2);
    for (const c of cols) expect(c).toMatch(/minmax\(3\.6rem, max-content\)$/);
    expect(css).toMatch(/\.px-runs-lane \{[^}]*grid-column: 2 \/ -1; grid-row: 2;/);
    expect(css).toMatch(/\.px-runs-row \.px-btn \{ flex: none; white-space: nowrap; \}/);
  });
  it("the lane is the row's own cell, not inside the name's", () => {
    const tsx = read("app/projects/tab-runs.tsx");
    const row = tsx.slice(tsx.indexOf("function RunListRow"), tsx.indexOf("function RunView"));
    const lane = row.indexOf('className="px-hide-phone px-runs-lane"');
    expect(lane).toBeGreaterThan(row.indexOf('data-testid={`px-runs-you-${r.id}`}'));
    expect(row.lastIndexOf("</div>")).toBeGreaterThan(lane);
  });
});

describe("Q-7: Knowledge Graph reads say run ids as words", () => {
  it("the one rule reads 'run crun_…' as a build, a workflow run as a run", () => {
    expect(tidyIds("Decision supervisor chose steer for run crun_1343da4a350647aa")).toBe("Decision supervisor chose steer for build 1343da4a");
    expect(tidyIds("The build step 'build' of run wfr_98ff0700a0014436bb35")).toBe("The build step 'build' of run 98ff0700");
  });
  it("every title, name and label in a graph read goes through it; ids are left alone", () => {
    const body = localizeNames({ learnings: [{ node: { id: "crun_1343da4a350647aa" }, title: "Decision supervisor chose steer for run crun_1343da4a350647aa",
                                               provenance: { run_id: "wfr_98ff0700a0014436bb35" } }],
                                 nodes: [{ id: "n1", label: "wfr_98ff0700a0014436bb35", name: "run wfr_98ff0700a0014436bb35" }] });
    expect(body.learnings[0].title).toBe("Decision supervisor chose steer for build 1343da4a");
    expect(body.learnings[0].node.id).toBe("crun_1343da4a350647aa");
    expect(body.learnings[0].provenance.run_id).toBe("wfr_98ff0700a0014436bb35");
    expect(body.nodes[0].label).toBe("run 98ff0700");
    expect(body.nodes[0].name).toBe("run 98ff0700");
  });
  it("a person's own words in a graph read are never re-worded (a rule's title is edited and saved back)", () => {
    const title = "Mask card_number: never logged · sha 0123456789abcdef0123";
    expect(localizeNames({ rules: [{ title }] }).rules[0].title).toBe(title);
    expect(read("lib/wiki.ts").match(/\{ authored: true \}/g)?.length).toBe(3);
  });
  it("the engine's twin says the same", () => {
    expect(read("../../engine/boss_engine/services/plain_words.py")).toContain('(?:(?:build|run)\\s+)?crun_');
  });
});

describe("Q-12: the Repo tab has no native select", () => {
  it("every choice on the tab is the styled picker", () => {
    for (const f of ["app/projects/repo/repo-tab.tsx"]) expect(read(f)).not.toMatch(/<select\b/);
    const src = read("app/projects/repo/repo-tab.tsx");
    expect(src).toContain("<AuthorPicker authors={authors} current={who} onPick={setWho} />");
    expect(src).toMatch(/function RepoPicker[\s\S]*<PickPop /);
  });
});
