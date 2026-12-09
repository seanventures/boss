// @vitest-environment happy-dom
/**
 * RE-WALK 5, R4-14: React #418 (hydration text mismatch) on every org-wide Approvals load.
 *
 * Found by diffing the server's HTML against the hydrated page: the Infra Agent's storage card
 * ("Storage incident on inst_… · 19:03") painted its time with lib/infra-storage clock(), a bare
 * toLocaleTimeString — the server's zone (UTC, "19:03") on the server, the viewer's zone
 * ("11:03") in the browser. The default project has that card; helpdesk does not, which is why
 * only the org-wide load broke.
 *
 * Held here, by REAL hydration: the server renders under TZ=UTC, the browser hydrates under
 * TZ=America/Los_Angeles, and React reports no recoverable error; once mounted, the card shows the
 * viewer's own time. The class (any lib/ helper formatting a time in the viewer's zone at render)
 * is held by tests/datetime-hydration.test.ts.
 */
import React, { act } from "react";
import { renderToString } from "react-dom/server";
import { hydrateRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";

import { demoDecision } from "../lib/infra-storage-demo";

vi.mock("../app/client-forms", () => ({ showToast: vi.fn() }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const before = process.env.TZ;
let root: Root | null = null;
afterEach(() => {
  act(() => root?.unmount()); root = null;
  document.body.innerHTML = "";
  if (before === undefined) delete process.env.TZ; else process.env.TZ = before;
});

describe("the storage card on Approvals hydrates without a mismatch (R4-14)", () => {
  it("server in UTC, browser in Los Angeles: no #418, then the viewer's own time", async () => {
    const { StorageDeleteDecision } = await import("../app/infra/storage-delete-decision");
    const ask = { ...demoDecision("dec_storage_backups_1")!, askedAt: "2026-11-24T19:03:00Z" };
    const node = <StorageDeleteDecision ask={ask} projectId="p1" actor="alice" />;

    process.env.TZ = "UTC";
    const html = renderToString(node);
    expect(html).toContain("· 19:03");

    process.env.TZ = "America/Los_Angeles";
    const host = document.createElement("div");
    host.innerHTML = html;
    document.body.appendChild(host);
    const errors: string[] = [];
    await act(async () => {
      root = hydrateRoot(host, node, { onRecoverableError: (e) => errors.push(String((e as Error)?.message ?? e)) });
    });
    await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
    expect(errors).toEqual([]);
    // Mounted: the viewer's zone (19:03 UTC is 11:03 in Los Angeles in November).
    expect(host.querySelector(".sdd-meta")?.textContent).toContain("· 11:03");
  });
});
