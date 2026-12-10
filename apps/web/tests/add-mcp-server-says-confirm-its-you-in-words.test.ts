// @vitest-environment happy-dom
/**
 * R5-3 (round-5 walk): Add server → "Confirm it's you" → Cancel left the raw code
 * "step_up_required" under the Name field and in a red toast. The Kit's writes now say what to
 * confirm and how to retry, and the toast layer never shows a bare API code.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

import { installMirror } from "../lib/identity/mirror";
import { noteGesture, resetGesturesForTest } from "../lib/user-gesture";
import { mcpApi } from "../lib/kit-api";
import { codeInWords } from "../lib/api-error";
import { showToast } from "../app/client-forms";
import { shortError } from "../app/skills/kit-copy";

function press(): void {
  const button = document.createElement("button");
  document.body.appendChild(button);
  noteGesture({ type: "pointerdown", target: button });
}

afterEach(() => {
  installMirror(null);
  resetGesturesForTest();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("Add server when the step-up is cancelled", () => {
  it("says to confirm it's you to add a server, with the retry, never the code", async () => {
    press();
    vi.stubGlobal("fetch", vi.fn(async () => new Response(
      JSON.stringify({ error: "step_up_required", code: "step_up_required", field: null }),
      { status: 401, headers: { "Content-Type": "application/json" } })));
    const stepUp = vi.fn(async () => false);                     // the person pressed Cancel
    installMirror({ check: () => ({ allowed: true, reason: "", needsStepUp: false }) as never,
                    stepUp, refresh: async () => {} });

    const out = await mcpApi.register("boss-dogfood", "ceo", { name: "tracker", url: "https://mcp.example.com/mcp" });

    expect(stepUp).toHaveBeenCalledTimes(1);
    expect(out.ok).toBe(false);
    if (out.ok) return;
    expect(out.error).toBe("Confirm it's you to add a server. Nothing was sent — press Add server again to retry.");
    expect(out.error).not.toContain("step_up_required");
    expect(out.field ?? null).toBeNull();
    expect(shortError(out.error)).toBe("Confirm it's you");
  });
});

describe("the toast layer", () => {
  it("never shows a bare identity code", () => {
    const seen: string[] = [];
    window.addEventListener("boss:toast", (e) => seen.push((e as CustomEvent).detail.message));
    showToast("error", "step_up_required");
    showToast("error", "Test failed, step_up_required");
    showToast("error", "A sentence stays as it is.");
    expect(seen[0]).toBe("Confirm it's you, then try again.");
    expect(seen[1]).toBe("Test failed, Confirm it's you, then try again.");
    expect(seen[2]).toBe("A sentence stays as it is.");
    expect(codeInWords("unauthenticated")).toBe("Your session ended. Sign in again.");
  });

  it("keeps a message's real detail even when it ends in a code-like word", () => {
    // #514 review: a greedy "<anything>, <code>" match turned this into the generic sentence.
    expect(codeInWords("GitHub refused the push, forbidden")).toBe("GitHub refused the push, forbidden");
    expect(codeInWords("The host said no, unauthenticated")).toBe("The host said no, unauthenticated");
  });
});
