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

import { ARRIVED_ATTR, KG_FOCUS, useArrivalFocus, wantedPlace } from "../lib/arrival-focus";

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
  useArrivalFocus(KG_FOCUS, box, { timeoutMs: 500 });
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
});
