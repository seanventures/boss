// @vitest-environment happy-dom
import React, {act} from "react";
import {afterEach, expect, it, vi} from "vitest";
import {McpAccountSetup} from "../app/skills/mcp-account-setup";
import {cleanup, click, render} from "./_helpers/kit-render";
import {clone, installKitApi, KITS, SERVERS} from "./_helpers/kit-api";

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("skips an active personal account and finishes the other account in one provider tab", async () => {
  const active = new Set(["wiki"]);
  const calls = installKitApi(clone(KITS.fresh), (url, body) => {
    if (url.includes("view=credentials")) {
      const id = new URL(url, "https://example.test").searchParams.get("server_id")!;
      return {credentials: active.has(id) ? [{mine:true, status:"active", subject_kind:"user"}] : []};
    }
    if (url.includes("check=now")) return {items:[{id:new URL(url, "https://example.test").searchParams.get("server_id"), reachable:true, tools:[{name:"search"}]}]};
    if (body?.action === "oauth_mine") return {redirect:"https://id.example.test/authorize"};
  });
  const replace = vi.fn(), close = vi.fn();
  const open = vi.spyOn(window, "open").mockReturnValue({location:{replace}, close} as unknown as Window);
  const servers = ["wiki","tickets","shared"].map(id => ({...SERVERS[0], id, name:id, enabled:true,
    tools: id === "wiki" ? [{name:"read"}] : [], auth:{type:"oauth"}, credential_policy: id === "shared" ? "org" : "per_user"}));
  const host = await render(<McpAccountSetup projectId="p1" actor="ceo" servers={servers as never}/>);
  const choices = Array.from(host.querySelectorAll("input"));
  expect(choices).toHaveLength(2);
  for (const choice of choices) await act(async () => choice.click());
  await click(host.querySelector("button")!);
  expect(open).toHaveBeenCalledTimes(1);
  expect(replace).toHaveBeenCalledWith("https://id.example.test/authorize");
  expect(calls.filter(c => c.body?.action === "oauth_mine").map(c => c.body?.server_id)).toEqual(["tickets"]);
  expect(host.querySelector('[role="status"]')?.textContent).toContain("Waiting for tickets");
  active.add("tickets");
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 2600)); });
  expect(host.querySelector('[role="status"]')?.textContent).toBe("Selected accounts connected.");
  expect(calls.filter(c => c.url.includes("check=now")).map(c =>
    new URL(c.url, "https://example.test").searchParams.get("server_id"))).toEqual(["wiki","tickets"]);
  expect(host.querySelector('[aria-label="Tool discovery issues"]')).toBeNull();
  expect(close).toHaveBeenCalledTimes(1);
});

it("shows the workstation owner recovery action when the sign-in request is refused", async () => {
  installKitApi(clone(KITS.fresh), (url, body) => {
    if (url.includes("view=credentials")) return {credentials: []};
    if (body?.action === "oauth_mine") return new Response(JSON.stringify({
      error: "The companion has no known owner.", code: "no_owner",
    }), {status: 422});
  });
  const close = vi.fn();
  vi.spyOn(window, "open").mockReturnValue({close} as unknown as Window);
  const server = {...SERVERS[0], enabled: true, auth: {...SERVERS[0].auth, type: "oauth"}, credential_policy: "per_user" as const};
  const host = await render(<McpAccountSetup projectId="p1" actor="ceo" servers={[server]}/>);
  await act(async () => host.querySelector("input")!.click());
  await click(host.querySelector("button")!);
  expect(host.querySelector('[aria-label="Account sign-in issues"]')?.textContent).toContain("Use Sync MCP");
  expect(close).toHaveBeenCalledOnce();
});

it("connects all eligible accounts in one click and continues after a connector fails", async () => {
  installKitApi(clone(KITS.fresh), (url, body) => {
    if (url.includes("view=credentials")) {
      return {credentials: url.includes("server_id=second") ? [{mine:true, status:"active", subject_kind:"user"}] : []};
    }
    if (body?.action === "oauth_mine") return new Response(JSON.stringify({error:"Unavailable"}), {status:503});
    if (url.includes("check=now")) return {items:[{id:"second", reachable:true, tools:[{name:"search"}]}]};
  });
  vi.spyOn(window, "open").mockReturnValue({close: vi.fn()} as unknown as Window);
  const servers = ["first","second"].map(id => ({...SERVERS[0], id, name:id, enabled:true,
    auth:{...SERVERS[0].auth, type:"oauth"}, credential_policy:"per_user" as const}));
  const host = await render(<McpAccountSetup projectId="p1" actor="ceo" servers={servers}/>);
  const button = host.querySelector("button")!;
  expect(button.textContent).toContain("Connect all");
  await click(button);
  expect(host.querySelector('[role="status"]')?.textContent).toBe("1 of 2 accounts connected.");
  expect(host.querySelector('[aria-label="Account sign-in issues"]')?.textContent).toContain("first");
});
