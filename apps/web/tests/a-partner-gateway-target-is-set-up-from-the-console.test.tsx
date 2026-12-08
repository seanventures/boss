// @vitest-environment happy-dom
/**
 * A DESIGN PARTNER SETS UP THEIR OWN GATEWAY'S TARGETS FROM THE CONSOLE (BOSSAPP-1593, gaps 2, 7).
 *
 * The guide had to send them to a terminal: the Config folder form had no Reload URL, and the
 * CLI needed a host id (dh_…) the console showed nowhere. And a health URL on localhost got the
 * run "no response" with no reason. Pinned, every control against the real route:
 *   Reload URL         → POST /v1/projects/{id}/config-targets  body.reload_url
 *   VM › Host id Copy  → the selected machine's id, copied (the id `--host` takes)
 *   Host drawer › Host id Copy → the machine's id in FACTS, copied
 *   a loopback Health URL → said under the field before Create
 */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

import { AppTargetSheet } from "../app/infra/target-sheet";
import { healthUrlHint, loopbackHost, reloadUrlProblem } from "../lib/config-target";
import type { Rack } from "../lib/infra-view";
import { choose, click, mountAs, settle, stubFetch, tid, type, unmount, type Call } from "./_helpers/multirepo-fixtures";
import { byTestId, click as clickInfra, mountFleet, unmountInfra } from "./_helpers/infra-render";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const P = "gateway";
const ROUTE = `/v1/projects/${P}/config-targets`;
const racks = [{ id: "dh_stg", name: "gw-staging", address: "192.0.2.10", state: { tone: "green" } }] as unknown as Rack[];
const fill = (id: string, value: string) => { (tid(id) as HTMLInputElement).value = value; };

let copied: string[] = [];
beforeEach(() => {
  copied = [];
  Object.defineProperty(navigator, "clipboard", {
    configurable: true, value: { writeText: async (t: string) => { copied.push(t); } },
  });
});

const typeHealth = (value: string) => type(tid("inf-target-config-health"), value);

describe("Config folder: reload URL and host id", () => {
  afterEach(() => unmount());

  it("posts the reload URL and the picked machine's id to the config-targets route", async () => {
    const calls = stubFetch((c: Call) => {
      if (c.method === "POST" && c.path === ROUTE) return { status: 201, body: { ok: true, target_id: "deptgt_stg", resumed: [] } };
      return undefined;
    });
    await mountAs(<AppTargetSheet projectId={P} actor="ceo" racks={racks} initialKind="config"
                                  onClose={() => {}} onCreated={() => {}} />, "owner");
    await settle();
    expect(tid("inf-target-config-host-id")).toBeNull();          // This machine: no id to show
    await choose(tid("inf-target-config-vm"), "dh_stg");
    expect(tid("inf-target-config-host-id")!.textContent).toContain("dh_stg");
    await click(tid("inf-target-config-host-copy"));
    expect(copied).toEqual(["dh_stg"]);
    fill("inf-target-config-app", "Partner gateway");
    fill("inf-target-config-dir", "/srv/gateway/staging/partners");
    fill("inf-target-config-health", "https://192.0.2.10:8443/readyz");
    fill("inf-target-config-reload-url", "https://192.0.2.10:8443/-/reload");
    await click(tid("inf-target-create"));
    await settle();
    const post = calls.find((c) => c.method === "POST")!;
    expect(post.path).toBe(ROUTE);
    expect(post.body).toMatchObject({ app_name: "Partner gateway", environment: "staging", host_id: "dh_stg",
      directory: "/srv/gateway/staging/partners", health_url: "https://192.0.2.10:8443/readyz",
      reload_url: "https://192.0.2.10:8443/-/reload", reload_command: null });
  });

  it("refuses a reload URL that is not http(s) before any request", async () => {
    const calls = stubFetch(() => undefined);
    await mountAs(<AppTargetSheet projectId={P} actor="ceo" racks={racks} initialKind="config"
                                  onClose={() => {}} onCreated={() => {}} />, "owner");
    await settle();
    fill("inf-target-config-app", "Gw");
    fill("inf-target-config-dir", "/srv/gateway/staging");
    fill("inf-target-config-health", "https://192.0.2.10/readyz");
    fill("inf-target-config-reload-url", "ftp://192.0.2.10/reload");
    await click(tid("inf-target-create"));
    await settle();
    expect(tid("inf-target-sheet-error")!.textContent).toContain("http(s) URL");
    expect(calls.some((c) => c.method === "POST")).toBe(false);
  });

  it("says a loopback health URL cannot be reached, and says nothing for a real address", async () => {
    stubFetch(() => undefined);
    await mountAs(<AppTargetSheet projectId={P} actor="ceo" racks={racks} initialKind="config"
                                  onClose={() => {}} onCreated={() => {}} />, "owner");
    await settle();
    await typeHealth("http://localhost:8443/readyz");
    const hint = tid("inf-target-config-health-hint")!.textContent!;
    expect(hint).toContain("localhost is a loopback address");
    expect(hint).toContain("host.docker.internal");
    await typeHealth("https://192.0.2.10:8443/readyz");
    expect(tid("inf-target-config-health-hint")).toBeNull();
  });
});

describe("Host drawer: the host id", () => {
  afterEach(() => unmountInfra());

  it("shows the machine's id in FACTS and copies it", async () => {
    await mountFleet("view=fleet&host=h_ready");
    const id = byTestId("inf-host-id")!;
    expect(id.textContent).toContain("h_ready");
    await clickInfra("inf-host-copy-id");
    expect(copied).toEqual(["h_ready"]);
  });
});

describe("config-target words", () => {
  it("knows loopback addresses and only those", () => {
    for (const u of ["http://localhost/x", "http://127.0.0.1:8/x", "http://[::1]:8/x", "http://api.localhost/x", "http://0.0.0.0/x"]) {
      expect(loopbackHost(u)).not.toBeNull();
    }
    for (const u of ["https://192.0.2.10/x", "http://host.docker.internal:8443/x", "not a url"]) {
      expect(loopbackHost(u)).toBeNull();
      expect(healthUrlHint(u)).toBeNull();
    }
    expect(reloadUrlProblem("")).toBeNull();
    expect(reloadUrlProblem("https://192.0.2.10/-/reload")).toBeNull();
    expect(reloadUrlProblem("192.0.2.10/-/reload")).toContain("http(s)");
  });
});
