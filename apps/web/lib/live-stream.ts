/**
 * ONE LIVE CONNECTION FOR THE CONSOLE, WITH PAYLOADS (BOSSAPP-1510).
 *
 * The console used the event stream (BOSSAPP-835) only as a "something changed, re-poll" signal,
 * and the build view, the workflow runs and the meeting room polled every 4-15 s on top of it.
 * The stream now carries the rows themselves — transcript turns and tool calls, a step's state,
 * a meeting's state, a step's own output — each authorized and redacted by the API exactly as its
 * polling read is (engine/boss_engine/services/event_stream.py, LIVE SOURCES). This is the one
 * place the browser holds that stream:
 *
 *   * ONE EventSource for the whole console. Every subscriber (the shell's invalidation, a build's
 *     cockpit, the runs list, the meeting room) says which sources and runs it wants; the hub
 *     opens one connection for the union and reopens it, resuming with the last id it saw, when
 *     the union changes. A browser allows six connections per origin; a stream per panel would
 *     starve the page's own requests.
 *   * `ready` (the server: subscribed and caught up) is when a subscriber reads its snapshot:
 *     nothing written after it is missed, and what came before is in the snapshot.
 *   * `connected()` is what the slow fallback poll asks: a subscriber polls ONLY while the stream
 *     is down (no EventSource, the API refused, the connection dropped and has not come back).
 *
 * Pure: `open` and the timers are injected, so it is tested for real with a fake EventSource.
 */

import type { EventSourceLike } from "./console-refresh";

export type LiveSource = "event" | "turn" | "step" | "meeting" | "output";

/** One row as the stream sends it. Events have no `source` on the wire (they are "event"). */
export type LiveRow = {
  source: LiveSource;
  id: string;
  event_type: string;
  project_id?: string;
  entity_type?: string;
  entity_id?: string;
  created_at?: string;
  data: Record<string, unknown>;
};

/** What a subscriber wants. `runIds` names the runs whose transcript / output it shows. */
export type LiveInterest = {
  sources: readonly LiveSource[];
  runIds?: readonly (string | null | undefined)[];
  /** A finer filter on rows that passed sources and runs. */
  match?: (row: LiveRow) => boolean;
};

export type LiveSubscriber = LiveInterest & {
  onRow?: (row: LiveRow) => void;
  /** Subscribed and caught up (also after a reconnect, and after a resync): read the snapshot. */
  onReady?: (why: "ready" | "resync") => void;
  /** The stream went up or down (the fallback poll follows this). */
  onState?: (connected: boolean) => void;
};

export type LiveHub = {
  subscribe(sub: LiveSubscriber): () => void;
  /** The shell's project: rows of this project only (the API authorizes each one anyway). */
  setProject(projectId: string | null): void;
  connected(): boolean;
  /** The URL the hub has open (tests, diagnostics). */
  url(): string | null;
  /** An EventSourceLike of the EVENTS only, for the shell's invalidation
   *  (createEventSubscription): it never sees a transcript row. */
  eventsSource(): EventSourceLike;
  close(): void;
};

type Timer = unknown;

export type LiveHubOptions = {
  /** Open the stream at `url` (the console: `new EventSource(url)`); null when there is none. */
  open: ((url: string) => EventSourceLike) | null;
  setTimer?: (fn: () => void, ms: number) => Timer;
  clearTimer?: (t: Timer) => void;
  /** Batch subscribe/unsubscribe bursts into one reopen. */
  settleMs?: number;
};

/** At most this many runs on one connection (the API's MAX_RUNS). */
export const LIVE_MAX_RUNS = 8;
/** How often a subscriber polls while the stream is down. */
export const LIVE_FALLBACK_MS = 15_000;
/** Sources the API streams for named runs only. */
const RUN_SCOPED: ReadonlySet<LiveSource> = new Set<LiveSource>(["turn", "output"]);
const ORDER: readonly LiveSource[] = ["event", "turn", "step", "meeting", "output"];

/** The stream URL for these sources and runs (same origin: app/api/events/stream proxies it).
 *  Events only and no cursor is exactly the shell's URL of before (lib/console-refresh.ts). */
