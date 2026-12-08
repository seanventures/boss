/**
 * WALK N-4 (2026-12-08): while the brief was typed, two of the start card's staffing reads
 * answered 503 and the card said so before the next read recovered. The cause was a pile-up:
 * every keystroke pause sent a read, aborting the last in the browser only, so the server kept
 * running each one (and each could wait on a model). The card now keeps ONE read in flight and
 * sends only the latest; a transient failure (502/503/504, no answer) is asked again once,
 * quietly, before anything is said.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

const calls: { status: number; body: unknown }[] = [];
const answers: ({ status: number; body: unknown } | Error)[] = [];
vi.mock("../lib/api-write", () => ({
  apiWrite: vi.fn(async (_path: string, init: { body: string }) => {
    calls.push({ status: 0, body: JSON.parse(init.body) });
    const next = answers.shift() ?? { status: 200, body: { enabled: true, available: true, steps: [] } };
    if (next instanceof Error) throw next;
    return new Response(JSON.stringify(next.body), { status: next.status, headers: { "Content-Type": "application/json" } });
  }),
}));

import { RETRY_AFTER_MS, TRANSIENT_STATUSES, loadStartCardAgents, oneReadAtATime } from "../lib/start-card-agents";

beforeEach(() => { calls.length = 0; answers.length = 0; vi.useRealTimers(); });

describe("one staffing read in flight", () => {
  it("never sends a second read while one is answering, and skips the overtaken ones", async () => {
    let open = 0;
    let most = 0;
    const sent: string[] = [];
    const resolvers: (() => void)[] = [];
    const read = oneReadAtATime(async (words: string) => {
      open++; most = Math.max(most, open); sent.push(words);
      await new Promise<void>((r) => resolvers.push(r));
      open--;
      return words;
    });
    const a = read("H");
    const b = read("He");
    const c = read("Hel");
    const d = read("Help");
    await Promise.resolve();
    expect(sent).toEqual(["H"]);
    resolvers.shift()!();
    expect(await a).toBeNull(); // overtaken while in flight: its answer is not shown
    expect(await b).toBeNull(); // overtaken before it was sent: never sent
    expect(await c).toBeNull();
    await new Promise((r) => setTimeout(r, 0));
    expect(sent).toEqual(["H", "Help"]);
    resolvers.shift()!();
    expect(await d).toBe("Help");
    expect(most).toBe(1);
  });

  it("a failed read never wedges the next one", async () => {
    const read = oneReadAtATime(async (x: number) => { if (x === 1) throw new Error("boom"); return x; });
    await expect(read(1)).rejects.toThrow("boom");
    expect(await read(2)).toBe(2);
  });
});

describe("a transient failure is retried once, quietly", () => {
  it("503 then a card: no error is said", async () => {
    expect(TRANSIENT_STATUSES.has(503)).toBe(true);
    answers.push({ status: 503, body: { error: "identity_unavailable" } });
    const t0 = Date.now();
    const got = await loadStartCardAgents("p1", { text: "Add SLA timers" }, {});
    expect(calls).toHaveLength(2);
    expect(got.error).toBe("");
    expect(got.card).not.toBeNull();
    expect(Date.now() - t0).toBeGreaterThanOrEqual(RETRY_AFTER_MS - 50);
  });

  it("no answer at all (network) is retried too", async () => {
    answers.push(new TypeError("Failed to fetch"));
    const got = await loadStartCardAgents("p1", { text: "x" }, {});
    expect(calls).toHaveLength(2);
    expect(got.card).not.toBeNull();
  });

  it("twice transient: said once, with the API's words", async () => {
    answers.push({ status: 503, body: { detail: { message: "busy" } } }, { status: 503, body: { detail: { message: "busy" } } });
    const got = await loadStartCardAgents("p1", { text: "x" }, {});
    expect(calls).toHaveLength(2);
    expect(got.card).toBeNull();
    expect(got.error).toBe("busy");
  });

  it("a real refusal (422) is never retried", async () => {
    answers.push({ status: 422, body: { detail: { message: "kind is feature, bug or ticket." } } });
    const got = await loadStartCardAgents("p1", { text: "x" }, {});
    expect(calls).toHaveLength(1);
    expect(got.error).toBe("kind is feature, bug or ticket.");
  });
});
