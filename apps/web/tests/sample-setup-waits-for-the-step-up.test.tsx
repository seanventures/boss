// @vitest-environment happy-dom
/**
 * SAMPLE SETUP WAITS FOR THE STEP-UP (UI walk of #485, S-1). "Set up sample" switched to the
 * progress sheet and polled GET …/setup (404 eight times) while the passkey prompt was still
 * open. Now the confirm stays up while the person confirms it's them; progress shows, and the
 * rows are polled, only once the server accepted the setup. Cancelling leaves the confirm with
 * the reason and nothing polled.
 */
import React, { act } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { IdentityError } from "../lib/identity/api";
import type { Job, SampleList } from "../lib/samples";

/** The step-up the guarded call is waiting on: the test confirms or cancels it. */
let pending: { confirm: () => void; cancel: () => void } | null = null;
vi.mock("../components/identity/identity-provider", async (original) => ({
  ...(await original<typeof import("../components/identity/identity-provider")>()),
  useGuardedCall: () => async <T,>(_reason: string, call: () => Promise<T>): Promise<T> =>
    new Promise<T>((resolve, reject) => {
      pending = {
        confirm: () => { call().then(resolve, reject); },
        cancel: () => reject(new IdentityError(401, "step_up_cancelled")),
      };
    }),
}));

const { SampleGallery } = await import("../app/start-project/sample-gallery");
const { click, mountAs, stubFetch, tid, unmount } = await import("./_helpers/multirepo-fixtures");

afterEach(() => { unmount(); pending = null; vi.unstubAllGlobals(); });

const GW = "api-partner-onboarding";
const ROWS = [
  { key: "project", label: "Project", detail: "Northgate Gateway (sample)" },
  { key: "gateway", label: "Gateway", detail: "Stand-in" },
  { key: "approvers", label: "Approvers", detail: "You on both seats" },
];
const LIST: SampleList = {
  enabled: true,
  items: [{ key: GW, title: "API partner onboarding", line: "A partner sends a gateway config.", minutes: 2, icon: "plugs-connected",
            kind: "gateway", order: 1, project_name: "Northgate Gateway", project_type: "app", open_tab: null, creates: [],
            rows: ROWS, existing: null, setup: null }],
};
const RUNNING: Job = {
  id: "smp_1", sample_key: GW, project_id: "northgate-gateway", project_name: "Northgate Gateway", state: "running",
  done: 1, total: 3, failed: 0, live: true,
  rows: ROWS.map((r, i) => ({ ...r, state: i === 0 ? "done" : "running", line: "", error: "", fixes: [] })),
};
const wait = (ms = 40) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });

async function pressSetUp() {
  const calls = stubFetch((c) => (c.path === `/v1/samples/${GW}/setup` ? { body: RUNNING } : undefined));
  await mountAs(<SampleGallery list={LIST} homeId="home" initialKey={GW} go={vi.fn()} onClose={vi.fn()}
                               helloWorld={{ run: vi.fn(), busy: false, refusal: null, accepted: [], accept: vi.fn() }} pollMs={5} />);
  await click(tid("smp-setup-go"));
  const polls = () => calls.filter((c) => c.method === "GET" && c.path === `/v1/samples/${GW}/setup`).length;
  return { calls, polls };
}

describe("Set up sample and the step-up", () => {
  it("while the step-up is open: the confirm stays, its button says Starting…, nothing is polled", async () => {
    const { polls } = await pressSetUp();
    expect(pending).not.toBeNull();
    await wait();
    expect(tid("smp-progress")).toBeNull();
    expect(tid("smp-confirm")).not.toBeNull();
    expect(tid("smp-setup-go")!.textContent).toContain("Starting…");
    expect(polls()).toBe(0);
  });

  it("confirmed: the server accepts it, then progress shows and the rows are polled", async () => {
    const { calls, polls } = await pressSetUp();
    await act(async () => { pending!.confirm(); });
    await wait(10);
    expect(calls.filter((c) => c.method === "POST" && c.path === `/v1/samples/${GW}/setup`)).toHaveLength(1);
    expect(tid("smp-progress")).not.toBeNull();
    await wait(30);
    expect(polls()).toBeGreaterThan(0);
  });

  it("cancelled: back on the confirm with the reason, no POST, nothing polled", async () => {
    const { calls, polls } = await pressSetUp();
    await act(async () => { pending!.cancel(); });
    await wait();
    expect(tid("smp-progress")).toBeNull();
    expect(tid("smp-confirm")).not.toBeNull();
    expect(tid("smp-error")!.textContent).toBe("Not set up: you cancelled the check.");
    expect(tid("smp-setup-go")!.hasAttribute("disabled")).toBe(false);
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    expect(polls()).toBe(0);
  });
});
