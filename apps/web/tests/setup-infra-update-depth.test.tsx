// @vitest-environment happy-dom
/**
 * NO UPDATE LOOP ON SETUP OR INFRA (UI walk 2026-12-07, X-1): one React error #185 ("Maximum
 * update depth exceeded") was logged from an onChange during Setup › Add a GitHub account › Paste
 * an access token › GitHub Enterprise Server, or Infra › + Add › App target › Config folder (VM,
 * Host id Copy, Reload URL). Both flows are walked here, keystroke by keystroke, on the real
 * components: no update-depth error, and the page settles (a bounded number of commits per key).
 */
import React, { act, Profiler } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

import { AreaShownContext } from "../lib/area-shown";
import { byTestId, click as infraClick, mountInfra, type as infraType, unmountInfra, until } from "./_helpers/infra-render";
import { click, fakeApi, flush, q, type } from "./_helpers/setup-board";
import { board } from "./_helpers/setup-fixtures";

let errors: string[] = [];
let spy: ReturnType<typeof vi.spyOn> | null = null;
beforeEach(() => {
  errors = [];
  spy = vi.spyOn(console, "error").mockImplementation((...args: unknown[]) => { errors.push(args.map(String).join(" ")); });
});
afterEach(() => { spy?.mockRestore(); vi.unstubAllGlobals(); });

const loops = () => errors.filter((e) => /Maximum update depth|#185|Too many re-renders/.test(e));

describe("Setup › Paste an access token › GitHub Enterprise Server", () => {
  let root: Root | null = null;
  let box: HTMLElement | null = null;
  afterEach(() => { act(() => root?.unmount()); box?.remove(); root = null; box = null; });

  it("typing the server address, key by key, never loops", async () => {
    const view = board();
    fakeApi(view);
    window.history.replaceState(null, "", "/?area=setup");
    const { SetupBoard } = await import("../app/setup/setup-board");
    let commits = 0;
    box = document.createElement("div");
    document.body.appendChild(box);
    root = createRoot(box);
    await act(async () => {
      root!.render(<Profiler id="setup" onRender={() => { commits += 1; }}>
        <AreaShownContext.Provider value={true}><SetupBoard projectId="p" initialView={view} layout="setup" /></AreaShownContext.Provider>
      </Profiler>);
    });
    await flush();
    await click(q(box, "su-add-account-open"));
    const panel = q(document.body, "su-add-account")!;
    await click(q(panel, "ga-other-token"));
    const addr = "https://github.example.com";
    for (let i = 1; i <= addr.length; i += 1) {
      const before = commits;
      await type(q(panel, "su-account-ghes-url"), addr.slice(0, i));
      expect(commits - before).toBeLessThan(10);
    }
    await type(q(panel, "su-account-ghes-url"), "");
    await type(q(panel, "su-account-token"), "ghp_not_a_real_token_000000000000");
    expect(loops()).toEqual([]);
  });
});

describe("Infra › + Add › App target › Config folder", () => {
  afterEach(() => { unmountInfra(); });

  it("picking the VM, copying its host id and typing the Reload URL never loops", async () => {
    const mock = await mountInfra("");
    void mock;
    await until(() => !!byTestId("infra-add"), "+ Add");
    await infraClick("infra-add");
    await infraClick("infra-add-target");
    await until(() => !!byTestId("inf-target-sheet"), "the target sheet");
    await infraClick("inf-target-kind-config");
    const vm = byTestId("inf-target-config-vm") as HTMLSelectElement;
    const options = [...vm.options].map((o) => o.value).filter(Boolean);
    expect(options.length).toBeGreaterThan(0);
    for (const v of [...options, "", ...options]) await infraType("inf-target-config-vm", v);
    if (options.length) {
      vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText: vi.fn(async () => undefined) } });
      await infraClick("inf-target-config-host-copy");
    }
    const url = "https://192.0.2.10:8443/-/reload";
    for (let i = 1; i <= url.length; i += 4) await infraType("inf-target-config-reload-url", url.slice(0, i));
    for (let i = 1; i <= 20; i += 3) await infraType("inf-target-config-health", "http://127.0.0.1:80".slice(0, i));
    expect(loops()).toEqual([]);
  });
});

describe("useUrlState: one re-read, re-rendering only when the address moved", () => {
  let root: Root | null = null;
  let box: HTMLElement | null = null;
  afterEach(() => { act(() => root?.unmount()); box?.remove(); root = null; box = null; });

  it("hands back the same reread every render, and a re-read of an unchanged address renders nothing", async () => {
    window.history.replaceState(null, "", "/?area=infra&view=fleet");
    const { useUrlState } = await import("../app/infra/kit");
    const rereads = new Set<unknown>();
    let renders = 0;
    let api: (() => void) | null = null;
    function Probe() {
      renders += 1;
      const [u, reread] = useUrlState((s) => ({ view: new URLSearchParams(s).get("view") }));
      rereads.add(reread);
      api = reread;
      return <span data-testid="probe">{u.view}</span>;
    }
    box = document.createElement("div");
    document.body.appendChild(box);
    root = createRoot(box);
    await act(async () => { root!.render(<Probe />); });
    const settled = renders;
    for (let i = 0; i < 5; i += 1) await act(async () => { api!(); });
    expect(renders).toBe(settled);
    window.history.replaceState(null, "", "/?area=infra&view=deploys");
    await act(async () => { api!(); });
    expect(box.textContent).toBe("deploys");
    expect(rereads.size).toBe(1);
  });
});
