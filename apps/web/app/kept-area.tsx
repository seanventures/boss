"use client";

/**
 * AN AREA THE SESSION KEEPS IS NOT RENDERED AGAIN BY EVERY MOVE (1.4.1-pre).
 *
 * page.tsx wraps each area's block in <KeptArea>. When the area is the one asked for (or a
 * client-fed one) the server renders it and the children arrive: they are shown and, once
 * committed, held here. When the area is only KEPT, the server reads nothing for it and sends no
 * children: this shows what it holds for that block — the same element at the same place, so
 * React keeps every panel's state and nothing mounts again. A kept area it holds nothing for shows
 * nothing, and the shell treats it as not on the page (`keptHolds`), so opening it asks the server
 * for it in full, under the area's loading state.
 *
 * WHAT IS HELD IS ONLY EVER SHOWN TO WHOM IT WAS DRAWN FOR, AS IT WAS (#519 review):
 *   * the key is the page's `scope`: the project, the signed-in person and their org permission
 *     epoch (page.tsx keptScope). Another person, another role, another project draws nothing held,
 *     and everything held for another scope is dropped (ConsoleShell, forgetKeptExcept);
 *   * a sign-out or a change of person (lib/px-cache.ts onPxDropped) drops everything;
 *   * a change (a write that succeeded, `boss:changed`: lib/px-cache.ts onPxChanged) drops every
 *     held block of a HIDDEN area whose server render reads (SERVER_FED_AREAS): its next reveal is
 *     a full render, never the pre-change block shown as current (#505's rule). The area ON
 *     SCREEN is never dropped (that blanked it and lost what was typed): its block stays mounted,
 *     marked stale, until the change's own refresh replaces it in place.
 *
 * What is held was rendered when the area was last asked for; the shell asks the server again when
 * a kept server-fed area is revealed after KEPT_FRESH_MS (ConsoleShell).
 */
import { useLayoutEffect, useSyncExternalStore, type ReactNode } from "react";

import { SERVER_FED_AREAS } from "../lib/area-loading";
import { onPxChanged, onPxDropped } from "../lib/px-cache";

/** A kept server-fed area revealed after this long is rendered again, in the background. */
export const KEPT_FRESH_MS = 30_000;

type Held = { node: ReactNode; at: number };
const held = new Map<string, Held>();
const key = (scope: string, area: string, part: number) => `${scope}|${area}|${part}`;
const areaOf = (k: string) => k.split("|")[1];
/** A monotonic clock (only ages are compared; never drawn, so nothing to hydrate). */
const stamp = (): number => (typeof performance !== "undefined" ? performance.now() : 0);

// What is held changed in a way the page must redraw (blocks dropped): the shell and every
// placeholder read this version, so a dropped block disappears at once, never shown as current.
let version = 0;
const watchers = new Set<() => void>();
function bump(): void { version += 1; for (const w of [...watchers]) w(); }
export function subscribeKept(fn: () => void): () => void { watchers.add(fn); return () => { watchers.delete(fn); }; }
export function keptVersion(): number { return version; }

/** The area on screen (ConsoleShell). Its held block is never dropped by a change: the change's
 *  own refresh (the URL names this area, so the server draws it in full) replaces it in place —
 *  the same element at the same place, so what was typed, an open drawer and the scroll stay. */
let onScreen: string | null = null;
export function setKeptOnScreen(area: string | null): void {
  const left = onScreen;
  onScreen = area;
  if (!left || left === area) return;
  // Left before the change's refresh replaced it: a stale block is dropped like any hidden one.
  let n = 0;
  for (const [k, h] of [...held]) if (areaOf(k) === left && h.at === -Infinity) { held.delete(k); n += 1; }
  if (n) bump();
}

let listening = false;
function listen(): void {
  if (listening || typeof window === "undefined") return;
  listening = true;
  onPxDropped(() => { if (held.size) { held.clear(); bump(); } });
  onPxChanged(() => {
    let n = 0;
    for (const [k, h] of [...held]) {
      if (!SERVER_FED_AREAS.includes(areaOf(k))) continue;
      // On screen: kept mounted, marked stale (a later reveal redraws it); never blanked.
      if (areaOf(k) === onScreen) { h.at = -Infinity; continue; }
      held.delete(k);
      n += 1;
    }
    if (n) bump();
  });
}
listen();

export function KeptArea({ area, part, kept, scope, children }: {
  area: string; part: number; kept: boolean; scope: string; children?: ReactNode;
}) {
  useSyncExternalStore(subscribeKept, keptVersion, keptVersion);
  const k = key(scope, area, part);
  const drawn = children !== null && children !== undefined && children !== false;
  // Held once COMMITTED, never during a render React may throw away.
  useLayoutEffect(() => {
    if (drawn) held.set(k, { node: children, at: stamp() });
    else if (!kept) held.delete(k);
  }, [k, drawn, kept, children]);
  if (drawn) return <>{children}</>;
  if (!kept) return null;
  const h = held.get(k);
  return h ? <>{h.node}</> : null;
}

/** Whether this document holds anything for a kept area in `scope`. */
export function keptHolds(scope: string, area: string): boolean {
  const prefix = `${scope}|${area}|`;
  for (const k of held.keys()) if (k.startsWith(prefix)) return true;
  return false;
}

/** How long ago the area was last rendered in full here (ms); Infinity when never. */
export function keptAge(scope: string, area: string, now = stamp()): number {
  const prefix = `${scope}|${area}|`;
  let newest = -Infinity;
  for (const [k, h] of held) if (k.startsWith(prefix)) newest = Math.max(newest, h.at);
  return newest === -Infinity ? Infinity : now - newest;
}

/** Another scope (project, person, role): nothing held for the last one stays. */
export function forgetKeptExcept(scope: string): void {
  let n = 0;
  for (const k of [...held.keys()]) if (!k.startsWith(`${scope}|`)) { held.delete(k); n += 1; }
  if (n) bump();
}

/** Tests. */
export function resetKeptForTests(): void { held.clear(); version = 0; }