export function liveUrl(projectId: string | null, sources: ReadonlySet<LiveSource>,
                        runIds: readonly string[], lastEventId?: string | null): string {
  const q = new URLSearchParams();
  if (projectId) q.set("project_id", projectId);
  const only = [...sources].length === 1 && sources.has("event");
  if (!only) q.set("sources", ORDER.filter((s) => sources.has(s)).join(","));
  const runs = [...runIds].sort();
  if (!only && runs.length) q.set("run_id", runs.join(","));
  if (lastEventId) q.set("last_event_id", only ? eventPart(lastEventId) : lastEventId);
  const s = q.toString();
  return `/api/events/stream${s ? `?${s}` : ""}`;
}

/** A live cursor's event id (`c1:<event>|<turn>|<output>`), for an events-only reconnect. */
function eventPart(id: string): string {
  return id.startsWith("c1:") ? id.slice(3).split("|")[0] : id;
}

/** The row a message carries, or null when it is not one. */
export function parseRow(raw: string): LiveRow | null {
  let w: unknown;
  try { w = JSON.parse(raw); } catch { return null; }
  if (!w || typeof w !== "object") return null;
  const o = w as Record<string, unknown>;
  if (typeof o.id !== "string" || typeof o.event_type !== "string") return null;
  const source = (typeof o.source === "string" ? o.source : "event") as LiveSource;
  if (!ORDER.includes(source)) return null;
  return { ...(o as unknown as LiveRow), source,
           data: o.data && typeof o.data === "object" ? o.data as Record<string, unknown> : {} };
}

/** The run a live row belongs to (the API puts it in data.run_id). */
export function rowRun(row: LiveRow): string | null {
  const r = row.data.run_id;
  return typeof r === "string" && r ? r : null;
}

function wants(sub: LiveSubscriber, row: LiveRow): boolean {
  if (!sub.sources.includes(row.source)) return false;
  if (row.source !== "event" && sub.runIds?.length) {
    const run = rowRun(row);
    if (!run || !sub.runIds.includes(run)) return false;
  }
  return sub.match ? sub.match(row) : true;
}

