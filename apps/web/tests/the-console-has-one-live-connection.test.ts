/**
 * ONE LIVE CONNECTION, WITH PAYLOADS (BOSSAPP-1510, lib/live-stream.ts).
 *
 *   * every subscriber shares one EventSource, opened for the union of what they asked; the URL
 *     changes (and the connection resumes with the last id it saw) only when that union does,
 *     closing the old connection first (tests/one-event-stream-per-browser.test.ts: one per
 *     browser, across tabs);
 *   * events-only is exactly the shell's URL of before;
 *   * a transcript row reaches only the subscribers of its run; the shell's events view never
 *     sees one;
 *   * `ready` says connected (the fallback poll stops); an error says down (it starts again).
 */
import { describe, expect, it } from "vitest";

import type { EventSourceLike } from "../lib/console-refresh";
import { createLiveHub, liveUrl, parseRow, type LiveRow } from "../lib/live-stream";

class FakeSource implements EventSourceLike {
  onmessage: ((ev: { data: string; lastEventId?: string }) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  closed = false;
  listeners = new Map<string, ((ev: { data: string }) => void)[]>();
  constructor(readonly url: string) {}
  addEventListener(type: string, fn: (ev: { data: string }) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), fn]);
  }
  close() { this.closed = true; }
  emit(type: string) { for (const fn of this.listeners.get(type) ?? []) fn({ data: "{}" }); }
  send(row: Record<string, unknown>, id?: string) { this.onmessage?.({ data: JSON.stringify(row), lastEventId: id }); }
}

function world() {
  const opened: FakeSource[] = [];
  const timers: Array<() => void> = [];
  const hub = createLiveHub({
    open: (url) => { const s = new FakeSource(url); opened.push(s); return s; },
    setTimer: (fn) => { timers.push(fn); return timers.length; },
    clearTimer: () => {},
  });
  const settle = () => { while (timers.length) timers.shift()!(); };
  return { hub, opened, settle, last: () => opened[opened.length - 1] };
}

const turn = (run: string, id = "turn_1"): Record<string, unknown> => ({
  source: "turn", id, event_type: "agent_turn.tool_call", project_id: "p", data: { run_id: run, tool: "Bash", arg: "ls" },
});

