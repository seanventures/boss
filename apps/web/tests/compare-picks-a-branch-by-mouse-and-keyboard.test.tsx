// @vitest-environment happy-dom
/**
 * RE-WALK 4, R4-1 (P1): in Repo › Compare you could not pick a branch. The pop-over sat inside
 * the compare toolbar, which took research.css's `.rp-cmp` (an `overflow: hidden` card), so only
 * its search box showed; clicks on the rows hit the page behind them, and ↓ + Enter did nothing.
 *
 * Fixed as a class: every Repo pop-over (branch/tag picker, Compare's base and compare, the
 * repository and author pickers, Clone) is an AnchoredPop — portalled onto <body>, placed fixed —
 * so no container can clip it; ↓/↑ + Enter pick a row. Click by click, mouse and keyboard.
 */
import React from "react";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { act } from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { RepoTab } from "../app/projects/repo/repo-tab";
import { placePop, POP_EDGE } from "../components/anchored-pop";
import { $, $$, click, mountAs, settle, stubFetch, tid, type, unmount } from "./_helpers/multirepo-fixtures";
import { FEAT, OLD, P, answer, ctx } from "./_helpers/repo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

async function openCompare() {
  window.history.replaceState(null, "", `/?project_id=${P}&area=project&tab=repo&rv=compare&base=main&head=${FEAT.name}`);
  stubFetch((c) => answer(c, {}));
  await mountAs(<RepoTab ctx={ctx()} fallback={null} />);
}
const url = () => new URLSearchParams(window.location.search);
async function key(el: Element | null, k: string) {
  if (!el) throw new Error(`nothing to press ${k} on`);
  await act(async () => { el.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true, cancelable: true })); });
  await settle();
}
/** A real pointer press: mousedown (which closes a pop-over clicked outside of), then click. */
async function press(el: HTMLElement | null) {
  if (!el) throw new Error("nothing to press");
  await act(async () => { el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true })); });
  await click(el);
}

beforeEach(() => { try { window.localStorage.clear(); } catch { /* none */ } });
afterEach(() => unmount());

describe("Compare's branch picker is never clipped and picks by mouse and keyboard (R4-1)", () => {
  it("the pop-over leaves the toolbar: portalled onto the body, fixed, every branch a row", async () => {
    await openCompare();
    await click(tid("rp-cmp-base"));
    const pop = tid("rp-refpop")!;
    expect(pop).not.toBeNull();
    expect(pop.parentElement).toBe(document.body);
    expect(tid("rp-cmp-bar")!.contains(pop)).toBe(false);
    expect(pop.style.position).toBe("fixed");
    expect(pop.dataset.anchoredPop).toBe("");
    expect($$("[data-testid='rp-ref-item']").length).toBe(3);
    // The toolbar no longer wears research.css's clipping card class.
    expect(tid("rp-cmp-bar")!.classList.contains("rp-cmp")).toBe(false);
  });

  it("MOUSE: base → click fix/old → the link compares fix/old, and the pop-over closes", async () => {
    await openCompare();
    await click(tid("rp-cmp-base"));
    await press($$("[data-testid='rp-ref-item']").find((e) => e.textContent?.includes(OLD.name)) ?? null);
    expect(url().get("base")).toBe(OLD.name);
    expect(url().get("head")).toBe(FEAT.name);
    expect(tid("rp-refpop")).toBeNull();
    expect(tid("rp-cmp-base-name")?.textContent).toBe(OLD.name);
  });

  it("KEYBOARD: compare → type → ↓ → Enter picks the match", async () => {
    await openCompare();
    await click(tid("rp-cmp-head"));
    const find = tid("rp-ref-find") as HTMLInputElement;
    expect(document.activeElement).toBe(find);
    await type(find, "old");
    await key(find, "ArrowDown");
    expect(document.activeElement?.getAttribute("data-testid")).toBe("rp-ref-item");
    await key(document.activeElement, "Enter");
    expect(url().get("head")).toBe(OLD.name);
    expect(tid("rp-refpop")).toBeNull();
  });

  it("KEYBOARD: ↓ ↓ ↑ walk the rows, ↑ on the first row returns to the box, Enter in the box picks the first match", async () => {
    await openCompare();
    await click(tid("rp-cmp-head"));
    const find = tid("rp-ref-find") as HTMLInputElement;
    const rows = $$("[data-testid='rp-ref-item']");
    await key(find, "ArrowDown");
    expect(document.activeElement).toBe(rows[0]);
    await key(document.activeElement, "ArrowDown");
    expect(document.activeElement).toBe(rows[1]);
    await key(document.activeElement, "ArrowUp");
    await key(document.activeElement, "ArrowUp");
    expect(document.activeElement).toBe(find);
    await type(find, "fix/");
    await key(find, "Enter");
    expect(url().get("head")).toBe(OLD.name);
  });

  it("Esc closes it and gives focus back to the picker; a press outside closes it", async () => {
    await openCompare();
    await click(tid("rp-cmp-base"));
    await key(tid("rp-ref-find"), "Escape");
    expect(tid("rp-refpop")).toBeNull();
    expect(document.activeElement).toBe(tid("rp-cmp-base"));
    await click(tid("rp-cmp-base"));
    await act(async () => { document.body.dispatchEvent(new MouseEvent("mousedown", { bubbles: true })); });
    await settle();
    expect(tid("rp-refpop")).toBeNull();
  });
});

