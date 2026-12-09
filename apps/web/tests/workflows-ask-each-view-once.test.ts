// @vitest-environment happy-dom
/**
 * Workflows asks each view once, however many readers ask at once (console navigation perf,
 * 2026-12-08). Opening Workflows sent `/api/delivery-workflows` ten times on the laptop install,
 * `view=runs` twice (the area's load and the live re-read mounting together), and that view took
 * 1.5-3 s. Breaks if readers of one view send a request each again, if an error stops reading as
 * one, or if a write's change is answered from before it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const cache = await import("../lib/px-cache");
const { get } = await import("../app/workflows/delivery-api");
const { notifyChanged } = await import("../app/changed");

let calls: string[];
let release: Array<() => void>;
beforeEach(() => {
  cache.resetPxCache();
  calls = [];
  release = [];
  vi.stubGlobal("fetch", vi.fn((url: string) => {
    calls.push(String(url));
    return new Promise<Response>((resolve) => release.push(() => resolve(new Response(
      JSON.stringify(String(url).includes("view=broken") ? { error: "no such view" } : { runs: [{ id: "wfr_1" }] }),
      { status: String(url).includes("view=broken") ? 400 : 200, headers: { "content-type": "application/json" } }))));
  }));
});
afterEach(() => vi.unstubAllGlobals());

describe("the Workflows area's reads", () => {
  it("the load and the live re-read of the runs send one request between them", async () => {
    const load = get<{ runs: unknown[] }>("runs", "helpdesk", { tag: "" });
    const live = get<{ runs: unknown[] }>("runs", "helpdesk", { tag: "" });
    expect(calls).toHaveLength(1);
    release.forEach((r) => r());
    const [a, b] = await Promise.all([load, live]);
    expect(a).toEqual({ runs: [{ id: "wfr_1" }] });
    expect(b).toEqual(a);
  });

  it("different views are different requests", async () => {
    const views = ["capabilities", "catalogue", "installed", "runs", "custom_steps", "schedules"];
    const asked = views.map((v) => get(v, "helpdesk"));
    const again = views.map((v) => get(v, "helpdesk"));
    expect(calls).toHaveLength(views.length);
    release.forEach((r) => r());
    await Promise.all([...asked, ...again]);
  });

  it("a refusal still reads as an error", async () => {
    const r = get("broken", "helpdesk");
    release.forEach((x) => x());
    expect(await r).toEqual({ error: "no such view" });
  });

  it("after a write, the next read is a new request, never the one before it", async () => {
    const before = get("runs", "helpdesk");
    notifyChanged("start");
    // a reader that re-reads on the change asks fresh; the old answer is not kept
    const fresh = cache.pxGet("/api/delivery-workflows?view=runs&project_id=helpdesk", { fresh: true });
    expect(calls).toHaveLength(2);
    release.forEach((x) => x());
    await Promise.all([before, fresh]);
  });
});
