/**
 * LAZY BELOW THE FOLD (console perf audit 2027-01-01): a panel under the fold reads nothing until
 * it is about to scroll into view. On the Command Center the Build box fills the first screen,
 * so the KG lifecycle card's GET /v1/knowledge/setup (3-44 s on the laptop install) ran for a
 * panel nobody could see yet.
 *
 * `useInView(ref)` is false until the element comes within `margin` of the viewport, then true
 * for good (a panel that loaded stays loaded). Where it cannot be told, the panel counts as in
 * view, never a panel that cannot load: no IntersectionObserver, or an element with no layout at
 * all (a zero box: a DOM without layout, such as the tests'; the marker a panel observes has a
 * height, so a laid-out page never has one).
 */
import { useEffect, useState, type RefObject } from "react";

function unlaidOut(el: Element): boolean {
  const r = el.getBoundingClientRect();
  return r.width === 0 && r.height === 0 && r.top === 0 && r.left === 0;
}

export function useInView(ref: RefObject<Element | null>, margin = "200px"): boolean {
  const [seen, setSeen] = useState(false);
  useEffect(() => {
    if (seen) return undefined;
    const el = ref.current;
    if (!el || typeof IntersectionObserver === "undefined" || unlaidOut(el)) { setSeen(true); return undefined; }
    const io = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) { setSeen(true); io.disconnect(); }
    }, { rootMargin: margin });
    io.observe(el);
    return () => io.disconnect();
  }, [ref, margin, seen]);
  return seen;
}
