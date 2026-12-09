/**
 * EVERY LONG-LIVED REQUEST GOES THROUGH ONE PLACE (lib/long-lived.ts; connection starvation,
 * 2026-12-09).
 *
 * Over HTTP/1.1 a browser gives the console six connections, and a request that stays open holds
 * one for as long as it lasts. Two event streams per tab let three tabs hold all six. So:
 *
 *   * `new EventSource` is written in lib/long-lived.ts only: the browser's one event stream
 *     (lib/live-stream.ts, through openEventStream) and side streams (openSideStream);
 *   * the `text/event-stream` literal is in lib/long-lived.ts only (client code; the route
 *     handlers under app/api answer with it), and every streamed reply holds holdStream();
 *   * a side stream is one per tab, none while the tab is hidden, and restarts when shown;
 *   * the starved-navigation safety net (app/ConsoleShell.tsx) lets this tab's streams go and
 *     asks once more — never a reload — and requests in flight are counted.
 */
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";

import { afterEach, describe, expect, it, vi } from "vitest";

import {
  holdStream, looksStarved, openSideStream, registerStreamHolder, releaseStreamsHere,
  resetLongLivedForTests, resumeStreamsHere, STARVED_IN_FLIGHT, streamsOpenHere,
} from "../lib/long-lived";

const ROOT = join(__dirname, "..");

function sources(): { path: string; text: string }[] {
  const out: { path: string; text: string }[] = [];
  const walk = (dir: string) => {
    for (const name of readdirSync(dir)) {
      if (name === "node_modules" || name.startsWith(".")) continue;
      const full = join(dir, name);
      if (statSync(full).isDirectory()) { walk(full); continue; }
      if (!/\.(ts|tsx)$/.test(name) || /\.test\.tsx?$/.test(name)) continue;
      out.push({ path: relative(ROOT, full), text: readFileSync(full, "utf8") });
    }
  };
  for (const top of ["app", "lib", "components"]) walk(join(ROOT, top));
  return out;
}

/** Code without comments (a comment may name what it no longer does). */
const code = (text: string) => text.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/.*$/gm, "$1");

describe("long-lived requests go through one place", () => {
  const files = sources();
  const server = (p: string) => p.startsWith("app/api/");

  it("opens an EventSource only in lib/long-lived.ts", () => {
    const raw = files.filter((f) => /new\s+(window\.|globalThis\.)?EventSource\s*\(/.test(code(f.text)));
    expect(raw.map((f) => f.path)).toEqual(["lib/long-lived.ts"]);
  });

  it("opens the event stream only from the browser's one hub", () => {
    const users = files.filter((f) => f.path !== "lib/long-lived.ts" && /\bopenEventStream\b/.test(code(f.text)));
    expect(users.map((f) => f.path)).toEqual(["lib/live-stream.ts"]);
  });

  it("asks for a streamed reply only with STREAM_ACCEPT, and holds it until it ends", () => {
    const literal = files.filter((f) => !server(f.path) && f.path !== "lib/long-lived.ts"
      && /text\/event-stream/.test(code(f.text)));
    expect(literal.map((f) => f.path)).toEqual([]);
    const streamers = files.filter((f) => /\bSTREAM_ACCEPT\b/.test(code(f.text)) && f.path !== "lib/long-lived.ts");
    expect(streamers.length).toBeGreaterThanOrEqual(3);
    for (const f of streamers) {
      const body = code(f.text);
      expect({ file: f.path, holds: /holdStream\(\)/.test(body) && /release\(\)/.test(body) })
        .toEqual({ file: f.path, holds: true });
    }
  });

  it("the shell's safety net lets streams go and asks once more, never reloading", () => {
    const shell = code(readFileSync(join(ROOT, "app/ConsoleShell.tsx"), "utf8"));
    const at = shell.indexOf("const rescuedStreams");
    expect(at).toBeGreaterThan(0);
    const block = shell.slice(at, shell.indexOf("}, [softPending]);", at));
    expect(block).toContain("looksStarved(requestsInFlight())");
    expect(block).toContain("releaseStreamsHere()");
    expect(block).toContain("resumeStreamsHere()");
    expect(block).toContain("softLoadRef.current(asked.href, asked.key, true)");
    expect(block).not.toMatch(/location\.(reload|assign|replace)|location\.href\s*=/);
  });
});

class FakeES {
  static all: FakeES[] = [];
  readyState = 1;
  closed = false;
  onerror: (() => void) | null = null;
  listeners = new Map<string, ((ev: { data: string }) => void)[]>();
  constructor(readonly url: string) { FakeES.all.push(this); }
  addEventListener(type: string, fn: (ev: { data: string }) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), fn]);
  }
  emit(type: string, data = "") { for (const fn of this.listeners.get(type) ?? []) fn({ data }); }
  close() { this.closed = true; this.readyState = 2; }
}

