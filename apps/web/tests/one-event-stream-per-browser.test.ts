/**
 * ONE EVENT STREAM PER BROWSER (connection starvation, 2026-12-09; lib/live-stream.ts).
 *
 * The console is served over HTTP/1.1 and a browser gives a host six connections. Each console
 * tab held two long-lived event streams (a reopen kept the old connection until the new one said
 * `ready`, and under a full pool it never did), so three tabs held all six and every other request
 * in every tab waited forever (lsof on the laptop install, PERF-FINAL-2026-12-09).
 *
 *   * any number of tabs of one person open exactly ONE EventSource, and every tab gets the rows
 *     it asked for, and only those;
 *   * the leader closing or crashing hands over to another tab within LIVE_LEAD_SETTLE_MS, and
 *     the new connection resumes from the last id;
 *   * a hidden tab holds no stream; all tabs hidden hold none; a tab shown again reads its
 *     snapshot once the stream covers it;
 *   * two people never share a stream or a row;
 *   * a reopen never overlaps: a connection that never comes up still leaves ONE open;
 *   * the safety net lets the stream go and takes it back.
 */
import { describe, expect, it } from "vitest";

import { LIVE_LEAD_SETTLE_MS, LIVE_ORG_READY_MS, type LiveRow } from "../lib/live-stream";
import { FakeBrowser } from "./_helpers/fake-browser-tabs";

const evt = (id: string, project = "p"): Record<string, unknown> => ({
  id, event_type: "code_task.started", project_id: project, data: {},
});
const turn = (run: string, id: string): Record<string, unknown> => ({
  source: "turn", id, event_type: "agent_turn.tool_call", project_id: "p", data: { run_id: run },
});

async function tabs(b: FakeBrowser, n: number, opts: { scope?: string; project?: string } = {}) {
  const seen: Record<string, string[]> = {};
  for (let i = 1; i <= n; i += 1) {
    const id = `t${i}`;
    const hub = b.tab(id, opts.scope ?? "prn_ann");
    hub.setProject(opts.project ?? "p");
    seen[id] = [];
    hub.subscribe({ sources: ["event"], onRow: (r: LiveRow) => seen[id].push(r.id) });
    await b.run(5);
  }
  await b.run(LIVE_LEAD_SETTLE_MS + 50);
  return seen;
}

