/**
 * The feed cache hands every caller its own readable body, and never reuses Setup.
 *
 * ~1 load in 8 showed a red "Response.clone: Body has already been consumed" and a 502: the
 * server render and /api/setup asked for the same URL together, and the joiners cloned one
 * shared Response while another reader drained it. And a re-read straight after Replace token
 * got the 5-second-old view.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

const API = "http://api.test";

async function install(original: typeof fetch) {
  vi.resetModules();
  const g = globalThis as unknown as { __bossFeedCache?: true; fetch: typeof fetch };
  delete g.__bossFeedCache;
  g.fetch = original;
  const { installFeedCache } = await import("../lib/feed-cache");
  installFeedCache(API);
  return g.fetch;
}

afterEach(() => { vi.unstubAllGlobals(); });

describe("the feed cache", () => {
  it("gives concurrent callers of one URL each a body they can read, even as others drain", async () => {
    let calls = 0;
    const cached = await install((async () => {
      calls += 1;
      await new Promise((r) => setTimeout(r, 20));
      return new Response(JSON.stringify({ n: calls }), { status: 200 });
    }) as typeof fetch);
    const url = `${API}/v1/feed?x=1`;
    const answers = await Promise.all(Array.from({ length: 12 }, async () => {
      const r = await cached(url);
      return r.json();
    }));
    expect(calls).toBe(1);
    expect(answers.every((a) => a.n === 1)).toBe(true);
    // A completed entry is reused, and still readable many times over.
    for (let i = 0; i < 5; i += 1) expect((await (await cached(url)).json()).n).toBe(1);
  });

  it("passes an event stream straight through: its first bytes arrive before it ends (BOSSAPP-1510)", async () => {
    // The console's SSE proxy sends Accept: text/event-stream. Collapsing reads the whole body
    // first, so the stream sat here for its max_seconds and the browser saw no event at all.
    let push: (s: string) => void = () => {};
    const cached = await install((async () => new Response(new ReadableStream<Uint8Array>({
      start(c) { push = (s) => c.enqueue(new TextEncoder().encode(s)); },
    }), { status: 200, headers: { "content-type": "text/event-stream" } })) as typeof fetch);
    const r = await Promise.race([
      cached(`${API}/v1/events/stream?project_id=p`, { headers: { Accept: "text/event-stream" } }),
      new Promise<null>((res) => setTimeout(() => res(null), 500)),
    ]);
    expect(r, "the stream's response waited for its end").not.toBeNull();
    const reader = (r as Response).body!.getReader();
    push("event: ready\ndata: {}\n\n");
    const first = await reader.read();
    expect(new TextDecoder().decode(first.value)).toContain("event: ready");
    await reader.cancel();
  });

  it("never reuses a Setup read", async () => {
    let calls = 0;
    const cached = await install((async () => {
      calls += 1;
      return new Response(JSON.stringify({ n: calls }), { status: 200 });
    }) as typeof fetch);
    const url = `${API}/v1/setup?project_id=p`;
    expect((await (await cached(url)).json()).n).toBe(1);
    expect((await (await cached(url)).json()).n).toBe(2);
  });

  it("a write drops every kept read, so the page's re-read after a press is fresh", async () => {
    // The Passport gave an agent a skill and read the agent back through /api/agents: the read
    // came from this cache, 5s old, and the chip it had just given did not appear.
    let state = "before";
    const cached = await install((async (_u: RequestInfo | URL, init?: RequestInit) => {
      if ((init?.method ?? "GET") !== "GET") state = "after";
      return new Response(JSON.stringify({ state }), { status: 200 });
    }) as typeof fetch);
    const read = `${API}/v1/console/v2/agents/qa?project_id=p`;
    expect((await (await cached(read)).json()).state).toBe("before");
    expect((await (await cached(read)).json()).state).toBe("before");   // reused within the TTL
    await cached(`${API}/v1/role-skills`, { method: "POST", body: "{}" });
    expect((await (await cached(read)).json()).state).toBe("after");
  });
});
