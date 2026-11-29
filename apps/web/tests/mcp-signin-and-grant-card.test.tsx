// @vitest-environment happy-dom
/**
 * BOSSAPP-846..848 in the console: an OAuth server's drawer offers Sign in (and Reconnect when its
 * sign-in needs it), "Use my own account" when the server uses each person's account, the
 * credential policy as one control; the tools granted on request are listed with Revoke; and the
 * Grant card lists exactly the tools an agent asked for, with their tiers and why.
 */
import React, {act} from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { $, cleanup, click, render, type } from "./_helpers/kit-render";
import { clone, installKitApi, KITS, SERVERS } from "./_helpers/kit-api";

const { McpDrawer } = await import("../app/skills/mcp-drawer");
const { AddMcpSheet } = await import("../app/skills/add-mcp-sheet");
const { GrantAccessCard, grantOf } = await import("../app/skills/grant-card");

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const OAUTH_SERVER = { ...SERVERS[1], id: "mcps_lin", name: "linear", auth: { type: "oauth", header_name: null, set: false,
  last4: null, oauth: { authorization_server: "https://linear.app", client_source: "dynamic" } },
  auth_status: "needs_reauth", credential_policy: "per_user_fallback" };

function credentials(over: Record<string, unknown> = {}) {
  return { server_id: "mcps_lin", credential_policy: "per_user_fallback", auth_status: "needs_reauth",
           credentials: [{ id: "ccred_1", subject_kind: "org", subject_id: "org_1", kind: "oauth",
                           connected_as: "bot@acme.com", status: "needs_reauth", updated_at: null }],
           you: { ok: true, subject_kind: "org" }, ...over };
}

