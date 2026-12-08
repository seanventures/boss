"use client";

/**
 * A ROW THAT SCROLLS SIDEWAYS SAYS SO (re-walk 2, R-15 / P-10 / M-11): a strip cut at the card's
 * edge with nothing to say there is more read as the whole thing ("Deplo…", the Runs step lane's
 * last chip). Any horizontally scrolling box marks which of its ends hide content —
 * `data-cue="start" | "end" | "start end"` — and the CSS fades those ends (px.css `[data-cue]`).
 * Measured on scroll, on resize and after fonts; nothing is marked when everything fits.
 */
import { useCallback, useLayoutEffect, useRef } from "react";

const useIsoLayoutEffect = typeof window === "undefined" ? () => undefined : useLayoutEffect;

/** Which ends of a box hide content, from its scroll numbers (1 px slack for sub-pixel widths). */
export function scrollCue(scrollLeft: number, clientWidth: number, scrollWidth: number): "" | "start" | "end" | "start end" {
  if (scrollWidth - clientWidth <= 1) return "";
  const start = scrollLeft > 1;
  const end = scrollLeft + clientWidth < scrollWidth - 1;
  return start && end ? "start end" : start ? "start" : end ? "end" : "";
}

/** Set (or clear) `data-cue` on `el` from where it is scrolled now. */
export function markScrollCue(el: HTMLElement): void {
  const cue = scrollCue(el.scrollLeft, el.clientWidth, el.scrollWidth);
  if (cue) el.setAttribute("data-cue", cue); else el.removeAttribute("data-cue");
}

/** Keep `box`'s `data-cue` current; returns the cleanup. */
export function watchScrollCue(box: HTMLElement): () => void {
  const mark = () => markScrollCue(box);
  mark();
  box.addEventListener("scroll", mark, { passive: true });
  const frame = window.requestAnimationFrame?.(mark);
  try { void (document as unknown as { fonts?: { ready: Promise<unknown> } }).fonts?.ready.then(mark); } catch { /* no font API */ }
  const RO = (window as unknown as { ResizeObserver?: typeof ResizeObserver }).ResizeObserver;
  const ro = RO ? new RO(mark) : null;
  ro?.observe(box);
  if (box.firstElementChild) ro?.observe(box.firstElementChild);
  return () => { box.removeEventListener("scroll", mark); ro?.disconnect(); if (frame) window.cancelAnimationFrame?.(frame); };
}

/** A ref for a sideways-scrolling box that keeps its `data-cue` current. */
export function useScrollCue<T extends HTMLElement>(deps: unknown[] = []) {
  const ref = useRef<T | null>(null);
  useIsoLayoutEffect(() => {
    const box = ref.current;
    return box ? watchScrollCue(box) : undefined;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  return ref;
}

/** The same as a callback ref (for a box that mounts and unmounts with the page's state). */
export function useScrollCueRef<T extends HTMLElement>(): (el: T | null) => void {
  const stop = useRef<(() => void) | null>(null);
  return useCallback((el: T | null) => {
    stop.current?.();
    stop.current = el ? watchScrollCue(el) : null;
  }, []);
}
