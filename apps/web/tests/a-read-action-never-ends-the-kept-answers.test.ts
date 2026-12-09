// @vitest-environment happy-dom
/**
 * A read server action never ends the console's kept answers; a write always does (review of
 * #505/#506).
 *
 * lib/px-cache.ts ends every kept answer on any successful same-origin non-read — and a server
 * action is a POST whatever it does. The console still loads panels through read actions: the
 * Task Shepherd's overview every 20 s, a deployment's status every 4 s, a build's activity, a
 * chat's messages. Each emptied every kept answer. Whether an action only reads is said in ONE
 * place: the permission it declares (`x:read`, passed to callAction), or `{ read: true }` for a
 * read under another permission.
 *
 * Breaks if a read action's POST ends the kept answers, if a write's does not (even beside a
 * read), if a load/get/list/read action is called without saying it reads, or if a person's
 * Retry shares a request sent before the press.
 */
import { readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { codeOnly } from "./_helpers/source";

const cache = await import("../lib/px-cache");
const { callAction } = await import("../lib/call-action");

const keptKeys = () => Object.keys(window.sessionStorage).filter((k) => k.startsWith("boss.px1:"));
/** What Next does for a server action: a POST to the page with `Next-Action`. */
const serverAction = (id: string) => async () => {
  await fetch("", { method: "POST", headers: { "Next-Action": id, Accept: "text/x-component" } });
  return { ok: true };
};

beforeEach(async () => {
  cache.resetPxCache();
  window.sessionStorage.clear();
  cache.setPxCacheScope("prn_operator");
  vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 200 })));
  await cache.pxGet("/v1/projects/summary");
  expect(keptKeys()).toHaveLength(1);
});
afterEach(() => vi.unstubAllGlobals());

describe("server actions", () => {
  it("a read action (its declared x:read) keeps every kept answer", async () => {
    await callAction(serverAction("shepherd_overview"), undefined, "autopilot:read")();
    await callAction(serverAction("deployment"), undefined, "deployment:read")();
    expect(keptKeys()).toHaveLength(1);
    expect(cache.cachedPx("/v1/projects/summary")).not.toBeNull();
  });

  it("a read under another permission says so with { read: true }", async () => {
    await callAction(serverAction("thread_messages"), undefined, "assistant:chat", { read: true })();
    expect(keptKeys()).toHaveLength(1);
  });

  it("a write action ends them", async () => {
    await callAction(serverAction("approve"), undefined, "decision:approve" as never)();
    expect(keptKeys()).toEqual([]);
  });

  it("a write beside a read still ends them: a race can only end them once too often", async () => {
    let release!: () => void;
    const slowRead = async () => { await new Promise<void>((r) => { release = r; }); return serverAction("read")(); };
    const reading = callAction(slowRead, undefined, "autopilot:read")();
    await callAction(serverAction("start"), undefined, "workflow_run:start" as never)();
    expect(keptKeys()).toEqual([]);
    release();
    await reading;
  });

  it("an action called without callAction (a form's action) counts as a write", async () => {
    await serverAction("form")();
    expect(keptKeys()).toEqual([]);
  });
});

describe("a person's Retry", () => {
  it("sends its own request, never the one already in flight", async () => {
    let n = 0;
    vi.stubGlobal("fetch", vi.fn(async () => { n += 1; return new Response("{}", { status: 200 }); }));
    const poll = cache.pxGet("/v1/projects/p/runs");
    const retry = cache.pxGet("/v1/projects/p/runs", { own: true });
    expect(retry).not.toBe(poll);
    expect(n).toBe(2);
    await Promise.all([poll, retry]);
  });
});

// ── every load says it reads ─────────────────────────────────────────────────────────────────

function sources(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (name === "node_modules" || name.startsWith(".")) continue;
    if (statSync(path).isDirectory()) sources(path, out);
    else if (/\.(ts|tsx)$/.test(name) && !/\.test\./.test(name)) out.push(path);
  }
  return out;
}

it("every load/get/list/read action is called saying it reads (x:read, or { read: true })", () => {
  const offenders: string[] = [];
  for (const file of ["app", "lib", "components"].flatMap((d) => sources(d))) {
    const code = codeOnly(file);
    for (const m of code.matchAll(/callAction\(\s*((?:load|get|list|read)[A-Za-z]*Action)\s*,([^)]*)\)/g)) {
      const rest = m[2];
      if (/"[a-z_]+:read"/.test(rest) || /read:\s*true/.test(rest)) continue;
      offenders.push(`${file}: ${m[1]}`);
    }
  }
  expect(offenders, "a read action must say it reads, or its POST ends every kept answer").toEqual([]);
});
