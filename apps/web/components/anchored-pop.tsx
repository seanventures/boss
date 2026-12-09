"use client";
/**
 * A POP-OVER NO CONTAINER CAN CLIP (re-walk 4, R4-1: Repo › Compare's branch picker opened
 * inside a toolbar with `overflow: hidden`, so only its search box showed, clicks on the rows
 * hit the page behind them and you could not pick a branch).
 *
 * The pop-over is portalled onto <body> and placed `position: fixed` from its anchor's rect, so
 * no ancestor's overflow, transform or stacking context can cut it or paint over it:
 *
 *   1. below the anchor when it fits, above when there is more room there; never past the
 *      window (a 16 px gutter), its height capped to the room it has and its content scrolling;
 *   2. it follows the anchor on scroll and resize;
 *   3. a mousedown outside both the anchor and the pop-over closes it; Esc closes it (and only
 *      it, never the sheet under it) and puts focus back on the anchor's button;
 *   4. THE KEYBOARD PICKS: ↓/↑ move between the rows marked `data-pop-item` (from a search box,
 *      ↓ goes to the first row; ↑ on the first row goes back to the box), Home/End jump, and
 *      Enter picks the focused row — or, typing in the box, the first row that matches.
 *
 * `placePop` is pure so the placement rule is tested without a layout engine.
 */
import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

/** The page's side gutter: a pop-over never comes closer to the window's edge. */
export const POP_EDGE = 16;
/** The space between the anchor and the pop-over. */
export const POP_GAP = 6;
/** Below this much room underneath, a pop-over opens above when there is more room there. */
const MIN_ROOM = 240;

export type PopRect = { top: number; left: number; right: number; bottom: number; width: number; height: number };
export type PopPlace = { top: number; left: number; maxHeight: number; up: boolean };

/** Where a pop-over of `size` goes for an anchor at `a` in a `vw` × `vh` window. */
export function placePop(a: PopRect, size: { width: number; height: number }, vw: number, vh: number,
                         align: "start" | "end" = "start"): PopPlace {
  const below = vh - a.bottom - POP_GAP - POP_EDGE;
  const above = a.top - POP_GAP - POP_EDGE;
  const up = below < Math.min(size.height, MIN_ROOM) && above > below;
  const maxHeight = Math.max(120, Math.floor(up ? above : below));
  const h = Math.min(size.height, maxHeight);
  const top = up ? a.top - POP_GAP - h : a.bottom + POP_GAP;
  const w = Math.min(size.width, vw - 2 * POP_EDGE);
  const want = align === "end" ? a.right - w : a.left;
  const left = Math.max(POP_EDGE, Math.min(want, vw - POP_EDGE - w));
  return { top: Math.round(top), left: Math.round(left), maxHeight, up };
}

function rectOf(el: Element): PopRect {
  const r = el.getBoundingClientRect();
  return { top: r.top, left: r.left, right: r.right, bottom: r.bottom, width: r.width, height: r.height };
}

/** The rows ↓/↑ move between. */
const ITEM = "[data-pop-item]:not([disabled])";

export function AnchoredPop({ anchor, onClose, align = "start", className, children, ...rest }: {
  /** The element the pop-over hangs from (the picker's wrapper; its first button gets focus back on Esc). */
  anchor: React.RefObject<HTMLElement | null>;
  onClose: () => void;
  align?: "start" | "end";
  className?: string;
  children: React.ReactNode;
} & Omit<React.HTMLAttributes<HTMLDivElement>, "children" | "className" | "style">) {
  const pop = useRef<HTMLDivElement>(null);
  const [at, setAt] = useState<PopPlace | null>(null);
  const close = useRef(onClose);
  close.current = onClose;

  const place = useCallback(() => {
    const a = anchor.current;
    const p = pop.current;
    if (!a || !p) return;
    const doc = document.documentElement;
    const vw = doc.clientWidth || window.innerWidth;
    const vh = window.innerHeight;
    // Its natural size: measured without the cap a previous placement set.
    const cap = p.style.maxHeight;
    p.style.maxHeight = "";
    const size = { width: p.offsetWidth || p.getBoundingClientRect().width, height: p.scrollHeight || p.getBoundingClientRect().height };
    p.style.maxHeight = cap;
    const next = placePop(rectOf(a), size, vw, vh, align);
    setAt((prev) => (prev && prev.top === next.top && prev.left === next.left && prev.maxHeight === next.maxHeight ? prev : next));
  }, [anchor, align]);

  useLayoutEffect(() => {
    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    const ro = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => place());
    if (ro && pop.current) ro.observe(pop.current);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
      ro?.disconnect();
    };
  }, [place]);

  useEffect(() => {
    const off = (e: MouseEvent) => {
      const t = e.target as Node;
      if (anchor.current?.contains(t) || pop.current?.contains(t)) return;
      close.current();
    };
    // Esc closes ONLY the pop-over: caught on the window's capture phase and stopped there, so the
    // sheet or dialog it opened from (whose own Esc listens later) stays open.
    const esc = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      close.current();
      anchor.current?.querySelector<HTMLElement>("button")?.focus();
    };
    document.addEventListener("mousedown", off);
    window.addEventListener("keydown", esc, true);
    return () => { document.removeEventListener("mousedown", off); window.removeEventListener("keydown", esc, true); };
  }, [anchor]);

  const onKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    const p = pop.current;
    if (!p) return;
    const items = [...p.querySelectorAll<HTMLElement>(ITEM)];
    const now = document.activeElement as HTMLElement | null;
    const i = now ? items.indexOf(now) : -1;
    const box = p.querySelector<HTMLInputElement>("input");
    const inBox = !!now && now === box;
    if (e.key === "ArrowDown") {
      if (!items.length) return;
      e.preventDefault();
      (items[i + 1] ?? (i < 0 ? items[0] : items[i]))?.focus();
    } else if (e.key === "ArrowUp") {
      if (!items.length) return;
      e.preventDefault();
      if (i > 0) items[i - 1].focus();
      else if (i === 0 && box) box.focus();
      else if (i < 0) items[items.length - 1].focus();
    } else if ((e.key === "Home" || e.key === "End") && i >= 0) {
      e.preventDefault();
      (e.key === "Home" ? items[0] : items[items.length - 1]).focus();
    } else if (e.key === "Enter") {
      const pick = i >= 0 ? items[i] : inBox ? items[0] : null;
      if (!pick) return;
      e.preventDefault();
      pick.click();
    }
  };

  if (typeof document === "undefined") return null;
  return createPortal(
    <div {...rest} ref={pop} className={`ap-pop${className ? ` ${className}` : ""}`} data-anchored-pop="" data-up={at?.up ? "" : undefined}
         onKeyDown={onKeyDown}
         style={{
           position: "fixed", top: at?.top ?? 0, left: at?.left ?? 0, right: "auto", bottom: "auto",
           maxHeight: at ? at.maxHeight : undefined, overflowY: "auto",
           // Measured first, then shown: never a frame in the wrong place.
           visibility: at ? undefined : "hidden",
         }}>
      {children}
    </div>,
    document.body);
}
