/**
 * A SOFT MOVE ALWAYS LANDS (release measurement, 2026-12-10).
 *
 * 3 of 30 rail moves never landed: "Loading Command Center…" for over a minute, and a second
 * click sent an RSC request for the CURRENT URL (`area=delivery_workflows`), not the one asked
 * for, while the network was free. The cause, in Next's app router (16.4,
 * client/components/app-router-instance.js): it patches `history.pushState`/`replaceState`, and
 * a write from outside the router becomes a RESTORE of that URL, and "navigations (including
 * back/forward) take priority over any pending actions": the restore marks the pending
 * navigation DISCARDED. Its answer is never applied. The areas still on screen write the URL as
 * they read it (a tab synced to `?tab=`, a one-shot param consumed, a filter), so one write while
 * the move was in flight threw the move away; the router stayed on the old URL, and the shell's
 * next refresh asked for that one.
 *
 * Two layers, both here and in app/ConsoleShell.tsx:
 *
 *   1. While a soft move is in flight and the router has not yet committed the asked URL, a
 *      write to the address bar from the page (anything but the router's own, or the shell's,
 *      `asShell`) is dropped: it belongs to the area being left, and reaching the router it would
 *      discard the move. `heldWrites()` counts them. From the moment the router commits the
 *      asked URL the guard stands down, in that same commit, so the arriving area's mount-time
 *      writes (a one-shot `compose=add` consumed, its tab set) go through.
 *   2. The shell's watchdog (`softMoveStep`): a server answer for ANOTHER URL landing while the
 *      move is pending (it was discarded) pushes the asked-for URL again, at most
 *      SOFT_MAX_REPUSH times; checked as each render lands and again at SOFT_REPUSH_MS. No
 *      landing after SOFT_RELOAD_MS loads the asked-for URL as a page, once — one page load is
 *      better than a stuck screen (never with a draft on screen: that keeps Try again / Open as
 *      a page).
 */

/** The watchdog looks again after this (an answer for another URL that landed unnoticed). */
export const SOFT_REPUSH_MS = 15_000;
/** Load the asked URL as a page, once, when nothing has landed after this. */
export const SOFT_RELOAD_MS = 45_000;
/** While a move waits, the watchdog looks this often (did its request end without an answer?). */
export const SOFT_CHECK_EVERY_MS = 5_000;
/** Re-pushes for one move (wrong URL committed, or the watchdog). */
export const SOFT_MAX_REPUSH = 2;

type HistoryWrite = (data: unknown, unused: string, url?: string | URL | null) => void;
type Marked = HistoryWrite & { __bossSoftMove?: true };

let asked: string | null = null;
let shellDepth = 0;
let held = 0;

/** The router's own writes carry its markers in the state; they always pass. */
function routersOwn(data: unknown): boolean {
  if (!data || typeof data !== "object") return false;
  const d = data as Record<string, unknown>;
  return d.__NA === true || d._N === true || "__PRIVATE_NEXTJS_INTERNALS_TREE" in d;
}

/** Has the router committed the move to `pending`? Its pathname, area and project are on the URL
 *  (the area may still tidy the rest). The one test the shell (softNavigationLanded) and the
 *  guard use. */
export function moveLanded(pending: string, pathname: string, query: string): boolean {
  const [path, rest = ""] = pending.split("#")[0].split("?");
  if ((path || "/") !== pathname) return false;
  const want = new URLSearchParams(rest);
  const now = new URLSearchParams(query);
  return ["area", "project_id"].every((k) => (want.get(k) ?? "") === (now.get(k) ?? ""));
}

/** Whether a page's write is held back now. Once the router has put the asked URL on the address
 *  bar, the move has landed: the guard stands down at once, in the same commit, so the new
 *  area's first writes (its mount effects run before the shell's landing effect) go through. */
function holding(): boolean {
  if (asked === null || shellDepth > 0) return false;
  try {
    if (moveLanded(asked, window.location.pathname, window.location.search)) {
      asked = null;
      return false;
    }
  } catch { /* no location: hold */ }
  return true;
}

