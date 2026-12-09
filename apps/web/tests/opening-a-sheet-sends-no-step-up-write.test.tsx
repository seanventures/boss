// @vitest-environment happy-dom
/**
 * OPENING A SHEET SENDS NO STEP-UP WRITE (re-walk 4, R4-7).
 *
 * Library › "Set up the sample project" opened Add a project's sample confirm, and the sheet's
 * repository read (useRegistry) silently sent POST /v1/github/repos/refresh — a
 * `repository:register` write, a step-up permission — which came back 401 step_up_required with
 * nothing on screen. The re-read of push dates is now a press ("Read push dates"); opening the
 * sheet, on any door, sends only reads.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AddProjectSheet } from "../app/start-project/add-project";
import { mountAs, registryFixture, settle, stubFetch, unmount } from "./_helpers/multirepo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => unmount());

/** A registry whose rows were listed before the push time was kept: the case that sent the write. */
function undated() {
  const reg = registryFixture();
  return { ...reg, items: reg.items.map((r) => ({ ...r, pushed_at: null })) };
}

describe("Add a project opened on the sample door", () => {
  it("reads only: no POST /v1/github/repos/refresh (nor any other write) on open", async () => {
    const calls = stubFetch((c) => (c.path === "/v1/github/repos" ? { body: undated() } : undefined));
    window.history.replaceState(null, "", "/?area=project&new_project=sample&sample=api-partner-onboarding");
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" startKind="sample" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await settle();
    expect(calls.some((c) => c.path === "/v1/github/repos")).toBe(true);
    expect(calls.filter((c) => c.path === "/v1/github/repos/refresh")).toEqual([]);
    expect(calls.filter((c) => c.method !== "GET" && !c.path.endsWith("/load"))).toEqual([]);
  });
  // The press itself ("Read push dates" → one POST) is held in start-a-project.test.tsx 03-11.
});
