// @vitest-environment happy-dom
/**
 * Setup › Models › "Connect Claude: paste your token" (claude-token-row.tsx).
 *
 * One masked field; Connect sends the token once (op claude_token) and clears the field before
 * the answer; the page never shows any part of it again. The row says what the API recorded:
 * Working with the expiry when known, Not checked with Check, or "Expired or revoked. Paste a new
 * one." with the field open. Replace and Remove. Rendered at 375, 768 and 1280 px, and its CSS
 * lets the field shrink and wrap so a phone never scrolls sideways. Synthetic tokens only.
 */
import fs from "node:fs";
import path from "node:path";
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ClaudeToken, SetupView } from "../lib/setup-types";

const TOKEN = "sk-ant-oat01-" + "SyntheticWeb_".repeat(5);

let board: { projectId: string; view: SetupView; apply: (v: SetupView) => void };
const writes: { op: string; body: Record<string, unknown> }[] = [];
let answer: (op: string) => SetupView | Error = () => board.view;
const toasts: string[] = [];

vi.mock("../components/gated", () => ({
  GatedButton: ({ permission: _p, ...rest }: Record<string, unknown>) => React.createElement("button", rest),
}));
vi.mock("../app/setup/parts", () => ({
  toast: (message: string) => { toasts.push(message); },
  useBoard: () => board,
}));
vi.mock("../lib/setup-client", () => ({
  SetupFailure: class extends Error { refusal = null; },
  setupWrite: async (_p: string, op: string, body: Record<string, unknown>) => {
    writes.push({ op, body });
    const next = answer(op);
    if (next instanceof Error) throw next;
    return next;
  },
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const { ClaudeTokenRow, CLAUDE_TOKEN_LABEL } = await import("../app/setup/claude-token-row");

const token = (over: Partial<ClaudeToken> = {}): ClaudeToken => ({
  label: "Connect Claude: paste your token", state: "absent", origin: null, expires_at: null,
  checked_at: null, fix: null, permission: "model_provider:manage", ...over,
});
const viewWith = (t: ClaudeToken) => ({ claude_token: t } as unknown as SetupView);

let root: Root | null = null;
let host: HTMLElement | null = null;
const settle = async () => { for (let i = 0; i < 10; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 0)); }); };
async function render(t: ClaudeToken, width = 1280) {
  (window as { innerWidth: number }).innerWidth = width;
  board = { projectId: "p1", view: viewWith(t), apply: (v) => { board.view = v; rerender(); } };
  host = document.createElement("div");
  host.style.width = `${width}px`;
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(<ClaudeTokenRow />));
  await settle();
}
function rerender() { root?.render(<ClaudeTokenRow />); }
const $ = (sel: string) => host!.querySelector<HTMLElement>(sel);
async function type(value: string) {
  const input = $('[data-testid="su-claude-token-input"]') as HTMLInputElement;
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
    setter.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
async function press(testid: string) {
  await act(async () => { $(`[data-testid="${testid}"]`)!.click(); });
  await settle();
}

beforeEach(() => { writes.length = 0; toasts.length = 0; answer = () => board.view; });
afterEach(() => { act(() => root?.unmount()); host?.remove(); document.body.innerHTML = ""; });

describe("Connect Claude: paste your token", () => {
  for (const width of [375, 768, 1280]) {
    it(`renders one masked field with its label at ${width} px`, async () => {
      await render(token(), width);
      expect($('[data-testid="su-row-claude-token"]')?.textContent).toContain(CLAUDE_TOKEN_LABEL);
      const inputs = host!.querySelectorAll("input");
      expect(inputs.length).toBe(1);
      expect(inputs[0].getAttribute("type")).toBe("password");
      expect(inputs[0].getAttribute("autocomplete")).toBe("off");
      expect($('[data-testid="su-claude-token-connect"]')).not.toBeNull();
    });
  }

  it("lets the field shrink and wrap, so a phone never scrolls sideways", () => {
    const css = fs.readFileSync(path.resolve(__dirname, "../app/setup/setup.css"), "utf8");
    expect(css).toMatch(/\.su-models-block #su-claude-token \{[^}]*flex-wrap: wrap/);
    expect(css).toMatch(/#su-claude-token \.su-claude-token-field \{[^}]*min-width: 0/);
    expect(css).toMatch(/#su-claude-token \.su-claude-token-field input \{[^}]*width: 100%/);
    expect(css).toMatch(/\.su-models-block #su-claude-token > \.su-row-body \{[^}]*min-width: 0/);
  });

  it("sends the token once, clears the field, and never shows it", async () => {
    await render(token());
    answer = () => viewWith(token({ state: "working", origin: "pasted_setup_token" }));
    await type("not a token");
    expect(($('[data-testid="su-claude-token-connect"]') as HTMLButtonElement).disabled).toBe(true);
    expect($('[data-testid="su-claude-token-shape"]')?.textContent).toBe("Not a Claude token");
    await type(TOKEN);
    expect(($('[data-testid="su-claude-token-connect"]') as HTMLButtonElement).disabled).toBe(false);
    await press("su-claude-token-connect");
    expect(writes).toEqual([{ op: "claude_token", body: { token: TOKEN } }]);
    expect($('[data-testid="su-claude-token-state"]')?.getAttribute("data-state")).toBe("working");
    expect($('[data-testid="su-claude-token-expiry"]')?.textContent).toBe("Expiry not known");
    expect($('[data-testid="su-claude-token-form"]')).toBeNull();
    expect(document.body.innerHTML).not.toContain(TOKEN);
    expect(document.body.innerHTML).not.toContain(TOKEN.slice(13, 30));
    expect(toasts).toContain("Claude connected");
  });

  it("a refused paste clears the field too", async () => {
    await render(token());
    answer = () => Object.assign(new Error("Token expired or revoked"), { refusal: { headline: "Token expired or revoked", fix: "Paste a new one." } });
    await type(TOKEN);
    await press("su-claude-token-connect");
    expect(($('[data-testid="su-claude-token-input"]') as HTMLInputElement).value).toBe("");
    expect(document.body.innerHTML).not.toContain(TOKEN);
  });

  it("shows the expiry when it is known", async () => {
    await render(token({ state: "working", origin: "boss_setup_token", expires_at: "2027-12-31T12:00:00+00:00" }));
    expect($('[data-testid="su-claude-token-expiry"]')?.textContent).toMatch(/^Until .*2027/);
  });

  it("an expired or revoked token says paste a new one, with the field open", async () => {
    await render(token({ state: "expired", origin: "pasted_setup_token", fix: "Expired or revoked. Paste a new one." }));
    expect($('[data-testid="su-claude-token-state"]')?.textContent).toContain("Expired or revoked");
    expect($('[data-testid="su-claude-token-expired"]')?.textContent).toBe("Expired or revoked. Paste a new one.");
    expect($('[data-testid="su-claude-token-input"]')).not.toBeNull();
    expect($('[data-testid="su-claude-token-remove"]')).not.toBeNull();
  });

  it("not checked offers Check; Replace opens the field; Remove forgets it", async () => {
    await render(token({ state: "not_checked", origin: "pasted_setup_token" }));
    expect($('[data-testid="su-claude-token-form"]')).toBeNull();
    await press("su-claude-token-check");
    expect(writes.at(-1)).toEqual({ op: "checks", body: { target: "model:anthropic_claude_code" } });
    await press("su-claude-token-replace");
    expect($('[data-testid="su-claude-token-input"]')).not.toBeNull();
    answer = () => viewWith(token());
    await press("su-claude-token-remove");
    expect(writes.at(-1)).toEqual({ op: "claude_token_remove", body: {} });
    expect($('[data-testid="su-claude-token-state"]')).toBeNull();
    expect($('[data-testid="su-claude-token-input"]')).not.toBeNull();
  });

  it("the console route forwards both ops and nothing puts the token in a URL", () => {
    const route = fs.readFileSync(path.resolve(__dirname, "../app/api/setup/route.ts"), "utf8");
    expect(route).toMatch(/claude_token: \{ method: "POST", path: \(\) => "\/v1\/setup\/claude-token" \}/);
    expect(route).toMatch(/claude_token_remove: \{ method: "DELETE", path: \(\) => "\/v1\/setup\/claude-token", query: \["project_id"\] \}/);
  });
});
