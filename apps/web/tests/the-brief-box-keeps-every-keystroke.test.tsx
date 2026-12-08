// @vitest-environment happy-dom
/**
 * A-5 (UI re-walk 2026-12-08): the tester saw the brief box lose one character at a time
 * ("that" → "tha", "for" → "or") while Helm's read and the start card's staffing read landed
 * mid-typing. This types a long brief key by key the way a browser does (the next key goes onto
 * the textarea's CURRENT DOM value, only while it holds focus), with pauses long enough for
 * Helm's read and the staffing card to fire and answer late, between keystrokes, outside act().
 * Every key must reach the box, the draft, and the staffing body.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

import { ProjectPage } from "../app/projects/project-page";
import { FX_DEPLOYMENTS, FX_HEALTH, FX_KNOWLEDGE, FX_ONBOARDING, FX_OVERVIEW, FX_SETTINGS, FX_WORK, FX_WORK_PLAN } from "../lib/project-experience-fixtures";
import { mountAs, stubFetch, unmount, type Call } from "./_helpers/multirepo-fixtures";

const P = "helpdesk-ai-demo";
const wait = (ms: number) => new Promise((r) => setTimeout(r, ms));
afterEach(() => { unmount(); vi.unstubAllGlobals(); (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true; });

const BRIEF = { title: "Ticket page", what_changes: "A page that lists every open ticket", area: [], done_when: ["It lists tickets"],
                risk: { level: "low", why: "" }, added: [], open_questions: [] };

describe("A-5: the brief box keeps every keystroke", () => {
  it("while Helm's read and the staffing card answer mid-typing", async () => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    const calls: Call[] = stubFetch((c) => {
      if (c.method === "POST" && c.path.endsWith("/work/understand")) {
        return { body: { status: "understood", brief: BRIEF, reply: "Got it.", ask: null, applied: [], settings: {},
                         agent: { name: "Helm", role_key: "engineering_captain" }, graph: { indexed: true, files: 1 } } };
      }
      if (c.method === "POST" && c.path.endsWith("/work/staffing")) return { body: { enabled: true, available: true, steps: [], counts: {}, model: {} } };
      if (c.method === "GET" && c.path.endsWith("/work/plan")) return { body: FX_WORK_PLAN };
      const m = c.path.match(/^\/v1\/projects\/([^/]+)\/(overview|work|knowledge|deployments|onboarding|settings|health|captain)$/);
      if (m) return { body: ({ overview: FX_OVERVIEW, work: FX_WORK, knowledge: FX_KNOWLEDGE, deployments: FX_DEPLOYMENTS,
                               onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH } as Record<string, unknown>)[m[2]] };
      return undefined;
    });
    // Every answer lands late, while the next keys are being typed.
    const real = globalThis.fetch;
    vi.stubGlobal("fetch", async (...args: Parameters<typeof fetch>) => { const r = await real(...args); await wait(40); return r; });
    window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&tab=work&compose=1`);
    await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = false;
    await wait(50);

    const want = "Add a page that lists every open ticket with a count for each queue, and a filter by product and by age, newest first";
    const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
    const lost: number[] = [];
    for (let i = 0; i < want.length; i++) {
      const box = document.getElementById("px-compose-text") as HTMLTextAreaElement | null;
      if (!box || document.activeElement !== box) { lost.push(i); continue; }
      set.call(box, box.value + want[i]);
      box.dispatchEvent(new Event("input", { bubbles: true }));
      // A pause every ~50 keys: Helm reads (1.1 s) and the staffing card is asked (0.5 s).
      await wait(i % 53 === 51 ? 1300 : 5);
    }
    // The card is read once Helm has read the final words (Q-1: never on a brief for older words).
    await wait(2400);
    expect(lost).toEqual([]);
    expect((document.getElementById("px-compose-text") as HTMLTextAreaElement).value).toBe(want);
    const staffing = calls.filter((c) => c.path.endsWith("/work/staffing"));
    expect(staffing.length).toBeGreaterThan(0);
    expect(String((staffing[staffing.length - 1].body as { text?: string }).text)).toBe(want);
  }, 30000);
});
