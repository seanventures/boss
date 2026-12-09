"use client";

/**
 * A LINK LANDS ON ITS ACTION, NOT AT THE TOP OF A PAGE (UI re-walk N-2).
 *
 * Library › Rulebook › Load sample opened Knowledge Graph › Documents at its top, where the
 * page said "Assign the banking-regulatory pack first…" and the "Load the … rulebook" button sat
 * below the fold: the action looked like a dead end. A link that means a place inside a page
 * names it in the URL (`?kg_focus=dq-rulebook`); the page marks that place
 * `data-focus-key="dq-rulebook"`; `useArrivalFocus` scrolls it into view, marks it
 * (`data-arrived`, styled by the page) and moves keyboard focus to its first control, then drops
 * the parameter so a reload or Back does not jump again.
 *
 * The place may render late (its data loads after the page), and the area may already be on
 * screen when the link is followed (the console reveals areas in place, then fires popstate), so
 * it is looked for on mount and on every popstate, and watched for a few seconds after.
 *
 * ARRIVED ONLY ONCE IT IS SHOWN (UI re-walk 2 N-2). The console renders EVERY area into the page
 * and reveals one with CSS (lib/area-visibility). Clicked through from Library, Documents was
 * already mounted inside the hidden Knowledge area, so the place was "found" before it could be
 * seen: scrolling a hidden element does nothing, and the page stayed at its top. A fresh load
 * worked because the area was shown from the start. The place now counts as found only when it
 * is shown, and the watch also sees the area being revealed (an attribute change above the page).
 */
import { useEffect, type RefObject } from "react";

import { replaceUrl } from "./url-write";

/** Knowledge Graph's place parameter. */
export const KG_FOCUS = "kg_focus";
/** The attribute a page marks a place with; the URL parameter's value names it. */
export const FOCUS_KEY_ATTR = "data-focus-key";
/** Set on the place once it has settled in view, for the page to show it; cleared after `markMs`. */
export const ARRIVED_ATTR = "data-arrived";

const KEY = /^[a-z0-9][a-z0-9-]{0,63}$/;

/** The place the URL asks for, or null (a key outside a-z0-9- is ignored, never a selector). */
export function wantedPlace(param: string, search?: string): string | null {
  try {
    const raw = new URLSearchParams(search ?? window.location.search).get(param);
    return raw && KEY.test(raw) ? raw : null;
  } catch {
    return null;
  }
}

function dropParam(param: string): void {
  try {
    const url = new URL(window.location.href);
    if (!url.searchParams.has(param)) return;
    url.searchParams.delete(param);
    // Through lib/url-write: Next's own history state here would leave the router holding the
    // old URL, and it wrote `kg_focus` back on the next navigation (re-walk 3 Q-6).
    replaceUrl(url.toString());
  } catch { /* not a browser */ }
}

/** Whether the place is on screen: connected, and neither it nor any ancestor is `hidden` or
 *  `display: none` (the console's hidden areas). */
export function isShown(el: HTMLElement): boolean {
  if (!el.isConnected) return false;
  for (let at: HTMLElement | null = el; at; at = at.parentElement) {
    if (at.hidden) return false;
    try { if (window.getComputedStyle(at).display === "none") return false; } catch { /* no styles */ }
  }
  return true;
}

export type ArriveOptions = {
  /** How long the mark stays once set. */
  markMs?: number;
  /** The layout counts as settled after this long without a size change. */
  settleMs?: number;
  /** Re-aligning never goes on longer than this, settled or not. */
  maxMs?: number;
};

/** The place's ancestors up to the document: one of them grows when anything above it does. */
function sizeWatched(el: HTMLElement): HTMLElement[] {
  const out: HTMLElement[] = [];
  for (let at: HTMLElement | null = el; at; at = at.parentElement) out.push(at);
  return out;
}

/**
 * Scroll the place into view, give its first enabled control the keyboard, and mark it once it
 * has STAYED in view.
 *
 * THE SCROLL LANDS WHERE THE PLACE ENDS UP, NOT WHERE IT WAS (re-walk 3 N-2). The panels above
 * the place (the pack row, the upload form, pending previews) fill in after their data loads, so
 * one scroll made on arrival was pushed down by them: the card sat at 848–927 in an 890 px window
 * and the mark was never seen. While the place or anything above it changes size (a
 * ResizeObserver on its ancestors), it is aligned again; once nothing has moved for `settleMs`
 * (or after `maxMs` at most) it is marked `data-arrived`. A wheel, touch or key from the person
 * stops the re-aligning at once: their scroll wins. Returns a function that stops it early.
 */
