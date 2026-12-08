"use client";

/**
 * A DISCLOSURE OPENS WHERE THE PERSON CAN SEE IT (re-walk 3, Q-3).
 *
 * The start card's "Agents picked … · Change" sits at the bottom of the card, but at wide sizes the
 * panel it opens is drawn in the modal's right column — which had scrolled ~900 px above the
 * viewport. aria-expanded turned true and nothing visible happened. Any control that opens a
 * region somewhere other than right under itself calls `useOpenInView`: once open (after layout),
 * the region is scrolled into view — only as far as needed — and takes the keyboard focus, so a
 * screen reader lands on it too.
 */
import { useEffect, type RefObject } from "react";

/** Scroll `el` into view (the least movement) and focus it without a second jump. */
export function revealInView(el: HTMLElement | null): void {
  if (!el) return;
  let smooth = true;
  try { smooth = !window.matchMedia?.("(prefers-reduced-motion: reduce)").matches; } catch { /* no media queries */ }
  try { el.scrollIntoView?.({ block: "nearest", inline: "nearest", behavior: smooth ? "smooth" : "auto" }); } catch { /* old engines */ }
  try { el.focus?.({ preventScroll: true }); } catch { /* focus is a courtesy */ }
}

export function useOpenInView(open: boolean, region: RefObject<HTMLElement | null>): void {
  useEffect(() => {
    if (!open) return undefined;
    // After layout: a portal into another column is placed on this commit, measured on the next frame.
    const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame : (f: FrameRequestCallback) => setTimeout(() => f(0), 0) as unknown as number;
    const cancel = typeof cancelAnimationFrame === "function" ? cancelAnimationFrame : (id: number) => clearTimeout(id);
    const id = raf(() => revealInView(region.current));
    return () => cancel(id);
  }, [open, region]);
}