function guard(method: "pushState" | "replaceState"): void {
  const h = window.history;
  const current = h[method] as Marked;
  if (current.__bossSoftMove) return;
  const wrapped: Marked = Object.assign(function (this: History, data: unknown, unused: string, url?: string | URL | null) {
    if (!routersOwn(data) && holding()) {
      // DROPPED, NOT QUEUED (a deliberate choice). Before the router has the asked URL, the only
      // areas mounted are the ones being LEFT: their writes (a tab synced, a filter, a one-shot
      // consumed) describe a page the person is leaving, and replayed after the landing they
      // would put the old area's params onto the new one's URL. The new area's own writes come
      // after the router commits its URL, and pass (holding() is false from that moment).
      held += 1;
      return undefined;
    }
    return current.call(h, data, unused, url);
  }, { __bossSoftMove: true as const });
  h[method] = wrapped as History["pushState"];
}

/** Outermost, every time a move starts: Next patches history after the shell mounts (its effect
 *  runs after ours), and anything that wraps it later is wrapped again here. */
function guardHistory(): void {
  if (typeof window === "undefined" || !window.history) return;
  try { guard("pushState"); guard("replaceState"); } catch { /* history not writable */ }
}

/** The move in flight (`href`), or none (`null`). */
export function setSoftMove(href: string | null): void {
  asked = href;
  if (href !== null) guardHistory();
}

export function softMoveInFlight(): string | null {
  return asked;
}

/** The shell's own address-bar writes pass while a move is in flight. */
export function asShell<T>(fn: () => T): T {
  shellDepth += 1;
  try { return fn(); } finally { shellDepth -= 1; }
}

/** Page writes held back while moves were in flight (diagnostics, tests). */
export function heldWrites(): number {
  return held;
}

export type SoftMoveState = {
  /** Server renders that landed since the move was (last) pushed, while it had not landed: each
   *  is an answer for ANOTHER URL (the move was discarded or superseded). */
  wrongRenders: number;
  /** The router's request for the asked URL is still on its way (lib/px-cache.ts rscPending):
   *  the server is SLOW, not gone. */
  answering: boolean;
  /** Since the move was first asked. */
  elapsedMs: number;
  repushes: number;
  reloaded: boolean;
  /** Something typed on screen since the document loaded. */
  typed: boolean;
};

/**
 * What the watchdog does now (#519 measured: both page loads fired at 20 s with no re-push, while
 * the API was stalled and a page load waited on the same API):
 *
 *   * WHILE THE SERVER IS ANSWERING (the router's request for the asked URL is in flight), nothing:
 *     a re-push would throw that request away and start again behind the stall, and a page load
 *     waits on the same API. The bar says "Still working…" with Try again from SOFT_SLOW_MS.
 *   * NOTHING ON ITS WAY — the move was dropped (an answer for another URL landed, or no request
 *     is out after SOFT_REPUSH_MS): push the asked URL again, at most SOFT_MAX_REPUSH times.
 *   * STILL NOTHING ON ITS WAY after a re-push and SOFT_RELOAD_MS: the server clearly failed
 *     this move; one page load of the asked URL, never with a draft on screen.
 */
export function softMoveStep(s: SoftMoveState): "wait" | "repush" | "reload" {
  if (s.answering) return "wait";
  if (s.repushes < SOFT_MAX_REPUSH && (s.wrongRenders > 0 || (s.elapsedMs >= SOFT_REPUSH_MS && s.repushes === 0))) {
    return "repush";
  }
  if (s.elapsedMs >= SOFT_RELOAD_MS && s.repushes > 0 && !s.reloaded && !s.typed) return "reload";
  return "wait";
}

/** Tests: forget the move and the count. */
export function resetSoftMoveForTests(): void {
  asked = null;
  shellDepth = 0;
  held = 0;
}
