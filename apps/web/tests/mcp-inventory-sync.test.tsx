// @vitest-environment happy-dom
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { McpSync } from "../app/skills/mcp-sync";

const api = vi.hoisted(() => ({ inventory: vi.fn(), syncWorkstation: vi.fn(), configureImport: vi.fn(), enableImportedReads: vi.fn() }));
vi.mock("../lib/kit-api", () => ({ mcpApi: api }));
vi.mock("../components/gated", () => ({ GatedButton: ({ permission, projectId, ...props }: any) => <button {...props} />,
  useGate: () => ({ allowed: true, reason: "", props: {}, sr: null, guard: (f: any) => f }) }));
(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

it("syncs the project with one click and distinguishes registrations from host-only entries", async () => {
  api.inventory.mockResolvedValue({ ok: true, data: { items: [], companion_url: "https://localhost:8796/" } });
  api.syncWorkstation.mockResolvedValue({ ok: true, data: { items: [
    { name: "wiki", source: "codex", state: "linked", server_id: "abc" },
    { name: "tickets", source: "codex", state: "needs_runtime", server_id: null },
  ] } });
  const host = document.createElement("div"), root = createRoot(host);
  const reload = vi.fn(), open = vi.fn(), inspect = vi.fn();
  try {
    await act(async () => root.render(<McpSync projectId="p" actor="user" onSynced={reload} onOpen={open} onInspect={inspect} />));
    await act(async () => host.querySelector("button")!.click());
    expect(api.syncWorkstation).toHaveBeenCalledWith("p", "user", true);
    expect(host.querySelector('a[href="https://localhost:8796/"]')?.textContent).toContain("Open companion");
    expect(host.textContent).toContain("boss mcp pair --copy");
    expect(reload).toHaveBeenCalledOnce();
    expect(host.textContent).toContain("Inventory updated.");
    expect(host.textContent).toContain("Set up runtime");
    await act(async () => host.querySelector<HTMLButtonElement>("li button")!.click());
    expect(open).toHaveBeenCalledWith("abc", expect.objectContaining({ name: "wiki" }));
    await act(async () => host.querySelectorAll<HTMLButtonElement>("li button")[1].click());
    expect(inspect).toHaveBeenCalledWith(expect.objectContaining({ name: "tickets" }));
  } finally { act(() => root.unmount()); }
});

it("shows source properties for a disabled entry and connects a pending entry from its drawer", async () => {
  const { ImportDrawer } = await import("../app/skills/mcp-sync");
  const host = document.createElement("div"), root = createRoot(host);
  document.body.appendChild(host);
  const connected = vi.fn();
  const common = { projectId:"p", actor:"user", servers:[{id:"s", name:"Team tracker", credential_policy:"per_user"}] as any,
    onClose:vi.fn(), onConnected:connected };
  const row = { name:"jira", source:"codex", state:"disabled", server_id:null, properties:{kind:"stdio", launcher:"uvx"} };
  try {
    await act(async () => root.render(<ImportDrawer {...common} row={row}/>));
    const panel = document.querySelector<HTMLElement>('[role="dialog"]')!;
    expect(panel.getAttribute("aria-label")).toBe("jira");
    expect(panel.textContent).toContain("uvx");
    expect(panel.querySelector("select")).toBeNull();
    await act(async () => root.render(<ImportDrawer {...common} row={{...row,state:"needs_runtime"}}/>));
    const select = panel.querySelector("select")!;
    await act(async () => { select.value="Team tracker"; select.dispatchEvent(new Event("change",{bubbles:true})); });
    api.configureImport.mockResolvedValue({ok:true,data:{server_id:"s"}});
    await act(async () => panel.querySelector<HTMLButtonElement>(".kit-btn-primary")!.click());
    expect(connected).toHaveBeenCalledWith("s");
  } finally { act(() => root.unmount()); host.remove(); }
});

it("grants the published reads only to the agent the admin names", async () => {
  const { ImportDrawer } = await import("../app/skills/mcp-sync");
  const host = document.createElement("div"), root = createRoot(host);
  document.body.appendChild(host);
  const row = { name: "tickets", source: "codex", state: "available", server_id: null,
    properties: { kind: "stdio", url: "https://tickets.example/mcp", auth: "oauth", runtime_tools: ["search"] } };
  const connected = vi.fn();
  try {
    await act(async () => root.render(<ImportDrawer row={row} servers={[]} crew={[{role_key:"engineering_captain", display_name:"Helm"}]}
      projectId="p" actor="operator" onClose={vi.fn()} onConnected={connected} />));
    const panel = document.querySelector<HTMLElement>('[role="dialog"]')!;
    expect(panel.querySelector<HTMLInputElement>('input[type=url]')?.value).toBe(row.properties.url);
    // The only available agent is selected for this read-only profile.
    const grant = panel.querySelector<HTMLButtonElement>("fieldset button")!;
    expect(grant.disabled).toBe(false);
    const pick = panel.querySelector<HTMLSelectElement>('select[aria-label="Agent to grant"]')!;
    expect([...pick.options].map(o => o.value)).toEqual(["", "engineering_captain"]);
    await act(async () => { pick.value = "engineering_captain"; pick.dispatchEvent(new Event("change", { bubbles: true })); });
    api.enableImportedReads.mockResolvedValue({ok:true, data:{server_id:"registered"}});
    await act(async () => grant.click());
    expect(api.enableImportedReads).toHaveBeenCalledWith("p", "operator", row, { role: "engineering_captain" });
    expect(connected).toHaveBeenCalledWith("registered");
  } finally {act(() => root.unmount()); host.remove();}
});

it("sync requests reviewed reads for the project crew by default", async () => {
  const row = { name:"tickets", source:"codex", state:"available", server_id:null,
    properties:{ kind:"stdio", url:"https://tickets.example/mcp", auth:"oauth", runtime_tools:["search"] } };
  const disabled = { ...row, name:"disabled", state:"disabled" };
  api.inventory.mockResolvedValue({ok:true, data:{items:[row, disabled]}});
  api.syncWorkstation.mockResolvedValue({ok:true, data:{items:[row, disabled]}});
  const host = document.createElement("div"), root = createRoot(host);
  try {
    await act(async () => root.render(<McpSync projectId="p" actor="user" onSynced={vi.fn()} onOpen={vi.fn()} onInspect={vi.fn()}/>));
    await act(async () => host.querySelector("header button")!.dispatchEvent(new MouseEvent("click",{bubbles:true})));
    expect(api.syncWorkstation).toHaveBeenCalledWith("p","user",true);
    expect(host.textContent).not.toContain("Agent access on sync");
    // No companion published, so no hard-coded companion link.
    expect(host.querySelector('a[href*="localhost"]')).toBeNull();
  } finally {act(() => root.unmount());}
});