describe("one event stream per browser", () => {
  it.each([1, 3, 6])("%i tabs of one person open exactly one EventSource, and every tab gets the rows", async (n) => {
    const b = new FakeBrowser();
    const seen = await tabs(b, n);
    expect(b.openNow()).toHaveLength(1);
    expect(b.opened).toHaveLength(1);
    expect(b.last().url).toBe("/api/events/stream?project_id=p");
    b.last().emit("ready");
    await b.run();
    for (const hub of b.tabs.values()) expect(hub.connected()).toBe(true);
    b.last().send(evt("evt_1"));
    await b.run();
    for (const id of Object.keys(seen)) expect(seen[id]).toEqual(["evt_1"]);
  });

  it("opens one connection for the union of every tab's runs; a run's rows reach only its tab", async () => {
    const b = new FakeBrowser();
    const t1 = b.tab("t1"); const t2 = b.tab("t2");
    t1.setProject("p"); t2.setProject("p");
    const one: string[] = []; const two: string[] = [];
    t1.subscribe({ sources: ["turn"], runIds: ["r1"], onRow: (r) => one.push(r.id) });
    t2.subscribe({ sources: ["turn"], runIds: ["r2"], onRow: (r) => two.push(r.id) });
    await b.run(LIVE_LEAD_SETTLE_MS + 100);
    expect(b.openNow()).toHaveLength(1);
    expect(b.openNow()[0].url).toBe("/api/events/stream?project_id=p&sources=turn&run_id=r1%2Cr2");
    b.openNow()[0].emit("ready");
    b.openNow()[0].send(turn("r1", "turn_a"));
    b.openNow()[0].send(turn("r2", "turn_b"));
    await b.run();
    expect(one).toEqual(["turn_a"]);
    expect(two).toEqual(["turn_b"]);
    expect(t1.connected()).toBe(true);
    expect(t2.connected()).toBe(true);
  });

  it("hands over within the lead settle when the leader crashes, resuming from the last id", async () => {
    const b = new FakeBrowser();
    const seen = await tabs(b, 3);
    const first = b.last();
    first.emit("ready");
    first.send(evt("evt_7"));
    await b.run();
    const leader = first.tab;
    b.crash(leader);
    const crashedAt = b.now;
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    expect(b.openNow()).toHaveLength(1);
    const next = b.last();
    expect(next).not.toBe(first);
    expect(next.tab).not.toBe(leader);
    expect(b.now - crashedAt).toBeLessThan(2_000);
    expect(next.url).toBe("/api/events/stream?project_id=p&last_event_id=evt_7");
    next.emit("ready");
    next.send(evt("evt_7"));        // replayed from the cursor: not delivered twice
    next.send(evt("evt_8"));
    await b.run();
    for (const id of Object.keys(seen).filter((t) => t !== leader)) expect(seen[id]).toEqual(["evt_7", "evt_8"]);
    for (const hub of b.tabs.values()) expect(hub.connected()).toBe(true);
  });

  it("a hidden tab holds no stream: the leader hidden hands over; all hidden hold none", async () => {
    const b = new FakeBrowser();
    await tabs(b, 3);
    const leader = b.last().tab;
    b.tabs.get(leader)!.setVisible(false);
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    expect(b.openNow()).toHaveLength(1);
    expect(b.last().tab).not.toBe(leader);
    for (const hub of b.tabs.values()) hub.setVisible(false);
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    expect(b.openNow()).toHaveLength(0);
  });

  it("a tab shown again reads its snapshot once the stream covers it", async () => {
    const b = new FakeBrowser();
    const t1 = b.tab("t1"); const t2 = b.tab("t2");
    t1.setProject("p"); t2.setProject("p");
    const ready2: string[] = [];
    t1.subscribe({ sources: ["event"] });
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    t2.subscribe({ sources: ["event"], onReady: (why) => ready2.push(why) });
    await b.run(50);
    b.last().emit("ready");
    await b.run();
    expect(ready2).toEqual(["ready"]);
    t2.setVisible(false);
    b.last().send(evt("evt_missed"));   // t2 is hidden: it is not told
    await b.run(50);
    t2.setVisible(true);
    await b.run(50);
    expect(b.openNow()).toHaveLength(1);
    expect(ready2).toEqual(["ready", "resync"]);
  });

  it("never shares a stream or a row between two people", async () => {
    const b = new FakeBrowser();
    const ann = b.tab("t1", "prn_ann"); const bob = b.tab("t2", "prn_bob");
    ann.setProject("p"); bob.setProject("p");
    const annSaw: string[] = []; const bobSaw: string[] = [];
    ann.subscribe({ sources: ["event"], onRow: (r) => annSaw.push(r.id) });
    bob.subscribe({ sources: ["event"], onRow: (r) => bobSaw.push(r.id) });
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    expect(b.openNow().map((s) => s.tab).sort()).toEqual(["t1", "t2"]);
    expect(b.lockHolder("boss.live:prn_ann")).toBe("t1");
    expect(b.lockHolder("boss.live:prn_bob")).toBe("t2");
    b.openNow().find((s) => s.tab === "t1")!.send(evt("for_ann"));
    b.openNow().find((s) => s.tab === "t2")!.send(evt("for_bob"));
    await b.run();
    expect(annSaw).toEqual(["for_ann"]);
    expect(bobSaw).toEqual(["for_bob"]);
    // Ann signs out and Bob signs in, in that tab: it leaves Ann's stream and joins Bob's.
    ann.setScope("prn_bob");
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    expect(b.openNow()).toHaveLength(1);
    expect(b.lockHolder("boss.live:prn_ann")).toBeNull();
  });

  it("tabs on two projects share the org stream; if it never comes up, it narrows to one", async () => {
    const b = new FakeBrowser();
    const t1 = b.tab("t1"); const t2 = b.tab("t2"); const t3 = b.tab("t3");
    t1.setProject("p"); t2.setProject("q"); t3.setProject("p");
    const one: string[] = []; const two: string[] = [];
    t1.subscribe({ sources: ["event"], onRow: (r) => one.push(r.id) });
    t2.subscribe({ sources: ["event"], onRow: (r) => two.push(r.id) });
    t3.subscribe({ sources: ["event"] });
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    expect(b.openNow()).toHaveLength(1);
    expect(b.last().url).toBe("/api/events/stream");
    b.last().emit("ready");
    b.last().send(evt("in_p", "p"));
    b.last().send(evt("in_q", "q"));
    await b.run();
    expect(one).toEqual(["in_p"]);
    expect(two).toEqual(["in_q"]);
    // The API refuses the org to this person: no `ready` in time. It narrows to the most-asked.
    const b2 = new FakeBrowser();
    const u1 = b2.tab("u1"); const u2 = b2.tab("u2"); const u3 = b2.tab("u3");
    u1.setProject("p"); u2.setProject("q"); u3.setProject("p");
    for (const u of [u1, u2, u3]) u.subscribe({ sources: ["event"] });
    await b2.run(LIVE_LEAD_SETTLE_MS + 50);
    expect(b2.last().url).toBe("/api/events/stream");
    await b2.run(LIVE_ORG_READY_MS + 10);
    expect(b2.openNow()).toHaveLength(1);
    expect(b2.last().url).toBe("/api/events/stream?project_id=p");
    b2.last().emit("ready");
    await b2.run();
    expect(u1.connected()).toBe(true);
    expect(u3.connected()).toBe(true);
    expect(u2.connected()).toBe(false);   // not covered: its fallback poll runs
  });

  it("a reopen never overlaps: a new connection that never comes up still leaves one open", async () => {
    const b = new FakeBrowser();
    const t1 = b.tab("t1");
    t1.setProject("p");
    t1.subscribe({ sources: ["event"] });
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    b.last().emit("ready");
    // Every area move changes the union; under a full pool the new connection never says ready.
    for (let i = 0; i < 5; i += 1) {
      const off = t1.subscribe({ sources: ["step"] });
      await b.run(50);
      expect(b.openNow()).toHaveLength(1);
      off();
      await b.run(50);
      expect(b.openNow()).toHaveLength(1);
    }
  });

  it("the starved-navigation safety net lets the stream go and takes it back", async () => {
    const b = new FakeBrowser();
    await tabs(b, 2);
    const leader = b.tabs.get(b.last().tab)!;
    expect(leader.leading()).toBe(true);
    leader.setSuspended(true);
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    expect(leader.leading()).toBe(false);
    // The other tab took the lock: still one connection in the browser, none in this tab.
    expect(b.openNow()).toHaveLength(1);
    leader.setSuspended(false);
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    expect(b.openNow()).toHaveLength(1);
  });
});

