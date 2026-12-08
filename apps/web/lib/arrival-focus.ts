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
 */
import { useEffect, type RefObject } from "react";

/** Knowledge Graph's place parameter. */
export const KG_FOCUS = "kg_focus";
/** The attribute a page marks a place with; the URL parameter's value names it. */
export const FOCUS_KEY_ATTR = "data-focus-key";
/** Set on the place once arrived at, for the page to show it; cleared after `markMs`. */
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
    window.history.replaceState(window.history.state, "", url.toString());
  } catch { /* not a browser */ }
}

/** Scroll the place into view, mark it, and give its first enabled control the keyboard. */
export function arriveAt(el: HTMLElement, markMs = 4000): void {
  try { el.scrollIntoView?.({ block: "center", behavior: "smooth" }); } catch { /* old engines */ }
  el.setAttribute(ARRIVED_ATTR, "true");
  const control = el.querySelector<HTMLElement>("button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href]");
  try { control?.focus({ preventScroll: true }); } catch { /* focus is a courtesy */ }
  window.setTimeout(() => el.removeAttribute(ARRIVED_ATTR), markMs);
}

export function useArrivalFocus(param: string, box: RefObject<HTMLElement | null>,
                                { timeoutMs = 8000 }: { timeoutMs?: number } = {}): void {
  useEffect(() => {
    // NOT A POLL: the page is watched for the place to appear (a MutationObserver), for a few
    // seconds after the URL asks for it, and no longer.
    let watcher: MutationObserver | null = null;
    let deadline = 0;
    const stop = () => { watcher?.disconnect(); watcher = null; window.clearTimeout(deadline); };
    const seek = () => {
      stop();
      const key = wantedPlace(param);
      const root = box.current;
      if (!key || !root) return;
      const look = () => {
        const el = root.querySelector<HTMLElement>(`[${FOCUS_KEY_ATTR}="${key}"]`);
        if (!el) return false;
        stop();
        dropParam(param);
        arriveAt(el);
        return true;
      };
      if (look() || typeof MutationObserver === "undefined") return;
      watcher = new MutationObserver(() => { look(); });
      watcher.observe(root, { childList: true, subtree: true });
      deadline = window.setTimeout(stop, timeoutMs);
    };
    // A followed link reveals its area and tab on the same popstate: look once they are drawn.
    let later = 0;
    const onPop = () => { window.clearTimeout(later); later = window.setTimeout(seek, 60); };
    seek();
    window.addEventListener("popstate", onPop);
    return () => { stop(); window.clearTimeout(later); window.removeEventListener("popstate", onPop); };
  }, [param, box, timeoutMs]);
}