function fakeTab() {
  FakeES.all = [];
  const listeners: (() => void)[] = [];
  const doc = { visibilityState: "visible", addEventListener: (_: string, fn: () => void) => listeners.push(fn) };
  vi.stubGlobal("window", { EventSource: FakeES });
  vi.stubGlobal("document", doc);
  return {
    hide: () => { doc.visibilityState = "hidden"; for (const fn of listeners) fn(); },
    show: () => { doc.visibilityState = "visible"; for (const fn of listeners) fn(); },
    open: () => FakeES.all.filter((s) => !s.closed),
  };
}

describe("side streams and the safety net", () => {
  afterEach(() => { resetLongLivedForTests(); vi.unstubAllGlobals(); });

  it("a side stream is one per tab, none while hidden, and restarts when shown", () => {
    const tab = fakeTab();
    const got: string[] = [];
    let restarts = 0;
    openSideStream("/api/preview-logs?preview_id=a", { events: { log: (d) => got.push(d) } });
    const b = openSideStream("/api/preview-logs?preview_id=b", {
      events: { log: (d) => got.push(d) }, onRestart: () => { restarts += 1; },
    });
    expect(tab.open().map((s) => s.url)).toEqual(["/api/preview-logs?preview_id=b"]);
    tab.open()[0].emit("log", "line 1");
    expect(got).toEqual(["line 1"]);
    tab.hide();
    expect(tab.open()).toHaveLength(0);
    expect(streamsOpenHere()).toBe(0);
    tab.show();
    expect(tab.open()).toHaveLength(1);
    expect(restarts).toBe(1);
    b.close();
    expect(tab.open()).toHaveLength(0);
  });

  it("looks starved only with requests queued AND a stream open; the net releases and resumes", () => {
    const tab = fakeTab();
    openSideStream("/api/preview-logs?preview_id=a", { events: {} });
    let hubHeld = 1;
    registerStreamHolder({ held: () => hubHeld, release: () => { hubHeld = 0; }, resume: () => { hubHeld = 1; } });
    const done = holdStream();
    expect(streamsOpenHere()).toBe(3);
    expect(looksStarved(STARVED_IN_FLIGHT - 1)).toBe(false);
    expect(looksStarved(STARVED_IN_FLIGHT)).toBe(true);
    done(); done();
    releaseStreamsHere();
    expect(streamsOpenHere()).toBe(0);
    expect(looksStarved(20)).toBe(false);
    expect(tab.open()).toHaveLength(0);
    resumeStreamsHere();
    expect(streamsOpenHere()).toBe(2);
    expect(tab.open()).toHaveLength(1);
  });

  it("counts the requests in flight (what the net reads)", async () => {
    vi.resetModules();
    vi.stubGlobal("window", { location: { href: "http://console.test/" }, addEventListener: () => {}, removeEventListener: () => {} });
    let answer: (r: Response) => void = () => {};
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((r) => { answer = r; })));
    const px = await import("../lib/px-cache");
    px.watchWrites();
    const pending = fetch("/v1/projects");
    expect(px.requestsInFlight()).toBe(1);
    answer(new Response("{}"));
    await pending;
    expect(px.requestsInFlight()).toBe(0);
  });
});
