// @vitest-environment happy-dom
/**
 * INFRA, RE-WALKED (UI re-walk 2026-12-08, main 6470228cf):
 *
 *   X-3   the toolbar's "Add a server", "+ Add ▾" (a typed "+") and "Ask BOSS" had no icons: a
 *         worded menu now draws its phosphor icon and caret (infra-util Menu), never "+" or "▾"
 *   G-3   the VM option read "192.0.2.10, 192.0.2.10" (a host named by its address): every host
 *         option is drawn by lib/host-label, which names a machine once; Create has its icon
 *   N-12  Enter in the VM picker submitted the half-filled form: an Infra sheet or drawer holds
 *         Enter in a <select> (kit.holdEnterInPickers)
 */
import React, { act } from "react";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

import { AppTargetSheet } from "../app/infra/target-sheet";
import { hostLabel } from "../lib/host-label";
import type { Rack } from "../lib/infra-view";
import { byTestId, click, mountFleet, unmountInfra } from "./_helpers/infra-render";
import { mountAs, settle, stubFetch, tid, unmount, type Call } from "./_helpers/multirepo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

afterEach(() => { unmount(); unmountInfra(); vi.unstubAllGlobals(); });

describe("X-3 · the Infra toolbar's actions carry icons", () => {
  it("Add a server, Add and Ask BOSS each draw a phosphor icon; no typed + or ▾", async () => {
    await mountFleet("view=fleet");
    for (const id of ["infra-add-server-btn", "infra-add", "infra-ask"]) {
      const b = byTestId(id);
      expect(b, id).not.toBeNull();
      expect(b!.querySelector("svg"), id).not.toBeNull();
      expect(b!.textContent ?? "", id).not.toMatch(/[+▾▴]/);
    }
    expect(byTestId("infra-add")!.textContent).toBe("Add");
    // the menus still open
    await click("infra-add");
    expect(byTestId("infra-add-target")).not.toBeNull();
  });

  it("no worded Infra menu types its own + or ▾ (they are the Menu's icon and caret)", () => {
    const dir = join(__dirname, "..", "app", "infra");
    const bad: string[] = [];
    for (const f of readdirSync(dir)) {
      if (!f.endsWith(".tsx") || !statSync(join(dir, f)).isFile()) continue;
      for (const m of readFileSync(join(dir, f), "utf8").matchAll(/<Menu\s+label="([^"]*)"/g)) {
        if (/[+▾▴]/.test(m[1])) bad.push(`${f}: ${m[1]}`);
      }
    }
    expect(bad).toEqual([]);
  });
});

describe("G-3 · a machine is named once", () => {
  it("hostLabel drops an address that is the name", () => {
    expect(hostLabel({ name: "192.0.2.10", address: "192.0.2.10" })).toBe("192.0.2.10");
    expect(hostLabel({ name: "edge", address: "192.0.2.10" })).toBe("edge, 192.0.2.10");
    expect(hostLabel({ name: "edge", address: "192.0.2.10" }, " · ")).toBe("edge · 192.0.2.10");
    expect(hostLabel({ name: "edge", address: null })).toBe("edge");
    expect(hostLabel({ name: "", address: "192.0.2.10" })).toBe("192.0.2.10");
  });

  it("no host <option> in the console spells name and address by hand", () => {
    // delivery-workflows-ui.tsx's deploy-host picker belongs to the composer work running beside
    // this change; it moves to hostLabel with it.
    const OWNED_ELSEWHERE = new Set(["delivery-workflows-ui.tsx"]);
    const root = join(__dirname, "..", "app");
    const bad: string[] = [];
    const walk = (d: string) => {
      for (const f of readdirSync(d)) {
        const p = join(d, f);
        if (statSync(p).isDirectory()) { walk(p); continue; }
        if (!f.endsWith(".tsx") || OWNED_ELSEWHERE.has(f)) continue;
        const src = readFileSync(p, "utf8");
        if (/\{(\w+)\.name\}\{\1\.address \?|\{(\w+)\.name\} · \{\2\.address\}/.test(src)) bad.push(p);
      }
    };
    walk(root);
    expect(bad).toEqual([]);
  });

  const racks = [{ id: "dh_1", name: "192.0.2.10", address: "192.0.2.10", state: { tone: "green" } }] as unknown as Rack[];

  it("App target › Config folder › VM lists 192.0.2.10 once, and Create has its icon", async () => {
    stubFetch(() => undefined);
    await mountAs(<AppTargetSheet projectId="p1" actor="ceo" racks={racks} initialKind="config" onClose={() => {}} onCreated={() => {}} />, "owner");
    await settle();
    const opts = [...(tid("inf-target-config-vm") as HTMLSelectElement).options].map((o) => o.textContent);
    expect(opts).toEqual(["This machine", "192.0.2.10"]);
    const create = tid("inf-target-create")!;
    expect(create.querySelector("svg")).not.toBeNull();
    expect(create.textContent).toBe("Create");
  });

  it("N-12 · Enter in the VM picker does not submit the form", async () => {
    const calls = stubFetch(() => undefined);
    await mountAs(<AppTargetSheet projectId="p1" actor="ceo" racks={racks} initialKind="config" onClose={() => {}} onCreated={() => {}} />, "owner");
    await settle();
    const select = tid("inf-target-config-vm") as HTMLSelectElement;
    const enter = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    await act(async () => { select.dispatchEvent(enter); });
    expect(enter.defaultPrevented).toBe(true);
    // a text field keeps Enter (the form's own submit)
    const field = tid("inf-target-config-app") as HTMLInputElement;
    const typed = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    await act(async () => { field.dispatchEvent(typed); });
    expect(typed.defaultPrevented).toBe(false);
    expect(calls.filter((c: Call) => c.method === "POST")).toEqual([]);
  });
});