describe("placement: below when it fits, above when there is more room, never past the gutter", () => {
  const a = (top: number, left: number) => ({ top, left, right: left + 120, bottom: top + 28, width: 120, height: 28 });
  it("opens below the anchor with its height capped to the room", () => {
    const p = placePop(a(100, 200), { width: 352, height: 354 }, 1680, 900);
    expect(p.up).toBe(false);
    expect(p.top).toBe(134);
    expect(p.left).toBe(200);
    expect(p.maxHeight).toBe(900 - 128 - 6 - POP_EDGE);
  });
  it("flips above when the anchor sits low", () => {
    const p = placePop(a(800, 200), { width: 352, height: 354 }, 1680, 900);
    expect(p.up).toBe(true);
    expect(p.top + Math.min(354, p.maxHeight)).toBeLessThanOrEqual(800);
  });
  it("is slid inside the 16 px gutter at 400 px", () => {
    const p = placePop(a(100, 300), { width: 352, height: 200 }, 400, 800);
    expect(p.left).toBeGreaterThanOrEqual(POP_EDGE);
    expect(p.left + Math.min(352, 400 - 2 * POP_EDGE)).toBeLessThanOrEqual(400 - POP_EDGE);
  });
});

describe("guard: the Repo tab never wears a class another global sheet clips with", () => {
  it("no className in repo-tab.tsx is a research.css class whose rule sets overflow", () => {
    const css = readFileSync(join(__dirname, "../app/research/research.css"), "utf8");
    const clipping = new Set<string>();
    for (const m of css.matchAll(/([^{}]+)\{([^}]*)\}/g)) {
      if (!/overflow\s*:\s*(hidden|auto|scroll|clip)/.test(m[2])) continue;
      // The rule's subject (the last compound of each selector) is what gets clipped.
      for (const sel of m[1].split(",")) {
        const subject = sel.trim().split(/[\s>+~]+/).pop() ?? "";
        for (const c of subject.matchAll(/\.([a-zA-Z][\w-]*)/g)) clipping.add(c[1]);
      }
    }
    const src = readFileSync(join(__dirname, "../app/projects/repo/repo-tab.tsx"), "utf8");
    const used = new Set<string>();
    for (const m of src.matchAll(/className=(?:"([^"]+)"|\{`([^`]+)`\})/g)) for (const c of (m[1] ?? m[2]).split(/\s+/)) used.add(c);
    expect([...used].filter((c) => clipping.has(c))).toEqual([]);
  });
});

describe("Esc closes only the pop-over, never the sheet it opened from", () => {
  it("a sheet's own Esc listener does not hear the Esc that closed the list", async () => {
    let sheetClosed = 0;
    const onDocEsc = (e: KeyboardEvent) => { if (e.key === "Escape") sheetClosed += 1; };
    document.addEventListener("keydown", onDocEsc);
    try {
      await openCompare();
      await click(tid("rp-cmp-base"));
      await key(tid("rp-ref-find"), "Escape");
      expect(tid("rp-refpop")).toBeNull();
      expect(sheetClosed).toBe(0);
      // With the list closed, Esc reaches the sheet again.
      await key(tid("rp-cmp-base"), "Escape");
      expect(sheetClosed).toBe(1);
    } finally { document.removeEventListener("keydown", onDocEsc); }
  });
});