export function arriveAt(el: HTMLElement, { markMs = 4000, settleMs = 400, maxMs = 6000 }: ArriveOptions = {}): () => void {
  const align = (behavior: ScrollBehavior) => {
    try { el.scrollIntoView?.({ block: "center", behavior }); } catch { /* old engines */ }
  };
  align("smooth");
  const control = el.querySelector<HTMLElement>("button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href]");
  try { control?.focus({ preventScroll: true }); } catch { /* focus is a courtesy */ }

  let done = false;
  let settle = 0;
  let cap = 0;
  let frame = 0;
  let observer: ResizeObserver | null = null;
  const userMoved = () => finish();
  const events = ["wheel", "touchstart", "keydown", "pointerdown"] as const;
  function finish() {
    if (done) return;
    done = true;
    observer?.disconnect();
    window.clearTimeout(settle);
    window.clearTimeout(cap);
    if (frame) window.cancelAnimationFrame?.(frame);
    for (const name of events) window.removeEventListener(name, userMoved, true);
    if (!el.isConnected) return;
    el.setAttribute(ARRIVED_ATTR, "true");
    window.setTimeout(() => el.removeAttribute(ARRIVED_ATTR), markMs);
  }
  const quiet = () => { window.clearTimeout(settle); settle = window.setTimeout(finish, settleMs); };

  if (typeof ResizeObserver === "undefined") { finish(); return finish; }
  let first = true;
  observer = new ResizeObserver(() => {
    // The first callback reports the sizes as they are now: nothing has moved yet.
    if (first) { first = false; quiet(); return; }
    if (done) return;
    if (!el.isConnected) { finish(); return; }
    if (typeof window.requestAnimationFrame === "function") {
      if (!frame) frame = window.requestAnimationFrame(() => { frame = 0; if (!done) align("auto"); });
    } else {
      align("auto");
    }
    quiet();
  });
  for (const node of sizeWatched(el)) observer.observe(node);
  for (const name of events) window.addEventListener(name, userMoved, { capture: true, passive: true });
  quiet();
  cap = window.setTimeout(finish, maxMs);
  return finish;
}

/** How long an arrival stays with its place if the place is drawn again (N-2). */
export const STAY_MS = 12_000;

export function useArrivalFocus(param: string, box: RefObject<HTMLElement | null>,
                                { timeoutMs = 15000, ...arrive }: { timeoutMs?: number } & ArriveOptions = {}): void {
  const { markMs, settleMs, maxMs } = arrive;
  useEffect(() => {
    // NOT A POLL: the page is watched for the place to appear (a MutationObserver), for a few
    // seconds after the URL asks for it, and no longer.
    let watcher: MutationObserver | null = null;
    let deadline = 0;
    let arriving: (() => void) | null = null;
    const stop = () => { watcher?.disconnect(); watcher = null; window.clearTimeout(deadline); };
    const seek = () => {
      stop();
      const key = wantedPlace(param);
      const root = box.current;
      if (!key || !root) return;
      const look = () => {
        const el = root.querySelector<HTMLElement>(`[${FOCUS_KEY_ATTR}="${key}"]`);
        if (!el || !isShown(el)) return false;
        stop();
        dropParam(param);
        arriving?.();
        arriving = arriveAt(el, { markMs, settleMs, maxMs });
        stayWith(key, el);
        return true;
      };
      if (look() || typeof MutationObserver === "undefined") return;
      watcher = new MutationObserver(() => { look(); });
      // The whole document, not only the page: the area that reveals it is above the page
      // (`main.bx-content[data-active]`), and the place itself may render late inside it.
      watcher.observe(document.body ?? root, {
        childList: true, subtree: true, attributes: true,
        attributeFilter: ["data-active", "class", "style", "hidden"],
      });
      deadline = window.setTimeout(stop, timeoutMs);
    };
    // THE ARRIVAL STAYS WITH ITS PLACE FOR A WHILE (UI re-walk 4, N-2): the card was landed on,
    // then about 5 s later its list re-rendered under a late read, the place was drawn again as a
    // NEW element lower down and the page fell back to the top — the person saw it jump away.
    // For STAY_MS after arriving, a re-drawn place is arrived at again; a wheel, touch or key
    // from the person ends that at once (their scroll wins).
    let staying: MutationObserver | null = null;
    let stayUntil = 0;
    const leave = () => {
      staying?.disconnect(); staying = null; window.clearTimeout(stayUntil);
      for (const name of ["wheel", "touchstart", "keydown", "pointerdown"] as const) window.removeEventListener(name, leave, true);
    };
    const stayWith = (key: string, first: HTMLElement) => {
      leave();
      const root = box.current;
      if (!root || typeof MutationObserver === "undefined") return;
      let current = first;
      staying = new MutationObserver(() => {
        if (current.isConnected) return;
        const again = root.querySelector<HTMLElement>(`[${FOCUS_KEY_ATTR}="${key}"]`);
        if (!again || again === current || !isShown(again)) return;
        current = again;
        arriving?.();
        arriving = arriveAt(again, { markMs, settleMs, maxMs });
      });
      staying.observe(document.body ?? root, { childList: true, subtree: true });
      stayUntil = window.setTimeout(leave, STAY_MS);
      // A scrollbar drag or a click is the person's too (#507 review).
      for (const name of ["wheel", "touchstart", "keydown", "pointerdown"] as const) {
        window.addEventListener(name, leave, { capture: true, passive: true });
      }
    };
    // A followed link reveals its area and tab on the same popstate: look once they are drawn.
    let later = 0;
    const onPop = () => { window.clearTimeout(later); later = window.setTimeout(seek, 60); };
    seek();
    window.addEventListener("popstate", onPop);
    return () => { stop(); leave(); arriving?.(); window.clearTimeout(later); window.removeEventListener("popstate", onPop); };
  }, [param, box, timeoutMs, markMs, settleMs, maxMs]);
}
