// @vitest-environment happy-dom
/**
 * A config target is added from Infra › Fleet › + Add › App target › Config folder (Demo video 2
 * practice run, wfr_1e86613cedad4cdcaa6d): production waited ~10 h on two approvals and then
 * failed for want of a production config target, which only an MCP tool could make. The sheet now
 * posts it to POST /v1/projects/{id}/config-targets (the route `boss targets add config` calls), a
 * run's blocker links straight to it (`add=target&kind=config&env=production`, no machine needed
 * first), and a refusal shows as words.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

import { addFromUrl } from "../app/infra/fleet";
import { AppTargetSheet } from "../app/infra/target-sheet";
import { readInfraUrl, type Rack } from "../lib/infra-view";
import { click, mountAs, settle, stubFetch, tid, unmount, type Call } from "./_helpers/multirepo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const P = "northgate";
const ROUTE = `/v1/projects/${P}/config-targets`;
const racks = [{ id: "dh_1", name: "edge", address: "192.0.2.10", state: { tone: "green" } }] as unknown as Rack[];

const fill = (id: string, value: string) => { (tid(id) as HTMLInputElement | HTMLSelectElement).value = value; };

afterEach(() => { unmount(); });

describe("App target › Config folder", () => {
  it("opens on Config folder for production and posts the target to the config-targets route", async () => {
    const calls = stubFetch((c: Call) => {
      if (c.path === `/v1/projects/${P}/repositories`) return { body: { repositories: [] } };
      if (c.method === "POST" && c.path === ROUTE) return { status: 201, body: { ok: true, target_id: "deptgt_prod", resumed: ["step:wfs_1"] } };
      return undefined;
    });
    const created = vi.fn();
    await mountAs(<AppTargetSheet projectId={P} actor="ceo" racks={racks} environment="production" initialKind="config"
                                  onClose={() => {}} onCreated={created} />, "owner");
    await settle();
    expect(tid("inf-target-kind-config")!.getAttribute("aria-checked")).toBe("true");
    expect((tid("inf-target-config-env") as HTMLSelectElement).value).toBe("production");
    expect((tid("inf-target-config-vm") as HTMLSelectElement).value).toBe("");   // This machine
    fill("inf-target-config-app", "Northgate gateway config");
    fill("inf-target-config-dir", "/srv/gateway/tenants");
    fill("inf-target-config-health", "https://gw.example.com/readyz");
    await click(tid("inf-target-create"));
    await settle();
    const post = calls.find((c) => c.method === "POST")!;
    expect(post.path).toBe(ROUTE);
    expect(post.body).toMatchObject({ actor: "ceo", app_name: "Northgate gateway config", environment: "production",
      directory: "/srv/gateway/tenants", health_url: "https://gw.example.com/readyz", reload_command: null, host_id: null });
    expect(created).toHaveBeenCalledWith("deptgt_prod");
  });

  it("refuses a relative directory before any request, and says an API refusal in words", async () => {
    const calls = stubFetch((c: Call) => {
      if (c.method === "POST" && c.path === ROUTE) {
        return { status: 422, body: { detail: { headline: "That directory is outside the allowed roots.", action: "Set BOSS_CONFIG_DEPLOY_ROOTS.",
                                                 message: "That directory is outside the allowed roots. Set BOSS_CONFIG_DEPLOY_ROOTS." } } };
      }
      return undefined;
    });
    await mountAs(<AppTargetSheet projectId={P} actor="ceo" racks={racks} onClose={() => {}} onCreated={() => {}} />, "owner");
    await settle();
    await click(tid("inf-target-kind-config"));
    fill("inf-target-config-app", "Gw");
    fill("inf-target-config-dir", "tenants");
    fill("inf-target-config-health", "http://gw/readyz");
    await click(tid("inf-target-create"));
    await settle();
    expect(tid("inf-target-sheet-error")!.textContent).toContain("absolute path");
    expect(calls.some((c) => c.method === "POST")).toBe(false);
    fill("inf-target-config-dir", "/etc/gw");
    await click(tid("inf-target-create"));
    await settle();
    const error = tid("inf-target-sheet-error")!.textContent!;
    expect(error).toContain("outside the allowed roots");
    expect(error).not.toMatch(/[{}"]/);
  });

  it("a blocker's link opens the sheet even with no machine yet", () => {
    const url = readInfraUrl("?area=infra&view=fleet&add=target&kind=config&env=production");
    expect(url).toMatchObject({ add: "target", kind: "config", env: "production" });
    expect(addFromUrl("target", 0, "config")).toBe("target");
    expect(addFromUrl("target", 0, null)).toBe("host");
  });
});