describe("connections held per number of tabs (measured)", () => {
  it("is one for 1-6 tabs, through navigation churn and a pool that never answers", async () => {
    const table: string[] = [];
    for (const n of [1, 2, 3, 4, 6]) {
      const b = new FakeBrowser();
      await tabs(b, n);
      let peak = b.openNow().length;
      // Each tab moves areas (its union changes) and the new connections never come up.
      for (const hub of b.tabs.values()) {
        const off = hub.subscribe({ sources: ["step"] });
        await b.run(40);
        peak = Math.max(peak, b.openNow().length);
        off();
        await b.run(40);
        peak = Math.max(peak, b.openNow().length);
      }
      table.push(`${n} tabs: ${peak}`);
      expect(peak).toBe(1);
    }
    expect(table).toEqual(["1 tabs: 1", "2 tabs: 1", "3 tabs: 1", "4 tabs: 1", "6 tabs: 1"]);
  });
});

describe("one stream across project switches (release re-measure: 36 reconnects in 7 min)", () => {
  it("after the first switch the connection is the org's, and later switches keep it", async () => {
    const b = new FakeBrowser();
    const t1 = b.tab("t1");
    t1.setProject("p");
    const seen: string[] = [];
    t1.subscribe({ sources: ["event"], onRow: (r) => seen.push(r.id) });
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    expect(b.last().url).toBe("/api/events/stream?project_id=p");   // one project: its stream
    b.last().emit("ready");
    t1.setProject("q");
    await b.run(100);
    expect(b.openNow()).toHaveLength(1);
    expect(b.last().url).toBe("/api/events/stream");                  // the org's, once
    b.last().emit("ready");
    const opened = b.opened.length;
    for (const next of ["p", "r", "q", "p"]) {
      t1.setProject(next);
      await b.run(100);
    }
    expect(b.opened.length).toBe(opened);                             // no reconnect per switch
    expect(t1.connected()).toBe(true);
    b.last().send(evt("in_p", "p"));
    b.last().send(evt("in_q", "q"));
    await b.run();
    expect(seen).toEqual(["in_p"]);                                   // filtered to the project shown
  });

  it("if the API will not stream the org to this person, it narrows at once and keeps working", async () => {
    const b = new FakeBrowser();
    const t1 = b.tab("t1");
    t1.setProject("p");
    t1.subscribe({ sources: ["event"] });
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    b.last().emit("ready");
    t1.setProject("q");
    await b.run(100);
    expect(b.last().url).toBe("/api/events/stream");
    b.last().onerror?.({});                                           // refused before `ready`
    await b.run(100);
    expect(b.openNow()).toHaveLength(1);
    expect(b.last().url).toBe("/api/events/stream?project_id=q");
    b.last().emit("ready");
    await b.run();
    expect(t1.connected()).toBe(true);
  });
});

