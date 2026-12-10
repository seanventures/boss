/**
 * AN ALIAS AREA READS ITS DATA LIKE THE AREA IT NAMES (re-walk 4, R4-4).
 *
 * `/?area=approvals` drew "Decision API unavailable · API returned 403" and Needs you 0, while
 * `/?area=decisions` in the same session drew 12. A browser on this machine gets an alias as a
 * middleware REWRITE (no navigation), and that branch returned before the page's path header and
 * CSP were stamped. The render's inbox read is a writing GET's POST twin; without x-boss-path it
 * was not recognised as a page read, a page opened from a link (an extension, another site, plain
 * http) left with no Origin, and the API refused it `403 csrf_failed`.
 *
 * Held here: the alias's rewrite carries the same page headers (path, query, CSP) as the area
 * itself, and — through the real resolver — the inbox twin then leaves with the console's Origin.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

import { middleware } from "../middleware";
import { installIdentityResolver } from "../lib/identity/forward";

afterEach(() => {
  vi.doUnmock("next/headers");
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.resetModules();
  delete (globalThis as { __bossIdentityFetch?: true }).__bossIdentityFetch;
  delete (globalThis as { __bossFeedCache?: unknown }).__bossFeedCache;
  installIdentityResolver(async () => null);
});

/** A link opened from outside the console (a Chrome extension, a PR on GitHub). */
const LINK = { "sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document", accept: "text/html" };
const req = (path: string) => new NextRequest(`http://localhost:3000${path}`, {
  headers: { host: "localhost:3000", cookie: "__Host-boss_session=bss_owner", ...LINK } });

/** The request headers middleware hands the render (NextResponse's x-middleware-request-*). */
function forwarded(res: Response): Headers {
  const out = new Headers();
  for (const [k, v] of res.headers) if (k.startsWith("x-middleware-request-")) out.set(k.slice("x-middleware-request-".length), v);
  return out;
}

describe("?area=approvals renders with the same page headers as ?area=decisions", () => {
  it("the alias is a rewrite to decisions that carries the path, the query and the CSP", async () => {
    const alias = await middleware(req("/?org=org_boss&area=approvals"));
    expect(new URL(alias.headers.get("x-middleware-rewrite")!).searchParams.get("area")).toBe("decisions");
    const plain = await middleware(req("/?org=org_boss&area=decisions"));
    const a = forwarded(alias);
    const p = forwarded(plain);
    expect(a.get("x-boss-path")).toBe("/");
    expect(a.get("x-boss-path")).toBe(p.get("x-boss-path"));
    expect(a.get("x-boss-search")).toBe("?org=org_boss&area=decisions");
    expect(a.get("cookie")).toBe(p.get("cookie"));
    expect(a.get("content-security-policy")).toBeTruthy();
    expect(alias.headers.get("content-security-policy")).toBeTruthy();
  });

  it("the inbox twin of the alias's render leaves with the console's Origin (no 403)", async () => {
    const alias = await middleware(req("/?org=org_boss&area=approvals"));
    const incoming = new Headers({ ...LINK, host: "localhost:3000", cookie: "__Host-boss_session=bss_owner" });
    for (const [k, v] of forwarded(alias)) incoming.set(k, v);
    const sent: { url: string; headers: Headers }[] = [];
    vi.stubEnv("NEXT_RUNTIME", "nodejs");
    vi.stubEnv("BOSS_API_URL", "http://api.internal:8000");
    vi.doMock("next/headers", () => ({ headers: async () => incoming }));
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input instanceof Request ? input.url : input);
      const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined));
      sent.push({ url, headers });
      if (url.endsWith("/v1/identity/me")) return Response.json({ csrf_token: "csrf_owner" });
      if (headers.get("origin") !== "http://localhost:3000") return Response.json({ error: "csrf_failed" }, { status: 403 });
      return Response.json({ project_id: "p1", limit: null, offset: 0, items: [] });
    }));
    await (await import("../instrumentation")).register();
    const { fetchDecisionFeed } = await import("../lib/decisions");
    const feed = await fetchDecisionFeed("p1");
    expect(feed.blockedReason).toBeUndefined();
    expect(feed.apiReachable).toBe(true);
    expect(sent.find((s) => s.url.includes("/v1/decisions/inbox/load"))!.headers.get("origin")).toBe("http://localhost:3000");
  });
});
