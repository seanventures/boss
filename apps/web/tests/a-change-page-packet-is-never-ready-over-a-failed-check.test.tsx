// @vitest-environment happy-dom
/**
 * ENT-FEAT-05 (WORK-03): the merge card said `written_tests_pass` failed while the change page's
 * Overview packet said "Ready · No P0 or P1 open". The header already read the card's
 * failed-check record; the Overview packet did not. Both now read the one record.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { $, mount, settle, unmount } from "./_helpers/live-render";
import { PACKET_READY } from "../lib/validation-review-fixtures";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
(globalThis as Record<string, unknown>).React = React;
afterEach(() => { unmount(); vi.unstubAllGlobals(); });

const HEAD = "9f2c1d0" + "0".repeat(33);
const CHANGE = {
  number: 9, title: "Recipe count", state: "open", source: "local", base_branch: "main",
  branch: "boss/code/crun_1", repository: "local_qa/recipe-box", head_sha: HEAD,
  merge: { how: "approve", decision_id: "dec_m9" }, decision: { id: "dec_m9", status: "pending", question: "Merge?" },
  checks: { tests_passed: "true", where: "BOSS's sandbox" }, files: [], diff: "", commits: [],
};

async function overview(recommendation: Record<string, unknown>) {
  const { ChangeSetView } = await import("../app/changes/[projectId]/[number]/change-set-view");
  const { identityFor } = await import("./_helpers/multirepo-fixtures");
  const { me, org } = identityFor("owner");
  window.history.replaceState(null, "", "/changes/recipe-box/9?tab=overview");
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    const path = String(url).replace(/^https?:\/\/[^/]+/, "");
    const reply = (status: number, body: unknown) =>
      new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
    if (path.endsWith("/local-changes/9")) return reply(200, CHANGE);
    if (path.startsWith("/v1/decisions/dec_m9")) return reply(200, { id: "dec_m9", status: "pending", recommendation });
    return reply(404, { error: "not_found" });
  }));
  await mount(<ChangeSetView projectId="recipe-box" number="9" tab="overview" me={me} org={org} project={{ ...org, scope: "project:recipe-box" }} />);
  await settle();
  await settle();
}

describe("the change page's Overview packet reads the merge card's failed checks", () => {
  it("a ready packet over a failed written_tests_pass says Checks failing, never Ready", async () => {
    await overview({ packet: PACKET_READY, checks_failing: { gates: [{ gate: "written_tests_pass", label: "Tests pass" }] } });
    const verdict = $('[data-testid="change-packet"] [data-testid="vr-verdict"]') ?? $('[data-testid="vr-verdict"]');
    expect(verdict).not.toBeNull();
    expect(verdict!.getAttribute("data-state")).toBe("blocked");
    expect(verdict!.textContent).toContain("Checks failing");
    expect(verdict!.textContent).not.toMatch(/^Ready/);
  });

  it("with nothing failing the same packet still says Ready", async () => {
    await overview({ packet: PACKET_READY });
    const verdict = $('[data-testid="vr-verdict"]');
    expect(verdict!.getAttribute("data-state")).toBe("ready");
  });
});
