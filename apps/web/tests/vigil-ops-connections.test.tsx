// @vitest-environment happy-dom

/**
 * Connections (MCP) for the Operations project (urgent: the operator could not reach Atlassian's
 * "Use my own account"). Vigil lists the Operations project's MCP servers with each one's sign-in
 * state, starts a per-person sign-in, links into that project's Skills & MCP drawer, and says so
 * when the viewer cannot read the project.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { opsMcpHref, signInState } from "../app/vigil/ops-connections";
import type { McpServer } from "../lib/kit-api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

const server = (id: string, p: Partial<McpServer> = {}) => ({
  id, name: id, url: "https://mcp.example.test/mcp", enabled: true, risk_tier: 0, data_boundary: "internal", trusted: true, reachable: true,
  tools: [], tool_policy: {}, tool_risk_overrides: {}, provenance: {}, publisher: {},
  auth: { type: "oauth", header_name: null, set: false }, credential_policy: "per_user", auth_status: "not_connected", ...p,
}) as McpServer;

let calls: { url: string; method: string; body: Record<string, unknown> | null }[] = [];
let routes: Record<string, { status?: number; body: unknown }> = {};
let host: HTMLDivElement;
let root: Root | null = null;
beforeEach(() => {
  calls = []; routes = {};
  host = document.createElement("div"); document.body.appendChild(host);
  window.history.replaceState(null, "", "/?org=o1&project_id=p_app&area=tasks&view=signals");
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input); const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : null;
    calls.push({ url, method, body });
    const key = method === "POST" ? `POST ${String(body?.action)}` : url.includes("view=credentials") ? `creds ${new URL(url, "http://x").searchParams.get("server_id")}` : "list";
    const r = routes[key] ?? { status: 404, body: { error: "not found" } };
    return new Response(JSON.stringify(r.body), { status: r.status ?? 200, headers: { "content-type": "application/json" } });
  }));
});
afterEach(async () => { await act(async () => { root?.unmount(); }); root = null; host.remove(); vi.unstubAllGlobals(); });
const mount = async (el: React.ReactElement) => {
  root = createRoot(host);
  await act(async () => { root!.render(el); });
  for (let i = 0; i < 8; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
};

describe("sign-in state", () => {
  it("says, per server, whose account a call uses and whether Sign in is the viewer's to press", () => {
    const creds = (credentials: unknown[], policy = "per_user") => ({ server_id: "s", credential_policy: policy, auth_status: null, credentials, you: null }) as never;
    expect(signInState(server("a"), creds([]))).toEqual({ words: "You: not signed in", tone: "warn", canSignIn: true });
    expect(signInState(server("a"), creds([{ id: "c", subject_kind: "user", subject_id: "me", kind: "oauth", connected_as: "me@x.test", status: "active", updated_at: null, mine: true }])))
      .toEqual({ words: "You: connected as me@x.test", tone: "ok", canSignIn: false });
    expect(signInState(server("a"), creds([{ id: "c", subject_kind: "user", subject_id: "me", kind: "oauth", connected_as: null, status: "needs_reauth", updated_at: null, mine: true }])).canSignIn).toBe(true);
    expect(signInState(server("a", { credential_policy: "shared" }), creds([], "shared")).canSignIn).toBe(false);
    expect(signInState(server("a", { auth: { type: "none", header_name: null, set: false } }), null).words).toBe("No sign-in needed");
  });

  it("links into the Operations project's Skills & MCP, one server's drawer, keeping the org", () => {
    const q = new URLSearchParams(opsMcpHref("ops_1", "mcp_13d245af9e0b43dda939").slice(1));
    expect([q.get("org"), q.get("project_id"), q.get("area"), q.get("section"), q.get("mcp"), q.get("view")])
      .toEqual(["o1", "ops_1", "skills", "mcp", "mcp_13d245af9e0b43dda939", null]);
  });
});

describe("Connections (MCP)", () => {
  it("lists the Operations project's servers and starts the viewer's own sign-in in a new tab", async () => {
    routes.list = { body: { items: [server("mcp_atlassian", { name: "Atlassian" }), server("mcp_grafana", { name: "Grafana", credential_policy: "shared" })] } };
    routes["creds mcp_atlassian"] = { body: { server_id: "mcp_atlassian", credential_policy: "per_user", auth_status: "not_connected", credentials: [], you: null } };
    routes["creds mcp_grafana"] = { body: { server_id: "mcp_grafana", credential_policy: "shared", auth_status: "connected",
      credentials: [{ id: "c1", subject_kind: "org", subject_id: "o", kind: "oauth", connected_as: "ops@x.test", status: "active", updated_at: null }], you: null } };
    routes["POST oauth_mine"] = { body: { redirect: "https://auth.atlassian.test/authorize?state=s" } };
    const tab = { opener: {}, closed: false, location: { replace: vi.fn() }, close: vi.fn() };
    vi.stubGlobal("open", vi.fn(() => tab));
    const { OpsConnections } = await import("../app/vigil/ops-connections");
    await mount(<OpsConnections projectId="ops_1" />);
    expect(calls[0].url).toContain("project_id=ops_1");
    expect(host.querySelector('[data-testid="vg-ops-mcp-state-mcp_atlassian"]')?.textContent).toBe("You: not signed in");
    expect(host.querySelector('[data-testid="vg-ops-mcp-state-mcp_grafana"]')?.textContent).toBe("Shared: connected as ops@x.test");
    expect(host.querySelector('[data-testid="vg-ops-mcp-signin-mcp_grafana"]')).toBeNull();
    const open = new URLSearchParams((host.querySelector('[data-testid="vg-ops-mcp-open-mcp_atlassian"]')?.getAttribute("href") ?? "").slice(1));
    expect([open.get("project_id"), open.get("area"), open.get("mcp")]).toEqual(["ops_1", "skills", "mcp_atlassian"]);
    await act(async () => { (host.querySelector('[data-testid="vg-ops-mcp-signin-mcp_atlassian"]') as HTMLButtonElement).click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    const sent = calls.find((c) => c.method === "POST");
    expect(sent?.body).toMatchObject({ action: "oauth_mine", project_id: "ops_1", server_id: "mcp_atlassian" });
    expect(tab.opener).toBeNull();
    expect(tab.location.replace).toHaveBeenCalledWith("https://auth.atlassian.test/authorize?state=s");
    // Back from the provider's tab: the list reads again.
    const before = calls.filter((c) => c.method === "GET").length;
    await act(async () => { window.dispatchEvent(new Event("focus")); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    expect(calls.filter((c) => c.method === "GET").length).toBeGreaterThan(before);
  });

  it("says so when the viewer cannot read the Operations project", async () => {
    routes.list = { status: 403, body: { error: "forbidden" } };
    const { OpsConnections } = await import("../app/vigil/ops-connections");
    await mount(<OpsConnections projectId="ops_1" />);
    expect(host.querySelector('[data-testid="vg-ops-connections-refused"]')?.textContent).toContain("cannot read the Operations project");
    expect(host.querySelector('[data-testid^="vg-ops-mcp-"]')).toBeNull();
  });
});
