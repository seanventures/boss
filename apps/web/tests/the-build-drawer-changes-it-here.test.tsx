// @vitest-environment happy-dom
/**
 * THE BUILD DRAWER (W4b, UI walk 2026-12-07 P-7): inside the project page the cockpit says
 * "Change it" — it hands its build to the page's own composer (which starts the run through POST
 * /v1/projects/{id}/work with `app` = this build; tests/project-page-walk-gaps.test.tsx and
 * apps/api/tests/test_the_project_page_walk_gaps.py prove that part) — and the drawer's own ✕
 * closes it, so there is no "← Builds". In Code Tasks the cockpit keeps "Add a feature". Every
 * header action carries its phosphor icon.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { $, click, mount, unmount } from "./_helpers/live-render";
import { stubFetch } from "./_helpers/cockpit-render";
import { cockpit } from "./_helpers/factory-fixtures";

vi.mock("../app/factory/legacy-build-parts", async (orig) => ({ ...(await orig<object>()), DeploymentLine: () => <span data-testid="deploy-line" /> }));
vi.mock("../app/deploy-ui", () => ({ LiveDeployment: () => <span data-testid="live-deploy" /> }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }) }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const { Cockpit } = await import("../app/factory/cockpit");

afterEach(() => { unmount(); vi.unstubAllGlobals(); });

describe("the Build drawer's Change it", () => {
  it("in the project's drawer: Change it hands this build to the page's composer; no ← Builds", async () => {
    stubFetch(cockpit());
    const onChangeIt = vi.fn();
    await mount(<Cockpit projectId="p1" runId="crun_inv2" actor="ceo" onClose={vi.fn()} onOpenBuild={vi.fn()} inDrawer onChangeIt={onChangeIt} />);
    expect($('[data-testid="fx-back"]')).toBeNull();
    expect($('[data-testid="fx-add-feature"]')).toBeNull();
    const change = $('[data-testid="fx-change-it"]')!;
    expect(change.textContent?.trim()).toBe("Change it");
    expect(change.querySelector("svg")).not.toBeNull();
    expect(change.getAttribute("title")).toBeTruthy();
    await click(change);
    expect(onChangeIt).toHaveBeenCalledWith("crun_inv2");
  });

  it("in Code Tasks: Add a feature and ← Builds stay, each with its icon; Settings, Steer and Stop too", async () => {
    stubFetch(cockpit());
    await mount(<Cockpit projectId="p1" runId="crun_inv2" actor="ceo" onClose={vi.fn()} onOpenBuild={vi.fn()} />);
    const add = $('[data-testid="fx-add-feature"]')!;
    expect(add.getAttribute("href")).toContain("app=crun_inv2");
    for (const id of ["fx-back", "fx-add-feature", "fx-app-settings", "fx-steer", "fx-stop"]) {
      expect($(`[data-testid="${id}"]`)?.querySelector("svg"), id).not.toBeNull();
    }
  });
});