export function createLiveHub(options: LiveHubOptions): LiveHub {
  const setTimer = options.setTimer ?? ((fn, ms) => setTimeout(fn, ms));
  const clearTimer = options.clearTimer ?? ((t) => clearTimeout(t as ReturnType<typeof setTimeout>));
  const settleMs = options.settleMs ?? 30;
  const subs = new Set<LiveSubscriber>();
  let project: string | null = null;
  let source: EventSourceLike | null = null;
  let openUrl: string | null = null;
  let lastId: string | null = null;
  let up = false;
  let pending: Timer | null = null;
  let closed = false;

  const setUp = (next: boolean) => {
    if (up === next) return;
    up = next;
    for (const s of [...subs]) s.onState?.(next);
  };

  const desired = (): string | null => {
    if (!subs.size || !options.open) return null;
    const sources = new Set<LiveSource>();
    const runs: string[] = [];
    for (const s of subs) {
      for (const k of s.sources) sources.add(k);
      if (s.sources.some((k) => RUN_SCOPED.has(k))) {
        for (const r of s.runIds ?? []) if (r && !runs.includes(r)) runs.push(r);
      }
    }
    // A run-scoped source with no run to stream for asks the API for nothing it would send.
    if (!runs.length) for (const k of RUN_SCOPED) sources.delete(k);
    if (!sources.size) return null;
    return liveUrl(project, sources, runs.slice(-LIVE_MAX_RUNS));
  };

  // ROWS ARE DELIVERED ONCE. A handover (below) overlaps two connections, and a resumed one
  // replays from its cursor: a row already given to the subscribers is not given again.
  const delivered = new Set<string>();
  const order: string[] = [];
  const firstTime = (row: LiveRow): boolean => {
    const key = `${row.source}:${row.id}`;
    if (delivered.has(key)) return false;
    delivered.add(key);
    order.push(key);
    if (order.length > 512) delivered.delete(order.shift()!);
    return true;
  };

  let retiring: EventSourceLike | null = null;
  const close = (es: EventSourceLike | null) => {
    if (!es) return;
    es.onmessage = null; es.onerror = null; es.close();
  };
  const shut = () => {
    close(source); close(retiring);
    source = null; retiring = null;
    openUrl = null;
    setUp(false);
  };

  const reconcile = (force = false) => {
    pending = null;
    if (closed) return;
    const want = desired();
    if (want === openUrl && !force) return;
    if (!want || !options.open) { shut(); return; }
    // HAND OVER WITHOUT A GAP. The connection that is up stays open until its replacement says
    // `ready`; a step or a meeting moving in between still arrives (state is not replayed).
    if (up && source) { close(retiring); retiring = source; } else { close(source); close(retiring); retiring = null; }
    source = null;
    // RESUME WHERE THE LAST CONNECTION WAS: its last id (a cursor, or an event id) rides the URL,
    // since a new EventSource cannot send Last-Event-ID itself.
    const url = lastId ? `${want}${want.includes("?") ? "&" : "?"}last_event_id=${encodeURIComponent(
      want.includes("sources=") ? lastId : eventPart(lastId))}` : want;
    let es: EventSourceLike;
    try { es = options.open(url); } catch { return; }
    source = es;
    openUrl = want;
    const mine = () => source === es || retiring === es;
    es.onmessage = (msg) => {
      if (!mine()) return;
      if (msg.lastEventId && source === es) lastId = msg.lastEventId;
      const row = parseRow(msg.data);
      if (!row || !firstTime(row)) return;
      for (const s of [...subs]) if (wants(s, row)) s.onRow?.(row);
    };
    es.addEventListener("ready", () => {
      if (source !== es) return;
      close(retiring); retiring = null;
      setUp(true);
      for (const s of [...subs]) s.onReady?.("ready");
    });
    es.addEventListener("resync", () => {
      if (source !== es) return;
      for (const s of [...subs]) s.onReady?.("resync");
    });
    // The server ends a stream at its max_seconds and says so first: open the next one now,
    // overlapping, instead of a reconnect that would leave a gap.
    es.addEventListener("bye", () => { if (source === es) reconcile(true); });
    // EventSource reconnects by itself (with Last-Event-ID); until it says `ready` again the
    // subscribers poll slowly.
    es.onerror = () => {
      if (retiring === es) { close(es); retiring = null; return; }
      if (source === es) setUp(false);
    };
  };

  const schedule = () => {
    if (pending !== null || closed) return;
    pending = setTimer(() => reconcile(), settleMs);
  };

  const hub: LiveHub = {
    subscribe(sub) {
      subs.add(sub);
      if (up) sub.onState?.(true);
      schedule();
      return () => { subs.delete(sub); schedule(); };
    },
    setProject(projectId) {
      if (projectId === project) return;
      project = projectId;
      lastId = null;          // another project's cursor means nothing here
      schedule();
    },
    connected: () => up,
    url: () => openUrl,
    eventsSource() {
      const fake: EventSourceLike & { _listeners: Map<string, ((ev: { data: string }) => void)[]> } = {
        onmessage: null,
        onerror: null,
        _listeners: new Map(),
        addEventListener(type, listener) {
          const list = fake._listeners.get(type) ?? [];
          list.push(listener);
          fake._listeners.set(type, list);
        },
        close() { off(); },
      };
      const off = hub.subscribe({
        sources: ["event"],
        onRow: (row) => fake.onmessage?.({ data: JSON.stringify(row), lastEventId: row.id }),
        onReady: (why) => { if (why === "resync") for (const l of fake._listeners.get("resync") ?? []) l({ data: "{}" }); },
      });
      return fake;
    },
    close() {
      closed = true;
      if (pending !== null) { clearTimer(pending); pending = null; }
      subs.clear();
      shut();
    },
  };
  return hub;
}

let shared: LiveHub | null = null;

/** The console's hub (one per page). Without EventSource (an old browser, a test) it never
 *  connects, and every subscriber keeps its fallback poll. */
export function liveHub(): LiveHub {
  if (shared) return shared;
  const can = typeof window !== "undefined" && typeof window.EventSource === "function";
  shared = createLiveHub({
    open: can ? (url) => new window.EventSource(url) as unknown as EventSourceLike : null,
  });
  return shared;
}

/** Tests: forget the page's hub. */
export function resetLiveHubForTests(): void {
  shared?.close();
  shared = null;
}
