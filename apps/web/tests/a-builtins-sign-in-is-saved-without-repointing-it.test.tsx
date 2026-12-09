// @vitest-environment happy-dom
/**
 * #514 review: saving a built-in's sign-in in the MCP drawer sent its unchanged mcp-tools URL
 * and first tested that URL as typed. Both now meet the internal-host refusal (R5-2), so the
 * drawer checks a server BOSS shipped through its saved row (the probe after the save) and
 * leaves an unchanged URL out of the edit.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { cleanup, click, render } from "./_helpers/kit-render";
import { clone, installKitApi, KITS, SERVERS } from "./_helpers/kit-api";

const { McpDrawer } = await import("../app/skills/mcp-drawer");

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

function save() {
  return Array.from(document.querySelectorAll<HTMLButtonElement>('[data-testid="kit-mcp-save"]'))[0];
}

describe("saving a server's sign-in", () => {
  it("a built-in at its own address: no typed test, and no url in the edit", async () => {
    const server = { ...SERVERS[0] };                     // web-intel at http://mcp-tools:8770/mcp
    const calls = installKitApi(clone(KITS.fresh), (url, body) => {
      if (body?.action === "update") return server;
      if (url.includes("check=now")) return { items: [{ ...server, reachable: true }] };
      if (url.includes("view=")) return { grants: [], credentials: [] };
      return undefined;
    });
    await render(<McpDrawer projectId="p1" actor="ceo" server={server as never} crew={[]}
      onClose={() => {}} onChanged={() => {}} onRemoved={() => {}} />);
    await click(save());
    expect(calls.filter((c) => c.body?.action === "test")).toHaveLength(0);
    const updates = calls.filter((c) => c.body?.action === "update");
    expect(updates).toHaveLength(1);
    expect(updates[0].body?.changes).not.toHaveProperty("url");
  });

  it("any other server is still tested as typed first", async () => {
    const server = { ...SERVERS[1], auth: { type: "none", header_name: null, set: false, last4: null } };
    const calls = installKitApi(clone(KITS.fresh), (url, body) => {
      if (body?.action === "test") return { ok: true, tools: [], latency_ms: 1, error: null };
      if (body?.action === "update") return server;
      if (url.includes("check=now")) return { items: [{ ...server, reachable: true }] };
      if (url.includes("view=")) return { grants: [], credentials: [] };
      return undefined;
    });
    await render(<McpDrawer projectId="p1" actor="ceo" server={server as never} crew={[]}
      onClose={() => {}} onChanged={() => {}} onRemoved={() => {}} />);
    await click(save());
    expect(calls.filter((c) => c.body?.action === "test")).toHaveLength(1);
  });
});
