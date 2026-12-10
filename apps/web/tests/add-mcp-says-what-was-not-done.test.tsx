// @vitest-environment happy-dom
/**
 * RE-WALK 6, Add MCP server.
 *
 *   R5-3  Cancelling the step-up on Add server read "Test failed, Confirm it's you" — the test had
 *         passed; the ADD was not done. Each outcome now names its own action.
 *   R6-1  The internal-address refusal (a 422 in full words) read only "Test failed"; its words
 *         were in a hover tooltip. The sentence is shown under the field.
 *   R6-2  Add server stayed accent-blue while disabled, and its tip still said "Test the
 *         connection first" after the address was refused. It reads disabled and says why.
 */
import React from "react";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

import { installMirror } from "../lib/identity/mirror";
import { failedWords, readableError } from "../app/skills/kit-copy";
import { $, cleanup, click, render, type } from "./_helpers/kit-render";
import { clone, installKitApi, KITS, SERVERS } from "./_helpers/kit-api";

const { AddMcpSheet } = await import("../app/skills/add-mcp-sheet");

afterEach(() => { cleanup(); installMirror(null); vi.unstubAllGlobals(); });

const REFUSAL = "mcp-tools:8770 is one of BOSS's own built-in tool servers; it cannot be added as your own MCP server. "
  + "Use the built-in server already in Skills & MCP, or point this at your server's own address.";
const json = (body: unknown, status: number) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const toasts = () => {
  const seen: string[] = [];
  window.addEventListener("boss:toast", (e) => seen.push((e as CustomEvent).detail.message));
  return seen;
};

describe("words", () => {
  it("each outcome names its own action", () => {
    expect(failedWords("add", "x", true)).toBe("Not added · Confirm it's you to add a server, then press Add server again.");
    expect(failedWords("test", "Confirm it's you to test the connection. Nothing was sent — press Test connection again to retry."))
      .toBe("Not tested · Confirm it's you to test the connection, then press Test connection again.");
    expect(failedWords("add", "401 Unauthorized")).toBe("Not added · Token rejected");
  });
  it("a refusal in words is shown whole; codes, statuses and JSON still become a few words", () => {
    expect(readableError(REFUSAL)).toBe(REFUSAL);
    expect(readableError("401 Unauthorized")).toBe("Token rejected");
    expect(readableError('{"detail":"boom"}')).not.toContain("{");
    expect(readableError("404 Not Found: nothing at mcp-tools:8770/ answers MCP.")).toBe("Not found");
  });
});

describe("R5-3: a cancelled step-up on Add server says the add was not done", () => {
  it("after a passing test, Cancel reads Not added, never Test failed", async () => {
    installMirror({ check: () => ({ allowed: true, reason: "", needsStepUp: false }) as never,
                    stepUp: vi.fn(async () => false), refresh: async () => {} });
    installKitApi(clone(KITS.fresh), (_url, body) =>
      body?.action === "test" ? { ok: true, tools: [{ name: "lookup" }, { name: "search" }], latency_ms: 1, error: null }
        : body?.action === "register" ? json({ error: "step_up_required", code: "step_up_required" }, 401)
        : undefined);
    const seen = toasts();
    await render(<AddMcpSheet projectId="p1" actor="ceo" onClose={() => {}} onAdded={() => {}} />);
    await type('[data-testid="kit-custom-url"]', "https://mcp.context7.example.com/mcp");
    await click('[data-testid="kit-add-test"]');
    expect($('[data-testid="kit-add-ok"]')!.textContent).toContain("2 tools");
    await click('[data-testid="kit-add-save"]');
    const said = "Not added · Confirm it's you to add a server, then press Add server again.";
    expect($('[data-testid="kit-add-not-added"]')!.textContent).toBe(said);
    expect(seen.join(" | ")).toContain(said);
    expect(seen.join(" | ")).not.toMatch(/Test failed/);
    // The passing test still stands.
    expect($('[data-testid="kit-add-ok"]')).not.toBeNull();
  });
});

describe("R6-1 / R6-2: a refused address", () => {
  it("shows the refusal sentence under the field; Add server is disabled and says the address can't be added", async () => {
    installKitApi(clone(KITS.fresh), (_url, body) =>
      body?.action === "test" ? json({ error: REFUSAL, field: "url" }, 422) : body?.action === "register" ? SERVERS[0] : undefined);
    await render(<AddMcpSheet projectId="p1" actor="ceo" onClose={() => {}} onAdded={() => {}} />);
    await type('[data-testid="kit-custom-url"]', "http://mcp-tools:8770/mcp");
    await click('[data-testid="kit-add-test"]');
    expect($('[data-testid="kit-add-error"]')!.textContent).toBe(REFUSAL);
    const add = $('[data-testid="kit-add-save"]') as HTMLButtonElement;
    expect(add.disabled).toBe(true);
    expect(add.getAttribute("data-tip")).toBe(`This address can't be added: ${REFUSAL}`);
  });

  it("before any test the tip asks for one; after a failed test it says to fix and test again", async () => {
    installKitApi(clone(KITS.fresh), (_url, body) =>
      body?.action === "test" ? { ok: false, tools: [], latency_ms: 1, error: "401 Unauthorized" } : undefined);
    await render(<AddMcpSheet projectId="p1" actor="ceo" onClose={() => {}} onAdded={() => {}} />);
    await type('[data-testid="kit-custom-url"]', "https://mcp.orders.example.com/mcp");
    expect($('[data-testid="kit-add-save"]')!.getAttribute("data-tip")).toBe("Test the connection first");
    await click('[data-testid="kit-add-test"]');
    expect($('[data-testid="kit-add-save"]')!.getAttribute("data-tip")).toBe("The test failed: fix what it says, then test again");
  });

  it("a disabled primary button is styled off the accent, not only faded", () => {
    const css = readFileSync(join(__dirname, "../app/skills/kit.css"), "utf8");
    expect(css).toMatch(/\.kit-btn-primary:disabled,\s*\.kit-btn-primary\[aria-disabled="true"\]\s*\{[^}]*background:\s*var\(--surface-2\)/);
  });
});
