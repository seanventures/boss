// @vitest-environment happy-dom
/**
 * Admission control (back-pressure), Phase 0b-C: the System Doctor (Observability › System) and
 * the Command Center show BOSS's machine as admission reads it (GET /v1/system/resources through
 * /api/system-resources): memory, swap, disk, running builds and previews, the level, what BOSS
 * does at it and what to do.
 *
 * GUARDS: a field the API did not send, sent empty ("") or of the wrong type is left out, never
 * drawn as a zero or an empty sentence; a reading that is not one renders nothing at all.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { $, mount, unmount } from "./_helpers/live-render";
import { chipWords, parseResources, resourceLines } from "../lib/system-resources";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(), usePathname: () => "/",
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
(globalThis as { React?: typeof React }).React = React;
const { ResourcesChip, ResourcesZone } = await import("../app/system-resources-ui");

const wire = (over: Record<string, unknown> = {}) => ({
  level: "elevated", reasons: ["swap is 60% used"],
  machine: { MemTotal: 8192, MemAvailable: 1024, SwapTotal: 1024, SwapFree: 400 },
  work: { builds: 1, previews: 2 },
  admission: { level: "elevated", does: "Admission control (back-pressure): one build at a time while memory is elevated." },
  todo: "Stop a preview you are not using, or raise Docker's memory.",
  disk: { free_gb: 42, used_pct: 58 },
  ...over,
});

afterEach(() => { unmount(); vi.unstubAllGlobals(); });

describe("the reading, guarded", () => {
  it("reads every field the API sends", () => {
    const v = parseResources(wire())!;
    expect(v.level).toBe("elevated");
    expect(v.memory).toEqual({ totalMb: 8192, availableMb: 1024 });
    expect(v.swap).toEqual({ totalMb: 1024, usedMb: 624 });
    expect(v.disk).toEqual({ freeGb: 42, usedPct: 58, totalGb: null });
    expect([v.builds, v.previews]).toEqual([1, 2]);
  });

  it("is nothing when it is not a reading", () => {
    for (const bad of [null, undefined, "", "ok", [], {}, { level: "" }, { level: "unknown" }]) {
      expect(parseResources(bad)).toBeNull();
    }
  });

  it("leaves out what is missing, empty or of the wrong type", () => {
    const v = parseResources({ level: "ok", machine: { MemTotal: "8192", SwapTotal: 0, SwapFree: 0 },
                               admission: { does: "" }, todo: "   ", work: { builds: "3" }, disk: { free_gb: "" } })!;
    expect(v.memory).toBeNull();
    expect(v.swap).toBeNull();                       // no swap on this machine
    expect(v.disk).toBeNull();                       // disk not reported (yet)
    expect(v.does).toBeNull();
    expect(v.todo).toBeNull();
    expect([v.builds, v.previews]).toEqual([0, 0]);
    expect(v.admission).toBe("ok");
    expect(resourceLines(v)).toEqual(["Running: 0 builds · 0 previews"]);
  });

  it("reads disk in MB too (the installer-sizing shape)", () => {
    const v = parseResources(wire({ disk: { free_mb: 10240, total_mb: 40960 } }))!;
    expect(v.disk).toEqual({ freeGb: 10, usedPct: 75, totalGb: 40 });
  });

  it("says what admission control does at each level", () => {
    expect(chipWords(parseResources(wire({ level: "ok", admission: { level: "ok" } }))!))
      .toBe("Memory ok · 1 build · 2 previews");
    expect(chipWords(parseResources(wire())!)).toBe("One build at a time: memory elevated");
    expect(chipWords(parseResources(wire({ level: "critical", admission: { level: "critical" } }))!))
      .toBe("Holding new builds: memory critical");
    expect(chipWords(parseResources(wire({ level: "critical", admission: { level: "critical", oom: true } }))!))
      .toBe("Holding every new build: out of memory");
    expect(parseResources(wire({ admission: { level: "critical", oom: "yes" } }))!.oom).toBe(false);
  });
});

describe("Observability › System: the admission control zone", () => {
  it("shows memory, swap, disk, what runs, the level and what to do", async () => {
    await mount(<ResourcesZone view={parseResources(wire())} />);
    expect($("[data-testid=obs-resources]")!.getAttribute("data-level")).toBe("elevated");
    expect($("#obs-resources-head")!.textContent).toBe("ADMISSION CONTROL");
    const level = $("[data-testid=obs-resources-level]")!;
    expect(level.textContent!.trim()).toBe("Elevated");
    expect(level.getAttribute("data-tone")).toBe("amber");
    expect(level.querySelector("svg")).not.toBeNull();               // the phosphor icon
    expect(level.title).toBe("swap is 60% used");
    expect($("[data-testid=obs-resources-memory]")!.textContent).toBe("Memory 1.0 GB free of 8.0 GB");
    expect($("[data-testid=obs-resources-swap]")!.textContent).toBe("Swap 0.6 GB used of 1.0 GB");
    expect($("[data-testid=obs-resources-disk]")!.textContent).toBe("Disk 42.0 GB free (58% used)");
    expect($("[data-testid=obs-resources-work]")!.textContent).toBe("Running 1 build · 2 previews");
    expect($("[data-testid=obs-resources-does]")!.textContent).toMatch(/^Admission control \(back-pressure\)/);
    expect($("[data-testid=obs-resources-todo]")!.textContent).toMatch(/^What to do.*raise Docker's memory/);
  });

  it("leaves out a line it has no reading for, and renders nothing without a reading", async () => {
    await mount(<ResourcesZone view={parseResources(wire({ disk: undefined, todo: "", level: "ok" }))} />);
    expect($("[data-testid=obs-resources-disk]")).toBeNull();
    expect($("[data-testid=obs-resources-todo]")).toBeNull();
    expect($("[data-testid=obs-resources-level]")!.getAttribute("data-tone")).toBe("green");
    unmount();
    await mount(<ResourcesZone view={null} />);
    expect($("[data-testid=obs-resources]")).toBeNull();
  });
});

describe("the Command Center chip", () => {
  it("names the level, every reading in its tooltip, and opens Observability › System", async () => {
    await mount(<ResourcesChip view={parseResources(wire({ level: "critical", admission: { level: "critical",
      does: "Admission control (back-pressure): holding new builds and previews while memory is critical." } }))} orgId="org_1" />);
    const chip = $("[data-testid=cc-resources]") as HTMLAnchorElement;
    expect($("[data-testid=cc-resources-text]")!.textContent).toBe("Holding new builds: memory critical");
    expect(chip.querySelector("[data-tone]")!.getAttribute("data-tone")).toBe("red");
    expect(chip.querySelector("svg")).not.toBeNull();
    expect(chip.title).toMatch(/Memory: 1\.0 GB free of 8\.0 GB/);
    expect(chip.title).toMatch(/Disk: 42\.0 GB free/);
    expect(chip.title).toMatch(/What to do: /);
    expect(chip.getAttribute("aria-label")).toMatch(/^Admission control: /);
    const href = new URL(chip.href, "http://x");
    expect([href.searchParams.get("area"), href.searchParams.get("view")]).toEqual(["observability", "system"]);
  });

  it("is absent until a reading arrives", async () => {
    await mount(<ResourcesChip view={null} />);
    expect($("[data-testid=cc-resources]")).toBeNull();
  });
});