describe("signing in to an MCP server", () => {
  it("discovers only this imported server after personal OAuth sign-in", async () => {
    const server = { ...OAUTH_SERVER, tools: [], credential_policy: "per_user" };
    const calls = installKitApi(clone(KITS.fresh), (url) => {
      if (url.includes("view=credentials")) return credentials({credential_policy: "per_user",
        credentials:[{id:"mine",subject_kind:"user",mine:true,status:"active",kind:"oauth"}]});
      if (url.includes("check=now")) return {items:[{...server, reachable:true, tools:[{name:"search"}]}]};
      if (url.includes("view=access_grants")) return {grants:[]};
    });
    await render(<McpDrawer projectId="p1" actor="ceo" server={server as never} crew={[]}
      onClose={() => {}} onChanged={() => {}} onRemoved={() => {}} />);
    const probes = calls.filter(c => c.url.includes("check=now"));
    expect(probes.map(c => new URL(c.url,"https://example.test").searchParams.get("server_id"))).toEqual([server.id]);
    expect(document.body.textContent).toContain("Discovered 1 tool.");
  });
  it.each([false, true])("requires explicit read-only review confirmation: %s", async (approved) => {
    const server = { ...OAUTH_SERVER, trusted: true, risk_tier: 1,
      tool_risk_overrides: { other: 2 }, tools: [{ name: "search", description: "Search" }] };
    const calls = installKitApi(clone(KITS.fresh), (url, body) => {
      if (url.includes("view=credentials")) return credentials();
      if (url.includes("view=access_grants")) return { grants: [] };
      if (body?.action === "update") return server;
      return undefined;
    });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(approved);
    await render(<McpDrawer projectId="p1" actor="ceo" server={server as never} crew={[]}
      onClose={() => {}} onChanged={() => {}} onRemoved={() => {}} />);
    const button = Array.from(document.querySelectorAll("button")).find(item => item.textContent === "Review as read-only")!;
    await click(button);
    const updates = calls.filter(call => call.body?.action === "update");
    expect(updates).toHaveLength(approved ? 1 : 0);
    if (approved) expect(updates[0].body?.changes).toEqual({ tool_risk_overrides: { other: 2, search: 0 } });
    confirm.mockRestore();
  });
  it("separates account actions from settings and collapses advanced headers", async () => {
    installKitApi(clone(KITS.fresh), (url) => {
      if (url.includes("view=credentials")) return credentials({ credential_policy: "per_user", credentials: [] });
      if (url.includes("view=access_grants")) return { grants: [] };
      return undefined;
    });
    await render(<McpDrawer projectId="p1" actor="ceo" server={{ ...OAUTH_SERVER, credential_policy: "per_user" } as never}
                            crew={[]} onClose={() => {}} onChanged={() => {}} onRemoved={() => {}} />);
    const account = $('[data-testid="kit-section-account"]')!;
    const settings = $('[data-testid="kit-section-connection"]')!;
    expect(account.contains($('[data-testid="kit-mcp-signin-mine"]'))).toBe(true);
    expect(settings.contains($('[data-testid="kit-mcp-save"]'))).toBe(true);
    expect($('[data-testid="kit-mcp-url"]')!.compareDocumentPosition($('[data-testid="kit-mcp-save"]')!) & 4).toBe(4);
    expect($('.mcp-advanced')!.hasAttribute("open")).toBe(false);
    expect($('.mcp-heading')!.textContent).toContain("linear");
  });

  it.each([true, false])("reports personal credential save outcome without changing shared settings: %s", async (saved) => {
    const server = { ...OAUTH_SERVER, auth: { type: "bearer", set: false }, credential_policy: "per_user", reachable: true, tools: [] };
    const calls = installKitApi(clone(KITS.fresh), (url, body) => {
      if (url.includes("view=credentials")) return credentials({ credential_policy: "per_user", credentials: [] });
      if (url.includes("view=access_grants")) return { grants: [] };
      if (url.includes("check=now")) return { items: [server] };
      if (body?.action === "token_mine") return saved ? { subject_kind: "user" }
        : new Response(JSON.stringify({ error: "denied" }), { status: 403 });
      return undefined;
    });
    await render(<McpDrawer projectId="p1" actor="ceo" server={server as never} crew={[]} onClose={() => {}}
                            onChanged={() => {}} onRemoved={() => {}} />);
    await type('[data-testid="kit-mcp-personal-token"]', "test-only-personal-key");
    await click('[data-testid="kit-mcp-save-personal-token"]');
    expect($('[data-testid="kit-mcp-personal-result"]')!.textContent).toContain(saved ? "Connection verified" : "Could not save");
    expect(calls.some((call) => call.url.includes("check=now"))).toBe(saved);
    expect(calls.some((call) => call.body?.action === "update")).toBe(false);
  });

  it("stores a personal bearer through the own-credential route and clears the input", async () => {
    const calls = installKitApi(clone(KITS.fresh), (url, body) => {
      if (url.includes("view=credentials")) return credentials({ credential_policy: "per_user", credentials: [] });
      if (url.includes("view=access_grants")) return { grants: [] };
      if (body?.action === "token_mine") return { id: "personal-credential", subject_kind: "user" };
      return undefined;
    });
    const server = { ...OAUTH_SERVER, auth: { type: "bearer", set: false }, credential_policy: "per_user" };
    await render(<McpDrawer projectId="p1" actor="ceo" server={server as never} crew={[]} onClose={() => {}}
                            onChanged={() => {}} onRemoved={() => {}} />);
    const input = $('[data-testid="kit-mcp-personal-token"]') as HTMLInputElement;
    expect(input.type).toBe("password");
    expect($('[data-testid="kit-mcp-secret"]')).toBeNull();
    expect(($('[data-testid="kit-mcp-signin"]')!.compareDocumentPosition($('[data-testid="kit-mcp-url"]')!) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0).toBe(true);
    expect(($('[data-testid="kit-mcp-save-personal-token"]') as HTMLButtonElement).disabled).toBe(true);
    await type('[data-testid="kit-mcp-personal-token"]', "test-only-personal-key");
    await click('[data-testid="kit-mcp-save-personal-token"]');
    expect(calls.find((call) => call.body?.action === "token_mine")?.body).toMatchObject({
      server_id: OAUTH_SERVER.id, project_id: "p1", token: "test-only-personal-key",
    });
    expect(input.value).toBe("");
    expect(calls.some((call) => call.url.includes("check=now"))).toBe(true);
    expect($('[data-testid="kit-mcp-personal-result"]')!.textContent).toContain("could not be verified");
    expect(calls.some((call) => call.body?.action === "update")).toBe(false);
  });

  it("shows the shared sign-in needs a reconnect and opens the provider on Reconnect", async () => {
    const consent = { opener: {}, location: { replace: vi.fn() }, closed: false };
    const open = vi.fn(() => consent);
    vi.stubGlobal("open", open);
    const calls = installKitApi(clone(KITS.fresh), (url, body) => {
      if (url.includes("view=credentials")) return credentials();
      if (url.includes("view=access_grants")) return { grants: [] };
      if (body?.action === "oauth_start") return { redirect: "https://linear.app/oauth/authorize?state=s" };
      if (body?.action === "oauth_mine") return { redirect: "https://linear.app/oauth/authorize?state=m" };
      return undefined;
    });
    await render(<McpDrawer projectId="p1" actor="ceo" server={OAUTH_SERVER as never} crew={[]} onClose={() => {}}
                            onChanged={() => {}} onRemoved={() => {}} />);
    expect($('[data-testid="kit-mcp-auth-status"]')!.textContent).toBe("Needs reconnect");
    expect($('[data-testid="kit-mcp-secret"]')).toBeNull();               // no token field for OAuth
    expect($('[data-testid="kit-mcp-policy-per_user_fallback"]')!.getAttribute("aria-checked")).toBe("true");
    const reconnect = $('[data-testid="kit-mcp-signin-shared"]')!;
    expect(reconnect.textContent).toBe("Reconnect");
    await click('[data-testid="kit-mcp-signin-shared"]');
    expect(calls.find((c) => c.body?.action === "oauth_start")!.body).toMatchObject({ server_id: "mcps_lin", subject: "org" });
    expect(open).toHaveBeenCalledWith("about:blank", "_blank");
    expect(consent.opener).toBeNull();
    expect(consent.location.replace).toHaveBeenCalledWith("https://linear.app/oauth/authorize?state=s");
    const continueLink = Array.from(document.querySelectorAll("a")).find(link => link.textContent === "Continue sign-in")!;
    expect(continueLink.href).toBe("https://linear.app/oauth/authorize?state=s");
    expect(continueLink.rel).toBe("noopener noreferrer");
    // The server uses each person's account (else the shared one): "Use my own account".
    await click('[data-testid="kit-mcp-signin-mine"]');
    expect(calls.some((c) => c.body?.action === "oauth_mine")).toBe(true);
  });

  it("the credential policy is one control that writes the server's policy", async () => {
    const calls = installKitApi(clone(KITS.fresh), (url, body) => {
      if (url.includes("view=credentials")) return credentials();
      if (url.includes("view=access_grants")) return { grants: [] };
      if (body?.action === "credential_policy") return { credential_policy: body.policy };
      return undefined;
    });
    await render(<McpDrawer projectId="p1" actor="ceo" server={OAUTH_SERVER as never} crew={[]} onClose={() => {}}
                            onChanged={() => {}} onRemoved={() => {}} />);
    await click('[data-testid="kit-mcp-policy-per_agent"]');
    expect(calls.find((c) => c.body?.action === "credential_policy")!.body).toMatchObject({ policy: "per_agent" });
  });

  it("tools granted on request are listed where the agents are, with Revoke", async () => {
    const calls = installKitApi(clone(KITS.fresh), (url, body) => {
      if (url.includes("view=credentials")) return credentials();
      if (url.includes("view=access_grants")) return { grants: [{ id: "mag_1", server_id: "mcps_lin", role_key: "pm",
        tool: "create_issue", tier: 2, policy: "ask", status: "active", decision_id: "dec_1", reason: "file the bug",
        granted_by: "ceo", created_at: null }] };
      if (body?.action === "grant_revoke") return { id: "mag_1", status: "revoked" };
      return undefined;
    });
    await render(<McpDrawer projectId="p1" actor="ceo" server={OAUTH_SERVER as never} crew={[]} onClose={() => {}}
                            onChanged={() => {}} onRemoved={() => {}} />);
    expect($('[data-testid="kit-mcp-grant-pm-create_issue"]')!.textContent).toContain("Ask");
    await click('[data-testid="kit-mcp-grant-pm-create_issue"] button');
    expect(calls.find((c) => c.body?.action === "grant_revoke")!.body).toMatchObject({ grant_id: "mag_1" });
  });

  it.each(["personal", "shared"])("registers OAuth with the selected %s account and starts its sign-in", async account => {
    const action = account === "personal" ? "oauth_mine" : "oauth_start";
    const open = vi.fn();
    vi.stubGlobal("open", open);
    const calls = installKitApi(clone(KITS.fresh), (_url, body) => {
      if (body?.action === "register") return { ...OAUTH_SERVER, id: "mcps_new" };
      if (body?.action === action) return { redirect: "https://linear.app/authorize?x=1" };
      return undefined;
    });
    const added = vi.fn();
    await render(<AddMcpSheet projectId="p1" actor="ceo" onClose={() => {}} onAdded={added} />);
    const { type } = await import("./_helpers/kit-render");
    await type('[data-testid="kit-custom-name"]', "linear");
    await type('[data-testid="kit-custom-url"]', "https://mcp.linear.app/mcp");
    await click('[data-testid="kit-custom-auth-oauth"]');
    expect($('[data-testid="kit-custom-secret"]')).toBeNull();
    if (account === "shared") {
      const select = Array.from(document.querySelectorAll("select")).find(s => s.value === "personal")!;
      await act(async () => { select.value = "shared"; select.dispatchEvent(new Event("change", {bubbles:true})); });
    }
    await click('[data-testid="kit-add-save"]');
    expect(calls.some((c) => c.body?.action === "test")).toBe(false);
    expect(calls.find((c) => c.body?.action === "register")!.body!.server).toMatchObject({ auth: { type: "oauth" } });
    expect(calls.find((c) => c.body?.action === action)!.body).toMatchObject({ server_id: "mcps_new" });
    expect(open).toHaveBeenCalled();
    expect(added).toHaveBeenCalledWith("mcps_new", "linear");
  });
});

describe("the Grant card", () => {
  const rec = { action: "grant_tool_access", server: "linear", role_key: "pm", reason: "I need to file the bug I found.",
                tools: [{ tool: "create_issue", tier: 2, policy: "ask" }, { tool: "read_issue", tier: 0, policy: "allow" }] };

  it("lists exactly the requested tools with their tiers, policies and the reason", async () => {
    const card = grantOf(rec)!;
    await render(<GrantAccessCard card={card} />);
    expect($('[data-testid="decision-grant-card"]')!.textContent).toContain("I need to file the bug I found.");
    expect($('[data-testid="decision-grant-tool-create_issue"]')!.textContent).toContain("Writes");
    expect($('[data-testid="decision-grant-tool-create_issue"]')!.textContent).toContain("Ask each call");
    expect($('[data-testid="decision-grant-tool-read_issue"]')!.textContent).toContain("Allow");
    expect(document.querySelectorAll('[data-testid^="decision-grant-tool-"]').length).toBe(2);
  });

  it("is drawn only for a tool request", () => {
    expect(grantOf({ action: "review_tool_change", tools: [] })).toBeNull();
    expect(grantOf(rec)!.tools.map((t) => t.tool)).toEqual(["create_issue", "read_issue"]);
  });
});
