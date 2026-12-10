// @vitest-environment happy-dom
/**
 * A LINK LANDS ON ITS ACTION (UI re-walk N-2; lib/arrival-focus). Library › Rulebook › Load sample
 * opened Knowledge Graph › Documents at its top, the "Load the … rulebook" button below the fold.
 * The link names the place (`?kg_focus=dq-rulebook`); the page scrolls to it, marks it, focuses
 * its button and drops the parameter, also when the place renders late or the area was already
 * mounted (popstate).
 */
import React, { act, useRef, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ARRIVED_ATTR, KG_FOCUS, REMEMBER_MS, arriveAt, rememberArrival, rememberedPlace, useArrivalFocus, wantedPlace } from "../lib/arrival-focus";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root | null = null;
let host: HTMLDivElement | null = null;
afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  root = null; host = null;
  window.history.replaceState(null, "", "/");
  vi.useRealTimers();
});

let showLate: (v: boolean) => void = () => {};
function Page() {
  const box = useRef<HTMLElement | null>(null);
  const [late, setLate] = useState(false);
  showLate = setLate;
  useArrivalFocus(KG_FOCUS, box, { timeoutMs: 500, settleMs: 10 });
  return (
    <section ref={box}>
      <p>Assign the banking-regulatory pack first.</p>
      {late ? (
        <div data-focus-key="dq-rulebook" data-testid="place">
          <button type="button" disabled>Disabled</button>
          <button type="button" data-testid="load">Load the rulebook</button>
        </div>
      ) : null}
    </section>
  );
}

async function mount() {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => { root!.render(<Page />); });
}
const wait = (ms: number) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });
const place = () => document.querySelector<HTMLElement>('[data-testid="place"]');

