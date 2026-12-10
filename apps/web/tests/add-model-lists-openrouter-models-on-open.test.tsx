// @vitest-environment happy-dom
/**
 * RE-WALK 4 R4-15: Setup › Models › Add model › API key › OpenRouter showed 0 suggestions in the
 * Model field, although GET /v1/setup/models/openrouter/catalogue?project_id= lists 475 models.
 * Opening the sheet sent the list as a step-up-gated POST (model_provider:manage) with no key.
 *
 * Now: opening reads the catalogue (GET, with the project's scope) and fills the datalist; only a
 * pasted key goes by POST (never in a URL), and a refused POST falls back to the read.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

import { board } from "./_helpers/setup-fixtures";
import { fakeApi, flush, mountBoard, q, type, type Mounted } from "./_helpers/setup-board";

let mounted: Mounted | null = null;
afterEach(() => { mounted?.unmount(); mounted = null; vi.unstubAllGlobals(); vi.useRealTimers(); });

const MANY = Array.from({ length: 475 }, (_, i) => `vendor/model-${i}`);

describe("Add model › OpenRouter suggests the catalogue's models", () => {
  it("opening the sheet reads the catalogue with the project's scope, and every model is offered", async () => {
    const api = fakeApi(board());
    api.answer = (c) => (c.url.includes("catalogue=") ? { status: 200, body: { models: MANY, prices: {} } } : null);
    mounted = await mountBoard(api.view, "?area=setup&add=openrouter", true, "setup");
    await flush();
    const reads = api.calls.filter((c) => c.method === "GET" && c.url.includes("catalogue=openrouter"));
    expect(reads.length).toBeGreaterThan(0);
    expect(reads[0].url).toContain("project_id=p");
    // No write on open: the list is a read.
    expect(api.calls.filter((c) => c.op === "model_catalogue")).toHaveLength(0);
    expect(document.querySelectorAll("#su-model-options option")).toHaveLength(475);
    expect(q(document.body, "su-model-name")!.getAttribute("list")).toBe("su-model-options");
  });

  it("a pasted key lists by POST (the key in the body), and a refused POST keeps the read's list", async () => {
    const api = fakeApi(board());
    api.answer = (c) => {
      if (c.op === "model_catalogue") return { status: 401, body: { error: "step_up_required" } };
      if (c.url.includes("catalogue=")) return { status: 200, body: { models: ["a/one", "b/two"], prices: {} } };
      return null;
    };
    mounted = await mountBoard(api.view, "?area=setup&add=openrouter", true, "setup");
    await flush();
    await type(q(document.body, "su-model-key"), "sk-or-not-a-real-key-000");
    await new Promise((r) => setTimeout(r, 450));
    await flush();
    const posts = api.calls.filter((c) => c.op === "model_catalogue");
    expect(posts).toHaveLength(1);
    expect(posts[0].url).not.toContain("sk-or");
    expect(Array.from(document.querySelectorAll("#su-model-options option")).map((o) => o.getAttribute("value")))
      .toEqual(["a/one", "b/two"]);
  });
});
