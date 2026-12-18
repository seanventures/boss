// @vitest-environment happy-dom
/**
 * Security audit C-03: a loopback/LAN MCP server is refused by the SSRF guard until someone allows
 * it. The person adding it does that here — "Allow this private address" — with no env editing;
 * the API stores and audits the allowance on Add. Skills & MCP says how many existing servers the
 * upgrade allowlisted.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { $, cleanup, click, render, type } from "./_helpers/kit-render";
import { clone, installKitApi, KITS, SERVERS } from "./_helpers/kit-api";

const { AddMcpSheet } = await import("../app/skills/add-mcp-sheet");

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("Allow this private address", () => {
  it("is offered when the test says private, retests with it, and is sent with Add", async () => {
    const calls = installKitApi(clone(KITS.fresh), (_url, body) => {
      if (body?.action === "test") {
        return body.allow_private
          ? { ok: true, tools: [{ name: "query" }], latency_ms: 1, error: null, private_address: false }
          : { ok: false, tools: [], latency_ms: 1, error: "MCP server: host.docker.internal (192.168.65.254) is a loopback, private or link-local address.", private_address: true };
      }
      return body?.action === "register" ? { ...SERVERS[0], id: "mcp_grafana", name: "grafana" } : undefined;
    });
    await render(<AddMcpSheet projectId="p1" actor="ceo" onClose={() => {}} onAdded={() => {}} />);
    await type('[data-testid="kit-custom-url"]', "http://host.docker.internal:8001/mcp");
    await click('[data-testid="kit-add-test"]');
    expect($('[data-testid="kit-add-allow-private"]')).not.toBeNull();
    await click('[data-testid="kit-add-allow-private"]');
    const tests = calls.filter((c) => c.body?.action === "test").map((c) => c.body!.allow_private);
    expect(tests).toEqual([false, true]);
    expect($('[data-testid="kit-add-private-allowed"]')).not.toBeNull();
    expect($('[data-testid="kit-add-ok"]')).not.toBeNull();
    await click('[data-testid="kit-add-save"]');
    const register = calls.find((c) => c.body?.action === "register")!;
    expect(register.body!.server).toMatchObject({ url: "http://host.docker.internal:8001/mcp", allow_private_address: true });
  });

  it("a public server is never sent with an allowance", async () => {
    const calls = installKitApi(clone(KITS.fresh), (_url, body) =>
      body?.action === "test" ? { ok: true, tools: [], latency_ms: 1, error: null }
        : body?.action === "register" ? { ...SERVERS[0], id: "mcp_pub", name: "pub" } : undefined);
    await render(<AddMcpSheet projectId="p1" actor="ceo" onClose={() => {}} onAdded={() => {}} />);
    await type('[data-testid="kit-custom-url"]', "https://mcp.public.example.com/mcp");
    await click('[data-testid="kit-add-test"]');
    expect($('[data-testid="kit-add-allow-private"]')).toBeNull();
    await click('[data-testid="kit-add-save"]');
    expect(calls.find((c) => c.body?.action === "register")!.body!.server).not.toHaveProperty("allow_private_address");
  });
});

const { McpServersSection } = await import("../app/skills/mcp-servers");

describe("Skills & MCP after the upgrade", () => {
  it("says how many existing servers were allowlisted on upgrade", async () => {
    installKitApi(clone(KITS.fresh), (url, _body, method) =>
      url.startsWith("/api/mcp?project_id=") && method === "GET"
        ? { items: [], private_allowed_on_upgrade: { count: 2, at: "2026-12-18T00:00:00Z", servers: [
            { server_id: "mcp_g", name: "grafana", destination: "http://host.docker.internal:8001" },
            { server_id: "mcp_b", name: "bridge", destination: "http://127.0.0.1:7777" }] } }
        : undefined);
    await render(<McpServersSection projectId="p1" actor="ceo" crew={[]} abilities={[]} query="" openId={null}
                                    onOpen={() => {}} onAdd={() => {}} version={0} onKitChanged={() => {}} />);
    const notice = $('[data-testid="kit-mcp-upgrade-notice"]');
    expect(notice).not.toBeNull();
    expect(notice!.textContent).toContain("2 existing servers were allowlisted on upgrade");
    expect(notice!.getAttribute("data-tip")).toContain("grafana: http://host.docker.internal:8001");
  });
});

const { McpDrawer } = await import("../app/skills/mcp-drawer");

describe("an existing server refused for its private address", () => {
  it("offers Allow this private address in its drawer and sends it", async () => {
    const calls = installKitApi(clone(KITS.fresh), (_url, body) =>
      body?.action === "update" ? { ...SERVERS[1], private_destination: "http://host.docker.internal:8001" } : undefined);
    const refused = { ...SERVERS[1], private_destination: null,
      last_error: "MCP server: host.docker.internal (192.168.65.254) is a loopback, private or link-local address." };
    await render(<McpDrawer projectId="p1" actor="ceo" server={refused as never} crew={[]} onClose={() => {}}
                            onChanged={() => {}} onRemoved={() => {}} />);
    await click('[aria-label="More"]');
    await click('[data-testid="kit-mcp-allow-private"]');
    expect(calls.find((c) => c.body?.action === "update")!.body!.changes).toEqual({ allow_private_address: true });
  });

  it("does not offer it when the server is already allowed or not refused", async () => {
    installKitApi(clone(KITS.fresh));
    await render(<McpDrawer projectId="p1" actor="ceo" server={{ ...SERVERS[1], private_destination: "http://x:1", last_error: "is a loopback, private or link-local address" } as never}
                            crew={[]} onClose={() => {}} onChanged={() => {}} onRemoved={() => {}} />);
    await click('[aria-label="More"]');
    expect($('[data-testid="kit-mcp-allow-private"]')).toBeNull();
  });
});