describe("the console's live connection", () => {
  it("is the shell's events URL when only events are asked for", () => {
    expect(liveUrl("p-1", new Set(["event"]), [])).toBe("/api/events/stream?project_id=p-1");
    expect(liveUrl("p-1", new Set(["turn", "event"]), ["r2", "r1"]))
      .toBe("/api/events/stream?project_id=p-1&sources=event%2Cturn&run_id=r1%2Cr2");
  });

  it("opens ONE connection for the union, and reopens only when the union changes", () => {
    const w = world();
    w.hub.setProject("p");
    const offShell = w.hub.subscribe({ sources: ["event"] });
    w.settle();
    expect(w.opened).toHaveLength(1);
    expect(w.last().url).toBe("/api/events/stream?project_id=p");
    const offBuild = w.hub.subscribe({ sources: ["event", "turn"], runIds: ["r1"] });
    const offRuns = w.hub.subscribe({ sources: ["event", "step"] });
    w.settle();
    expect(w.opened).toHaveLength(2);
    expect(w.opened[0].closed).toBe(true);
    // Grown: every project-wide source at once (events, steps, meetings), the runs one by one.
    expect(w.last().url).toBe("/api/events/stream?project_id=p&sources=event%2Cturn%2Cstep%2Cmeeting&run_id=r1");
    // The same union again is the same connection.
    const offAgain = w.hub.subscribe({ sources: ["step"] });
    w.settle();
    expect(w.opened).toHaveLength(2);
    // Asking for LESS never reopens (1.4.1-pre: a reopen per area move): the open connection
    // already streams it, and rows nobody asked for are dropped per subscriber.
    w.last().send(turn("r1"), "c1:evt_9|2026-01-01T00:00:00+00:00~turn_1|");
    offBuild();
    offRuns(); offAgain();
    w.settle();
    expect(w.opened).toHaveLength(2);
    // Renewed (the server's `bye`): the exact union again, resuming where it was — the cursor's
    // event part on the shell's events-only URL.
    w.last().emit("bye");
    expect(w.opened).toHaveLength(3);
    expect(w.last().url).toBe("/api/events/stream?project_id=p&last_event_id=evt_9");
    // Asking for MORE than it streams reopens it for both, so moving back is not another reopen.
    w.last().send({ id: "evt_12", event_type: "code_task.started", project_id: "p", data: {} }, "evt_12");
    const offSteps = w.hub.subscribe({ sources: ["step"] });
    w.settle();
    expect(w.last().url).toContain("sources=event%2Cstep");
    // A grow-reopen resumes where the last connection was: its cursor rides the URL.
    expect(w.last().url).toContain("last_event_id=evt_12");
    offSteps();
    w.settle();
    expect(w.opened).toHaveLength(4);
    offShell();
    w.settle();
    expect(w.last().closed).toBe(true);
  });

  it("gives a run's transcript only to that run's subscribers, and the shell only events", () => {
    const w = world();
    const mine: LiveRow[] = [];
    const other: LiveRow[] = [];
    const shellSaw: string[] = [];
    w.hub.subscribe({ sources: ["turn"], runIds: ["r1"], onRow: (r) => mine.push(r) });
    w.hub.subscribe({ sources: ["turn"], runIds: ["r2"], onRow: (r) => other.push(r) });
    const shell = w.hub.eventsSource();
    shell.onmessage = (m) => shellSaw.push(JSON.parse(m.data).event_type);
    w.settle();
    w.last().send(turn("r1"));
    w.last().send({ id: "evt_1", event_type: "code_task.started", project_id: "p", data: {} });
    expect(mine.map((r) => r.id)).toEqual(["turn_1"]);
    expect(other).toEqual([]);
    expect(shellSaw).toEqual(["code_task.started"]);
    expect(mine[0].data.arg).toBe("ls");
  });

  it("says connected on `ready`, down on an error, and asks for the snapshot on ready and resync", () => {
    const w = world();
    const states: boolean[] = [];
    const ready: string[] = [];
    w.hub.subscribe({ sources: ["step"], onState: (up) => states.push(up), onReady: (why) => ready.push(why) });
    w.settle();
    expect(w.hub.connected()).toBe(false);
    w.last().emit("ready");
    expect(w.hub.connected()).toBe(true);
    w.last().onerror?.({});
    expect(w.hub.connected()).toBe(false);
    w.last().emit("ready");
    w.last().emit("resync");
    expect(states).toEqual([true, false, true]);
    expect(ready).toEqual(["ready", "ready", "resync"]);
  });

  it("reopens by closing first (never two connections), resumes, and gives each row once", () => {
    // Two connections at once starved the browser's pool (connection starvation, 2026-12-09):
    // the old one stayed until the new said `ready`, and under a full pool it never did.
    const w = world();
    const rows: string[] = [];
    const ready: string[] = [];
    w.hub.subscribe({ sources: ["step"], onRow: (r) => rows.push(r.id), onReady: (why) => ready.push(why) });
    w.settle();
    const first = w.last();
    first.emit("ready");
    const step = (id: string) => ({ source: "step", id, event_type: "workflow.step_state", data: { run_id: "w1" } });
    first.send(step("s1"), "evt_1");
    // The union changes: the old connection closes BEFORE the new one opens.
    w.hub.subscribe({ sources: ["turn"], runIds: ["r1"] });
    w.settle();
    const second = w.last();
    expect(second).not.toBe(first);
    expect(first.closed).toBe(true);
    expect(w.opened.filter((s) => !s.closed)).toHaveLength(1);
    expect(second.url).toContain("last_event_id=evt_1");
    // Down until the new one is caught up; then every subscriber reads its snapshot (state rows
    // are not replayed, so the gap is covered by the read on `ready`).
    expect(w.hub.connected()).toBe(false);
    second.send(step("s1"));         // the same row on the new connection: not again
    second.emit("ready");
    expect(w.hub.connected()).toBe(true);
    second.send(step("s2"));
    expect(rows).toEqual(["s1", "s2"]);
    expect(ready).toEqual(["ready", "ready"]);
    // The server says it is ending this stream: it closes, and the next one opens at once.
    second.emit("bye");
    expect(second.closed).toBe(true);
    expect(w.last()).not.toBe(second);
    expect(w.opened.filter((s) => !s.closed)).toHaveLength(1);
  });

  it("never connects without EventSource, so every subscriber keeps its fallback", () => {
    const hub = createLiveHub({ open: null, setTimer: (fn) => { fn(); return 0; }, clearTimer: () => {} });
    hub.subscribe({ sources: ["turn"], runIds: ["r1"] });
    expect(hub.url()).toBeNull();
    expect(hub.connected()).toBe(false);
  });

  it("reads an event row as source event and refuses what is not a row", () => {
    expect(parseRow(JSON.stringify({ id: "e", event_type: "x" }))?.source).toBe("event");
    expect(parseRow("not json")).toBeNull();
    expect(parseRow(JSON.stringify({ id: "e", event_type: "x", source: "bogus" }))).toBeNull();
  });
});