describe("one long-lived connection through area moves (1.4.1-pre: 29 in ~6 min, most 1-3 s)", () => {
  it("30 area moves that each change what is asked open the stream only as it grows", async () => {
    const b = new FakeBrowser();
    const t1 = b.tab("t1");
    t1.setProject("p");
    t1.subscribe({ sources: ["event"] });                         // the shell, always
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    b.last().emit("ready");
    // What each area asks for while it is on screen (Command Center: steps; a build: its run's
    // transcript; the meeting room: meetings; most areas: nothing beyond the shell's events).
    const areas: Array<{ sources: ("step" | "turn" | "meeting")[]; runIds?: string[] }> = [
      { sources: [] }, { sources: ["step"] }, { sources: ["turn"], runIds: ["r1"] }, { sources: [] },
      { sources: ["meeting"] }, { sources: ["step"] }, { sources: [] },
    ];
    let off: (() => void) | null = null;
    for (let move = 0; move < 30; move += 1) {
      off?.();
      const a = areas[move % areas.length];
      off = a.sources.length ? t1.subscribe({ sources: a.sources, runIds: a.runIds }) : null;
      await b.run(2_000);                                         // a move every two seconds
      b.openNow()[0]?.emit("ready");
    }
    expect(b.openNow()).toHaveLength(1);
    // The shell's, then +steps, +the run's transcript, +meetings: four, never one per move.
    expect(b.opened.length).toBeLessThanOrEqual(4);
    expect(t1.connected()).toBe(true);
  });
});

describe("30 mixed moves open at most 3 connections (#519 measured 30 in ~8 min, most 1-5 s)", () => {
  it("area moves, project switches and a moment of asking nothing never churn the stream", async () => {
    const b = new FakeBrowser();
    const t1 = b.tab("t1");
    t1.preferOrg(true);                                         // the person may read the org's activity
    t1.setProject("p");
    let shellOff = t1.subscribe({ sources: ["event"] });        // the shell
    await b.run(LIVE_LEAD_SETTLE_MS + 50);
    b.last().emit("ready");
    const areas: Array<{ sources: ("step" | "turn" | "meeting")[]; runIds?: string[] }> = [
      { sources: [] }, { sources: ["step"] }, { sources: [] }, { sources: ["meeting"] },
      { sources: ["turn"], runIds: ["r1"] }, { sources: ["step"] }, { sources: [] },
    ];
    const projects = ["p", "q", "p", "r"];
    let off: (() => void) | null = null;
    for (let move = 0; move < 30; move += 1) {
      off?.();
      const a = areas[move % areas.length];
      off = a.sources.length ? t1.subscribe({ sources: a.sources, runIds: a.runIds }) : null;
      if (move % 5 === 4) {
        // A project switch: the shell's subscription goes and comes back (its effect re-runs).
        shellOff();
        t1.setProject(projects[(move / 5) % projects.length | 0]);
        shellOff = t1.subscribe({ sources: ["event"] });
      }
      await b.run(1_500);
      b.openNow()[0]?.emit("ready");
    }
    const log = (globalThis as unknown as { __bossStream?: { reason: string }[] }).__bossStream ?? [];
    expect(b.opened.length, JSON.stringify(log.map((l) => l.reason))).toBeLessThanOrEqual(3);
    expect(b.openNow()).toHaveLength(1);
    expect(t1.connected()).toBe(true);
  });
});
