// @vitest-environment happy-dom
/**
 * RE-WALK 6, R6-3: both "Failed · Crashed on boot" previews opened a log reading "No log yet", so
 * nobody could see why they crashed. A finished preview's log drawer now says why it stopped (the
 * recorded error) and, with no log left, why none was kept (the API's `log_missing`: the file is
 * gone from the host, or the preview exited before writing one, with its exit code). Read-only.
 */
import React from "react";
import { afterEach, describe, expect, it } from "vitest";

import { PreviewsTab } from "../app/infra/previews";
import { endedFacts } from "../app/infra/preview-log";
import { mockInfraFetch } from "./_helpers/infra-fixtures";
import { byTestId, mount, press, settle, TabHarness, type Mounted } from "./_helpers/infra-tab-render";

let m: Mounted | null = null;
let restore: (() => void) | null = null;
afterEach(async () => { await m?.unmount(); m = null; restore?.(); restore = null; });

const ERROR = "the app exited (code 1) before serving HTTP: Error: Cannot find module 'next'";
async function openLog(body: Record<string, unknown>) {
  const f = mockInfraFetch({ routes: [{ match: /^\/v1\/previews\/pv_fail\/logs$/, reply: () => body }] });
  restore = f.install();
  m = await mount(<TabHarness Tab={PreviewsTab} />, "?area=infra&view=previews");
  await settle(() => !!byTestId("inf-previews"), "previews");
  await press(document.querySelector('[data-testid="inf-preview-row"][data-id="pv_fail"] [data-testid="inf-preview-log-btn"]'), "Log");
  await settle(() => !!byTestId("inf-preview-log-why") || !!byTestId("inf-preview-log-text") || !!byTestId("inf-preview-log-missing"), "log");
  return f;
}

describe("a crashed preview's log says why (R6-3)", () => {
  it("no log kept: says why it stopped and why there is no log, never a bare No log yet", async () => {
    const f = await openLog({ status: "failed", failure_kind: "crashed_on_boot", error: ERROR, log: "",
      log_missing: "The preview's log is no longer on this host: BOSS keeps it in its preview folder, which is cleared when the API restarts or the preview is cleaned up; exit code 1." });
    expect(byTestId("inf-preview-log-why")?.textContent).toContain("Why it stopped (crashed on boot):");
    expect(byTestId("inf-preview-log-why")?.textContent).toContain("Cannot find module 'next'");
    expect(byTestId("inf-preview-log-missing")?.textContent).toContain("No log was kept.");
    expect(byTestId("inf-preview-log-missing")?.textContent).toContain("exit code 1");
    expect(document.body.textContent).not.toContain("No log yet");
    // Read-only: one GET, no writes.
    expect(f.gets(/^\/v1\/previews\/pv_fail\/logs$/)).toHaveLength(1);
  });

  it("with a log: the last lines, and why it stopped above them", async () => {
    await openLog({ status: "failed", failure_kind: "crashed_on_boot", error: ERROR, log: "npm start\nError: Cannot find module 'next'\n", log_missing: null });
    expect(byTestId("inf-preview-log-text")?.textContent).toContain("Cannot find module 'next'");
    expect(byTestId("inf-preview-log-why")).not.toBeNull();
    expect(byTestId("inf-preview-log-missing")).toBeNull();
  });

  it("endedFacts reads the snapshot's words", () => {
    expect(endedFacts({ error: " x ", failure_kind: "crashed_on_boot", log_missing: "gone" })).toEqual({ why: "x", failure: "crashed on boot", missing: "gone" });
    expect(endedFacts(null)).toEqual({ why: "", failure: "", missing: "" });
  });
});
