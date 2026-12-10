"use client";

/**
 * AN AREA THE SESSION KEEPS IS NOT RENDERED AGAIN BY EVERY MOVE (1.4.1-pre).
 *
 * page.tsx wraps each area's block in <KeptArea>. When the area is the one asked for (or a
 * client-fed one) the server renders it and the children arrive: they are shown and kept here, per
 * project. When the area is only KEPT, the server reads nothing for it and sends no children: this
 * shows what it holds for that block — the same element at the same place, so React keeps every
 * panel's state and nothing mounts again. A kept area it holds nothing for (another document, the
 * other project) shows nothing, and the shell treats it as not on the page (`keptHolds`), so
 * opening it asks the server for it in full.
 *
 * What it shows was rendered when the area was last asked for; the shell asks the server again
 * when a kept server-fed area is revealed after KEPT_FRESH_MS (ConsoleShell).
 */
import type { ReactNode } from "react";

/** A kept server-fed area revealed after this long is rendered again, in the background. */
export const KEPT_FRESH_MS = 30_000;

type Held = { node: ReactNode; at: number };
const held = new Map<string, Held>();
const key = (scope: string, area: string, part: number) => `${scope}|${area}|${part}`;

export function KeptArea({ area, part, kept, scope, children }: {
  area: string; part: number; kept: boolean; scope: string; children?: ReactNode;
}) {
  const k = key(scope, area, part);
  if (children !== null && children !== undefined && children !== false) {
    held.set(k, { node: children, at: Date.now() });
    return <>{children}</>;
  }
  if (!kept) { held.delete(k); return null; }
  const h = held.get(k);
  return h ? <>{h.node}</> : null;
}

/** Whether this document holds anything for a kept area in `scope` (the project). */
export function keptHolds(scope: string, area: string): boolean {
  const prefix = `${scope}|${area}|`;
  for (const k of held.keys()) if (k.startsWith(prefix)) return true;
  return false;
}

/** How long ago the area was last rendered in full here (ms); Infinity when never. */
export function keptAge(scope: string, area: string, now = Date.now()): number {
  const prefix = `${scope}|${area}|`;
  let newest = -Infinity;
  for (const [k, h] of held) if (k.startsWith(prefix)) newest = Math.max(newest, h.at);
  return newest === -Infinity ? Infinity : now - newest;
}

/** Another project: nothing held for the last one stays (its panels must never show here). */
export function forgetKeptExcept(scope: string): void {
  for (const k of [...held.keys()]) if (!k.startsWith(`${scope}|`)) held.delete(k);
}

/** Tests. */
export function resetKeptForTests(): void { held.clear(); }
