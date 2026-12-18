/**
 * Security audit C-01 and C-11, on the console's side.
 *
 * C-01: the /v1 pass-through serves the API's answers on the console's origin, where a script
 * acts as the signed-in operator. The API sends a no-script CSP with every HTML answer; an HTML
 * answer that arrives without one gets the console's default here instead of running anything.
 *
 * C-11: an action table looked up with a request's key answered inherited keys ("constructor",
 * "__proto__", "toString"). Only a table's own entries answer now.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DEFAULT_RELAYED_HTML_CSP, guardRelayedHtml } from "../lib/html-csp";
import { ownEntry } from "../lib/own-key";

describe("guardRelayedHtml", () => {
  it("adds the no-script policy to HTML that came without one", () => {
    const h = guardRelayedHtml(new Headers({ "content-type": "text/html; charset=utf-8" }));
    expect(h.get("content-security-policy")).toBe(DEFAULT_RELAYED_HTML_CSP);
    expect(h.get("x-content-type-options")).toBe("nosniff");
    expect(DEFAULT_RELAYED_HTML_CSP).toContain("default-src 'none'");
    expect(DEFAULT_RELAYED_HTML_CSP).not.toContain("script-src");
  });

  it("keeps a policy the API chose, and leaves JSON alone", () => {
    const own = guardRelayedHtml(new Headers({ "content-type": "text/html", "content-security-policy": "sandbox" }));
    expect(own.get("content-security-policy")).toBe("sandbox");
    const json = guardRelayedHtml(new Headers({ "content-type": "application/json" }));
    expect(json.get("content-security-policy")).toBeNull();
  });
});

describe("the /v1 pass-through", () => {
  let reply: Response;
  beforeEach(() => {
    vi.stubEnv("BOSS_API_URL", "http://api.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => reply));
  });
  afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); vi.resetModules(); });

  async function get(path: string) {
    const { GET } = await import("../app/v1/[...path]/route");
    const req = new Request(`http://boss.example.test${path}`);
    return GET(req, { params: Promise.resolve({ path: path.split("?")[0].split("/").slice(2) }) });
  }

  it("an HTML answer without a policy reaches the browser with the no-script one", async () => {
    reply = new Response("<p>&lt;script&gt;</p>", { status: 400, headers: { "content-type": "text/html; charset=utf-8" } });
    const res = await get("/v1/channels/youtube/callback?error=x");
    expect(res.headers.get("content-security-policy")).toBe(DEFAULT_RELAYED_HTML_CSP);
  });

  it("the API's own policy is relayed unchanged", async () => {
    reply = new Response("<p>x</p>", {
      status: 200, headers: { "content-type": "text/html", "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'" },
    });
    const res = await get("/v1/mcp/oauth/callback?state=s");
    expect(res.headers.get("content-security-policy")).toBe("default-src 'none'; style-src 'unsafe-inline'");
  });
});

describe("ownEntry", () => {
  const TABLE: Record<string, string> = { stop: "/v1/stop" };
  it.each(["constructor", "__proto__", "toString", "hasOwnProperty", "valueOf"])("%s is not an action", (key) => {
    expect(ownEntry(TABLE, key)).toBeUndefined();
  });
  it("an own entry answers", () => {
    expect(ownEntry(TABLE, "stop")).toBe("/v1/stop");
  });
});

describe("the action routes refuse an inherited key", () => {
  afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); vi.resetModules(); });

  it.each([
    ["../app/api/app-deploy/route", { op: "constructor" }],
    ["../app/api/delivery-workflows/route", { action: "constructor", run_id: "r1" }],
    ["../app/api/setup/route", { op: "__proto__" }],
    ["../app/api/govern/route", { op: "toString" }],
  ])("%s", async (mod, body) => {
    vi.stubEnv("BOSS_API_URL", "http://api.example.test");
    const fetched = vi.fn(async () => Response.json({}));
    vi.stubGlobal("fetch", fetched);
    const { POST } = await import(mod);
    const res: Response = await POST(new Request("http://boss.example.test/api/x", {
      method: "POST", body: JSON.stringify(body), headers: { "content-type": "application/json" },
    }));
    expect(res.status).toBeGreaterThanOrEqual(400);
    expect(fetched).not.toHaveBeenCalled();
  });
});
