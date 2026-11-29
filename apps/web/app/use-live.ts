"use client";

/**
 * The console's live data (BOSSAPP-1510): subscribe to the one live connection
 * (lib/live-stream.ts) and apply what it pushes, instead of asking on a timer.
 *
 *   useLive(interest)          rows as they arrive (`onRow`), `onReady` when subscribed and
 *                              caught up; returns whether the stream is up
 *   useLiveRefetch(load, ...)  for a view whose answer is computed on the server (a build's
 *                              cockpit, a runs list, a meeting): read it again when a row it
 *                              shows arrives (coalesced), on `ready`, and — ONLY while the
 *                              stream is down — every LIVE_FALLBACK_MS
 *
 * Polling is the fallback, not the mechanism: with the stream up nothing here runs on a timer.
 * tests/polling-sites-only-go-down.test.ts counts every timer-driven read in the console so the
 * number can only fall.
 */
import { useEffect, useRef, useState } from "react";

import { LIVE_FALLBACK_MS, liveHub, type LiveRow, type LiveSource } from "../lib/live-stream";

export type UseLiveOptions = {
  sources: readonly LiveSource[];
  runIds?: readonly (string | null | undefined)[];
  match?: (row: LiveRow) => boolean;
  onRow?: (row: LiveRow) => void;
  onReady?: (why: "ready" | "resync") => void;
  /** False: not subscribed (nothing on screen needs it). */
  enabled?: boolean;
};

export function useLive(options: UseLiveOptions): boolean {
  const opts = useRef(options);
  opts.current = options;
  const [up, setUp] = useState(false);
  const enabled = options.enabled !== false;
  const key = `${options.sources.join(",")}|${(options.runIds ?? []).filter(Boolean).join(",")}`;
  useEffect(() => {
    if (!enabled) { setUp(false); return undefined; }
    const [sources, runs] = key.split("|");
    const hub = liveHub();
    const off = hub.subscribe({
      sources: sources.split(",").filter(Boolean) as LiveSource[],
      runIds: runs ? runs.split(",") : undefined,
      match: (row) => (opts.current.match ? opts.current.match(row) : true),
      onRow: (row) => opts.current.onRow?.(row),
      onReady: (why) => opts.current.onReady?.(why),
      onState: setUp,
    });
    setUp(hub.connected());
    return () => off();
  }, [key, enabled]);
  return up;
}

export type UseLiveRefetchOptions = Omit<UseLiveOptions, "onRow" | "onReady"> & {
  /** Rows arriving within this window are one read. Default 150 ms. */
  debounceMs?: number;
  /** The poll while the stream is down. Default LIVE_FALLBACK_MS. */
  fallbackMs?: number;
  /** Poll on the fallback cadence even while the stream is up (a view the stream does not
   *  cover whole, like the org's runs across projects). */
  pollWhileUp?: boolean;
  /** Also apply a row at once (a payload the view can show before its read lands). */
  onRow?: (row: LiveRow) => void;
};

/**
 * Read `load` again when the stream says something it shows changed. At most one read in flight
 * and one owed: a burst of rows while a read runs is ONE more read after it.
 */
export function useLiveRefetch(load: () => unknown, options: UseLiveRefetchOptions): boolean {
  const loader = useRef(load);
  loader.current = load;
  const enabled = options.enabled !== false;
  const debounceMs = options.debounceMs ?? 150;
  const fallbackMs = options.fallbackMs ?? LIVE_FALLBACK_MS;
  const gate = useRef({ inflight: false, owed: false, timer: null as ReturnType<typeof setTimeout> | null });

  const run = useRef(async () => {
    const g = gate.current;
    if (g.inflight) { g.owed = true; return; }
    g.inflight = true;
    try { await loader.current(); } catch { /* the view says its own error */ } finally {
      g.inflight = false;
      if (g.owed) { g.owed = false; void run.current(); }
    }
  });
  const soon = () => {
    const g = gate.current;
    if (g.timer) return;
    g.timer = setTimeout(() => { g.timer = null; void run.current(); }, debounceMs);
  };
  useEffect(() => () => { const g = gate.current; if (g.timer) clearTimeout(g.timer); g.timer = null; }, []);

  const up = useLive({
    sources: options.sources, runIds: options.runIds, match: options.match, enabled,
    onRow: (row) => { options.onRow?.(row); soon(); },
    onReady: () => { void run.current(); },
  });

  // THE FALLBACK: only while the stream is down, and only while this view is enabled.
  const pollWhileUp = options.pollWhileUp === true;
  useEffect(() => {
    if (!enabled || (up && !pollWhileUp)) return undefined;
    const t = setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      void run.current();
    }, fallbackMs);
    return () => clearInterval(t);
  }, [enabled, up, fallbackMs, pollWhileUp]);
  return up;
}
