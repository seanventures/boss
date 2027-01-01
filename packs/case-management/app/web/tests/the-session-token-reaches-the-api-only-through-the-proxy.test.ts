// @vitest-environment node
/** The web-to-API auth handoff (lib/proxy.ts): the httpOnly session cookie becomes the pack
 *  API's bearer header; no other cookie, and nothing else of the browser, goes through. */
import { describe, expect, it, vi } from "vitest";

import { POST as session } from "../app/session/route";
import { apiOrigin, forward, sessionCookie } from "../lib/proxy";

function upstream(status = 200, body: unknown = { ok: true }) {
  return vi.fn(async (_url: string, _init?: RequestInit) =>
    new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", "set-cookie": "x=1" } }));
}

describe("the proxy", () => {
  it("turns the session cookie into the bearer token and drops every other cookie", async () => {
    const f = upstream();
    const req = new Request("http://web.test/v1/packs/case-mgmt/cases/CASE-2026-0001/transition?x=1", {
      method: "POST", body: JSON.stringify({ action: "approve" }),
      headers: { cookie: "theme=dark; cm_session=tok-mlro-1; other=1", "content-type": "application/json", "x-request-id": "r-1" },
    });
    const res = await forward(req, "http://127.0.0.1:4100", f as unknown as typeof fetch);
    const [url, init] = f.mock.calls[0];
    expect(url).toBe("http://127.0.0.1:4100/v1/packs/case-mgmt/cases/CASE-2026-0001/transition?x=1");
    const h = new Headers(init!.headers);
    expect(h.get("authorization")).toBe("Bearer tok-mlro-1");
    expect(h.get("cookie")).toBeNull();
    expect(h.get("x-request-id")).toBe("r-1");
    expect(new TextDecoder().decode(init!.body as ArrayBuffer)).toBe('{"action":"approve"}');
    expect(res.status).toBe(200);
    expect(res.headers.get("set-cookie")).toBeNull();
  });

  it("passes the API's refusal through, and says so when the API is down", async () => {
    const refused = await forward(new Request("http://web.test/v1/packs/case-mgmt/me"), "http://api", upstream(401, { reason: "sign in first" }) as unknown as typeof fetch);
    expect(refused.status).toBe(401);
    const down = await forward(new Request("http://web.test/v1/packs/case-mgmt/me"), "http://api",
      (async () => { throw new TypeError("connect ECONNREFUSED"); }) as unknown as typeof fetch);
    expect(down.status).toBe(502);
    expect((await down.json()).reason).toMatch(/not answering/);
  });

  it("forwards only the pack API's path", async () => {
    const f = upstream();
    expect((await forward(new Request("http://web.test/v1/projects"), "http://api", f as unknown as typeof fetch)).status).toBe(404);
    expect(f).not.toHaveBeenCalled();
  });

  it("finds the API on the runtime contract's first internal port", () => {
    expect(apiOrigin({ BOSS_SANDBOX_LOOPBACK_PORT_START: "41020" })).toBe("http://127.0.0.1:41020");
    expect(apiOrigin({ CASE_API_PORT: "5000", BOSS_SANDBOX_LOOPBACK_PORT_START: "41020" })).toBe("http://127.0.0.1:5000");
  });
});

describe("the session", () => {
  it("stores the token httpOnly, SameSite=Strict, scoped to the proxy path, and clears it on sign-out", async () => {
    const form = new FormData(); form.set("token", "tok-mlro-1");
    const res = await session(new Request("https://web.test/session", { method: "POST", body: form }));
    expect(res.status).toBe(303);
    expect(res.headers.get("location")).toBe("/");
    expect(res.headers.get("set-cookie")).toBe(sessionCookie("tok-mlro-1", true));
    expect(res.headers.get("set-cookie")).toMatch(/^cm_session=tok-mlro-1; Path=\/v1\/packs\/case-mgmt; HttpOnly; SameSite=Strict; Secure/);
    const out = new FormData(); out.set("signout", "1");
    const gone = await session(new Request("https://web.test/session", { method: "POST", body: out }));
    expect(gone.headers.get("set-cookie")).toMatch(/^cm_session=; .*Max-Age=0/);
    expect(gone.headers.get("location")).toBe("/signin");
  });
});