describe("arrival focus", () => {
  it("reads only a plain place key from the URL", () => {
    expect(wantedPlace(KG_FOCUS, "?kg_focus=dq-rulebook")).toBe("dq-rulebook");
    expect(wantedPlace(KG_FOCUS, '?kg_focus=a"],x')).toBeNull();
    expect(wantedPlace(KG_FOCUS, "?kg_tab=documents")).toBeNull();
  });

  it("waits for a place that renders late, scrolls to it, marks it, focuses its button, drops the parameter", async () => {
    window.history.replaceState(null, "", "/?area=knowledge&kg_tab=documents&kg_focus=dq-rulebook");
    const scrolled = vi.fn();
    (HTMLElement.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = scrolled;
    await mount();
    expect(place()).toBeNull();
    await act(async () => { showLate(true); });
    await wait(40);
    expect(scrolled).toHaveBeenCalled();
    expect(place()!.getAttribute(ARRIVED_ATTR)).toBe("true");
    expect(document.activeElement?.getAttribute("data-testid")).toBe("load");
    expect(new URLSearchParams(window.location.search).get("kg_focus")).toBeNull();
    expect(new URLSearchParams(window.location.search).get("kg_tab")).toBe("documents");
  });

  it("an area already on screen arrives when a link pushes the place (popstate)", async () => {
    const scrolled = vi.fn();
    (HTMLElement.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = scrolled;
    await mount();
    await act(async () => { showLate(true); });
    await wait(30);
    expect(scrolled).not.toHaveBeenCalled();
    window.history.pushState(null, "", "/?area=knowledge&kg_focus=dq-rulebook");
    await act(async () => { window.dispatchEvent(new PopStateEvent("popstate")); });
    await wait(150);
    expect(scrolled).toHaveBeenCalledTimes(1);
    expect(place()!.getAttribute(ARRIVED_ATTR)).toBe("true");
  });

  it("clicked through from another area: waits until its area is shown, then arrives (re-walk 2 N-2)", async () => {
    // The console renders every area and reveals one with CSS: Documents is mounted, hidden,
    // when Library's link is followed. Arriving then scrolled nothing and left the page at top.
    const scrolled = vi.fn();
    (HTMLElement.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = scrolled;
    host = document.createElement("div");
    host.style.display = "none";
    document.body.appendChild(host);
    root = createRoot(host);
    await act(async () => { root!.render(<Page />); });
    await act(async () => { showLate(true); });
    window.history.pushState(null, "", "/?area=knowledge&kg_tab=documents&kg_focus=dq-rulebook");
    await act(async () => { window.dispatchEvent(new PopStateEvent("popstate")); });
    await wait(120);
    expect(scrolled).not.toHaveBeenCalled();
    expect(place()!.getAttribute(ARRIVED_ATTR)).toBeNull();
    expect(new URLSearchParams(window.location.search).get("kg_focus")).toBe("dq-rulebook");
    // The console reveals the area (an attribute above the page changes).
    await act(async () => { host!.style.display = ""; });
    await wait(30);
    expect(scrolled).toHaveBeenCalledTimes(1);
    expect(place()!.getAttribute(ARRIVED_ATTR)).toBe("true");
    expect(document.activeElement?.getAttribute("data-testid")).toBe("load");
    expect(new URLSearchParams(window.location.search).get("kg_focus")).toBeNull();
  });

  it("drops the parameter so the router learns it: no Next state rides along (re-walk 3 Q-6)", async () => {
    window.history.replaceState({ __NA: true }, "", "/?area=knowledge&kg_tab=documents&kg_focus=dq-rulebook");
    (HTMLElement.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = vi.fn();
    const replace = vi.spyOn(window.history, "replaceState");
    await mount();
    await act(async () => { showLate(true); });
    await wait(40);
    const drop = replace.mock.calls.find((c) => !String(c[2]).includes("kg_focus"));
    expect(drop?.[0]).toBeNull();
    replace.mockRestore();
  });
});

/** A ResizeObserver the test drives: `grow()` reports a size change to every observer. */
class FakeResizeObserver {
  static all: FakeResizeObserver[] = [];
  watched: Element[] = [];
  constructor(private cb: ResizeObserverCallback) { FakeResizeObserver.all.push(this); }
  observe(el: Element) { this.watched.push(el); if (this.watched.length === 1) queueMicrotask(() => this.cb([], this as unknown as ResizeObserver)); }
  unobserve() {}
  disconnect() { this.watched = []; FakeResizeObserver.all = FakeResizeObserver.all.filter((o) => o !== this); }
  static grow() { for (const o of [...FakeResizeObserver.all]) if (o.watched.length) o.cb([], o as unknown as ResizeObserver); }
}

describe("arrival survives the page growing above the place (re-walk 3 N-2)", () => {
  const realRO = globalThis.ResizeObserver;
  afterEach(() => { (globalThis as { ResizeObserver?: unknown }).ResizeObserver = realRO; FakeResizeObserver.all = []; });

  function placeIn(): HTMLElement {
    host = document.createElement("div");
    host.innerHTML = '<section><div data-testid="place"><button type="button" data-testid="load">Load</button></div></section>';
    document.body.appendChild(host);
    return host.querySelector<HTMLElement>('[data-testid="place"]')!;
  }

  it("re-aligns while panels above it grow, and marks it only once the layout has settled", async () => {
    (globalThis as { ResizeObserver?: unknown }).ResizeObserver = FakeResizeObserver;
    const scrolled = vi.fn();
    (HTMLElement.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = scrolled;
    const el = placeIn();
    arriveAt(el, { settleMs: 60, maxMs: 2000 });
    expect(scrolled).toHaveBeenCalledTimes(1);
    expect(document.activeElement?.getAttribute("data-testid")).toBe("load");
    // Its ancestors are watched: anything above it growing grows one of them.
    expect(FakeResizeObserver.all[0].watched).toContain(host);
    await wait(5);
    for (let i = 0; i < 3; i += 1) {
      await act(async () => { FakeResizeObserver.grow(); });
      await wait(30);
      expect(el.getAttribute(ARRIVED_ATTR)).toBeNull();
    }
    expect(scrolled.mock.calls.length).toBeGreaterThanOrEqual(4);
    expect(scrolled.mock.calls.at(-1)?.[0]).toMatchObject({ block: "center" });
    await wait(90);
    expect(el.getAttribute(ARRIVED_ATTR)).toBe("true");
    const after = scrolled.mock.calls.length;
    await act(async () => { FakeResizeObserver.grow(); });
    await wait(30);
    expect(scrolled.mock.calls.length).toBe(after);
  });

  it("a page that never stops growing is still marked, at the bound", async () => {
    (globalThis as { ResizeObserver?: unknown }).ResizeObserver = FakeResizeObserver;
    (HTMLElement.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = vi.fn();
    const el = placeIn();
    arriveAt(el, { settleMs: 50, maxMs: 120 });
    for (let i = 0; i < 6; i += 1) { await act(async () => { FakeResizeObserver.grow(); }); await wait(25); }
    expect(el.getAttribute(ARRIVED_ATTR)).toBe("true");
  });

  it("the person's own scroll wins: a wheel stops the re-aligning and marks it", async () => {
    (globalThis as { ResizeObserver?: unknown }).ResizeObserver = FakeResizeObserver;
    const scrolled = vi.fn();
    (HTMLElement.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = scrolled;
    const el = placeIn();
    arriveAt(el, { settleMs: 500, maxMs: 2000 });
    await wait(5);
    await act(async () => { window.dispatchEvent(new Event("wheel")); });
    expect(el.getAttribute(ARRIVED_ATTR)).toBe("true");
    const after = scrolled.mock.calls.length;
    await act(async () => { FakeResizeObserver.grow(); });
    await wait(30);
    expect(scrolled.mock.calls.length).toBe(after);
  });
});

describe("re-walk 4 N-2: the arrival stays with its place when the place is drawn again", () => {
  it("a place re-drawn after the landing (a late re-read) is landed on again; the person's scroll ends it", async () => {
    window.history.replaceState(null, "", "/?area=knowledge&kg_tab=documents&kg_focus=dq-rulebook");
    const scrolled: Element[] = [];
    (HTMLElement.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = function (this: Element) { scrolled.push(this); };
    await mount();
    await act(async () => { showLate(true); });
    await wait(40);
    const first = place()!;
    expect(scrolled).toContain(first);
    // About 5 s later the list re-renders: the place goes and is drawn again, a new element.
    await act(async () => { showLate(false); });
    await act(async () => { showLate(true); });
    await wait(40);
    const again = place()!;
    expect(again).not.toBe(first);
    expect(scrolled).toContain(again);
    expect(again.getAttribute(ARRIVED_ATTR)).toBe("true");
    // Once the person scrolls, a later re-draw leaves the page where they put it.
    window.dispatchEvent(new Event("wheel"));
    const before = scrolled.length;
    await act(async () => { showLate(false); });
    await act(async () => { showLate(true); });
    await wait(40);
    expect(scrolled.length).toBe(before);
  });
});

describe("#507 review: a press or a scrollbar drag is the person's too", () => {
  it("pointerdown ends the re-landing", async () => {
    window.history.replaceState(null, "", "/?area=knowledge&kg_tab=documents&kg_focus=dq-rulebook");
    const scrolled: Element[] = [];
    (HTMLElement.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = function (this: Element) { scrolled.push(this); };
    await mount();
    await act(async () => { showLate(true); });
    await wait(40);
    window.dispatchEvent(new Event("pointerdown"));
    const before = scrolled.length;
    await act(async () => { showLate(false); });
    await act(async () => { showLate(true); });
    await wait(40);
    expect(scrolled.length).toBe(before);
  });
});

describe("re-walk 5 N-2: the place survives a first-visit page load, and the page cannot scroll it away", () => {
  const spyScroll = () => {
    const scrolled: Element[] = [];
    (HTMLElement.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = function (this: Element) { scrolled.push(this); };
    return scrolled;
  };
  afterEach(() => { try { window.sessionStorage.clear(); } catch { /* none */ } });

  it("a page load that dropped kg_focus still lands on the place the link remembered, then forgets it", async () => {
    rememberArrival(KG_FOCUS, "dq-rulebook", "knowledge");
    // The first visit's document load arrived WITHOUT the parameter.
    window.history.replaceState(null, "", "/?area=knowledge&kg_tab=documents");
    const scrolled = spyScroll();
    await mount();
    await act(async () => { showLate(true); });
    await wait(40);
    expect(scrolled).toContain(place());
    expect(place()!.getAttribute(ARRIVED_ATTR)).toBe("true");
    expect(rememberedPlace(KG_FOCUS)).toBeNull();
  });

  it("a remembered place is only for its own area, and only for a short while", () => {
    rememberArrival(KG_FOCUS, "dq-rulebook", "knowledge", 1_000);
    expect(rememberedPlace(KG_FOCUS, "?area=knowledge", 2_000)).toBe("dq-rulebook");
    expect(rememberedPlace(KG_FOCUS, "?area=setup", 2_000)).toBeNull();
    expect(rememberedPlace(KG_FOCUS, "?area=knowledge", 1_000 + REMEMBER_MS + 1)).toBeNull();
    rememberArrival(KG_FOCUS, 'a"],x', "knowledge");
    expect(rememberedPlace(KG_FOCUS, "?area=knowledge")).toBeNull();
  });

  it("the Library's Load sample link remembers its place when followed", async () => {
    const { AreaLink } = await import("../app/area-link");
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    await act(async () => { root!.render(<AreaLink area="knowledge" params={{ kg_tab: "documents", [KG_FOCUS]: "dq-rulebook" }} testId="go">Load sample</AreaLink>); });
    const a = document.querySelector<HTMLAnchorElement>('[data-testid="go"]')!;
    expect(a.getAttribute("href")).toContain("kg_focus=dq-rulebook");
    a.addEventListener("click", (e) => e.preventDefault());   // no navigation in the test
    await act(async () => { a.click(); });
    window.history.replaceState(null, "", "/?area=knowledge");
    expect(rememberedPlace(KG_FOCUS)).toBe("dq-rulebook");
  });

  it("scrolled out of view by the page (no wheel, key or press of the person's), it is brought back", async () => {
    window.history.replaceState(null, "", "/?area=knowledge&kg_tab=documents&kg_focus=dq-rulebook");
    const scrolled = spyScroll();
    await mount();
    await act(async () => { showLate(true); });
    await wait(40);
    const el = place()!;
    const before = scrolled.length;
    // The page re-renders and the window goes back to the top: the card now sits below the fold.
    el.getBoundingClientRect = () => ({ top: 952, bottom: 1031, left: 0, right: 100, width: 100, height: 79, x: 0, y: 952, toJSON: () => ({}) }) as DOMRect;
    Object.defineProperty(window, "innerHeight", { value: 890, configurable: true });
    await act(async () => { window.dispatchEvent(new Event("scroll")); });
    await wait(200);
    expect(scrolled.length).toBeGreaterThan(before);
    expect(scrolled.at(-1)).toBe(el);
    // The person's own wheel ends it: their scroll away stays.
    window.dispatchEvent(new Event("wheel"));
    const after = scrolled.length;
    await act(async () => { window.dispatchEvent(new Event("scroll")); });
    await wait(200);
    expect(scrolled.length).toBe(after);
  });

  it("a place re-drawn hidden and revealed later (an attribute change) is landed on again", async () => {
    window.history.replaceState(null, "", "/?area=knowledge&kg_tab=documents&kg_focus=dq-rulebook");
    const scrolled = spyScroll();
    await mount();
    await act(async () => { showLate(true); });
    await wait(40);
    // The area re-mounts hidden, then the shell reveals it.
    host!.hidden = true;
    await act(async () => { showLate(false); });
    await act(async () => { showLate(true); });
    await wait(40);
    const redrawn = place()!;
    expect(scrolled).not.toContain(redrawn);
    await act(async () => { host!.hidden = false; });
    await wait(40);
    expect(scrolled).toContain(redrawn);
  });
});

describe("re-walk 6 N-2: a cold first visit still arrives, however late the place is drawn", () => {
  let showCold: (v: boolean) => void = () => {};
  function ColdPage() {
    const box = useRef<HTMLElement | null>(null);
    const [late, setLate] = useState(false);
    showCold = setLate;
    useArrivalFocus(KG_FOCUS, box);   // the page's own defaults, as Documents uses them
    return (
      <section ref={box}>
        {late ? <div data-focus-key="dq-rulebook" data-testid="place"><button type="button">Load the rulebook</button></div> : null}
      </section>
    );
  }
  async function mountCold() {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    await act(async () => { root!.render(<ColdPage />); });
  }
  afterEach(() => { try { window.sessionStorage.clear(); } catch { /* none */ } });

  it("the place drawn 20 s after a load that lost kg_focus is still landed on", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    rememberArrival(KG_FOCUS, "dq-rulebook", "knowledge");
    window.history.replaceState(null, "", "/?area=knowledge&kg_tab=documents");
    await mountCold();
    await act(async () => { vi.advanceTimersByTime(20_000); });
    await act(async () => { showCold(true); });
    await act(async () => { vi.advanceTimersByTime(1_000); });
    expect(place()!.getAttribute(ARRIVED_ATTR)).toBe("true");
    expect(rememberedPlace(KG_FOCUS)).toBeNull();
  });

  it("the person's own scroll while it waits lets the place go: no late jump", async () => {
    window.history.replaceState(null, "", "/?area=knowledge&kg_tab=documents&kg_focus=dq-rulebook");
    rememberArrival(KG_FOCUS, "dq-rulebook", "knowledge");
    await mountCold();
    await act(async () => { window.dispatchEvent(new WheelEvent("wheel")); });
    await act(async () => { showCold(true); });
    await wait(50);
    expect(place()!.getAttribute(ARRIVED_ATTR)).toBeNull();
    expect(new URLSearchParams(window.location.search).get("kg_focus")).toBeNull();
    expect(rememberedPlace(KG_FOCUS)).toBeNull();
  });
});
