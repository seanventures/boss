// @vitest-environment happy-dom
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";

const request = vi.hoisted(() => vi.fn());
vi.mock("../lib/api-write", () => ({ apiWrite: request }));
vi.mock("../components/gated", () => ({ GatedButton: ({ permission, ...props }: any) => <button {...props} /> }));
vi.mock("../app/markdown", () => ({ Markdown: ({ text }: { text: string }) => <p>{text}</p> }));
import { ConnectedToolSearch } from "../app/agents/connected-tool-search";

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
let root: ReturnType<typeof createRoot>;
let host: HTMLDivElement;
afterEach(() => { act(() => root?.unmount()); host?.remove(); request.mockReset(); });

async function open() {
  host = document.createElement("div"); document.body.append(host); root = createRoot(host);
  await act(async () => root.render(<ConnectedToolSearch projectId="p" actor="alice" roleKey="engineering_captain" question="Search Confluence" />));
  await act(async () => host.querySelector<HTMLButtonElement>("button")!.click());
}

it("runs from Ask in place through the connected-read endpoint, not the advisory stream", async () => {
  request.mockResolvedValue(Response.json({ thread_id: "t", reply: "Search requires tier 0", tool_calls: [{ tool: "discover_mcp_read_tools", ok: true }] }));
  await open();
  expect(request).not.toHaveBeenCalled();
  expect(host.querySelector("textarea")!.value).toBe("Search Confluence");
  await act(async () => Array.from(host.querySelectorAll("button")).find(button => button.textContent === "Search")!.click());
  const [url, options] = request.mock.calls[0];
  expect(url).toBe("/api/agent-chat");
  expect(JSON.parse(options.body)).toMatchObject({ mode: "connected_read", role: "engineering_captain", actor: "alice", project_id: "p", message: "Search Confluence" });
  expect(host.textContent).toContain("Search requires tier 0");
  expect(host.textContent).toContain("discover_mcp_read_tools");
});

it("shows a concrete request error rather than an advisory refusal", async () => {
  request.mockResolvedValue(Response.json({ error: "Sign in required" }, { status: 401 }));
  await open();
  await act(async () => Array.from(host.querySelectorAll("button")).find(button => button.textContent === "Search")!.click());
  expect(host.querySelector('[role="alert"]')!.textContent).toBe("Sign in required");
});

it("restores the original question and source answer when Ask is reopened", async () => {
  const prompt = 'Search Confluence for “Example project” and return the matching source links';
  const get = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({
    thread_id: "private-thread", messages: [{ role: "user", content: prompt },
      { role: "assistant", content: "Example project link" }],
  }));
  try {
    host = document.createElement("div"); root = createRoot(host);
    await act(async () => root.render(<ConnectedToolSearch projectId="p" actor="alice"
      roleKey="engineering_captain" question="" integrated />));
    expect(host.textContent).toContain(prompt);
    expect(host.textContent).toContain("Example project link");
    expect(get.mock.calls[0][0]).toContain("view=role_history");
    expect(request).not.toHaveBeenCalled();
  } finally { get.mockRestore(); }
});

it("resumes a pending connector read after reopening and labels the speakers", async () => {
  const get = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json({ thread_id: "t", turn: { turn_id: "r", status: "running" },
      messages: [{ role: "user", content: "Find the runbook" }] }))
    .mockResolvedValueOnce(Response.json({ status: "done", result: { reply: "Runbook found" } }));
  try {
    host = document.createElement("div"); root = createRoot(host);
    await act(async () => root.render(<ConnectedToolSearch projectId="p" actor="alice"
      roleKey="engineering_captain" agentName="Helm" question="" integrated />));
    expect(host.querySelector('[data-chat-turn="user"]')?.textContent).toBe("YouFind the runbook");
    expect(host.querySelector('[data-chat-turn="assistant"]')?.textContent).toBe("HelmRunbook found");
    expect(get.mock.calls[1][0]).toContain("turn_id=r");
    expect(request).not.toHaveBeenCalled();
  } finally { get.mockRestore(); }
});

it("shows the agent waiting while a real request is in flight and clears it on completion", async () => {
  let finish!: (r: Response) => void;
  request.mockImplementation(() => new Promise<Response>(resolve => { finish = resolve; }));
  await open();
  await act(async () => Array.from(host.querySelectorAll("button")).find(b => b.textContent === "Search")!.click());
  expect(host.querySelector('[role="status"] .ag-search-pulse')).toBeTruthy();
  await act(async () => finish(Response.json({ reply: "Found the page" })));
  expect(host.querySelector('[role="status"]')).toBeNull();
});
