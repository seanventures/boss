/**
 * EVERY LONG-LIVED REQUEST THE CONSOLE MAKES GOES THROUGH HERE (connection starvation, 2026-12-09).
 *
 * The console is served over HTTP/1.1, and a browser gives one host six connections. A request
 * that stays open (an EventSource, a streamed reply) holds one of them for as long as it lasts.
 * Measured with lsof on the laptop install: each console tab held two event streams, so three tabs
 * held all six, and every other request in every tab queued forever (PERF-FINAL-2026-12-09).
 *
 * The rules, enforced by tests/long-lived-requests-go-through-one-place.test.ts:
 *
 *   * The console's event stream is ONE per browser (lib/live-stream.ts): one tab leads and fans
 *     the rows out to the others. It opens its EventSource with `openEventStream` below.
 *   * A side stream (a preview's startup log) is opened with `openSideStream`: at most one per
 *     tab, closed while the tab is hidden, reopened (from the start) when it is shown again.
 *   * A streamed reply (a chat turn, an agent test, a protocol run) asks with `STREAM_ACCEPT`
 *     and holds `holdStream()` until its body ends, so this tab knows what it has open.
 *   * `new EventSource` and the `text/event-stream` literal appear nowhere else in client code.
 *
 * THE STARVED-NAVIGATION SAFETY NET (app/ConsoleShell.tsx): a navigation that has not landed after
 * SOFT_SLOW_MS while this tab has requests queued and streams open closes this tab's streams and
 * asks once more. It never reloads the page.
 */
import type { EventSourceLike } from "./console-refresh";

/** The Accept header of a streamed reply. */
export const STREAM_ACCEPT = "text/event-stream";

/** Requests in flight at or above this, with a stream open, look like a starved pool. */
export const STARVED_IN_FLIGHT = 4;

/** Something in this tab that holds long-lived connections and can let them go for a while. */
export type StreamHolder = {
  held(): number;
  release(): void;
  resume(): void;
};

const holders = new Set<StreamHolder>();
let fetchesHeld = 0;

export function registerStreamHolder(holder: StreamHolder): () => void {
  holders.add(holder);
  return () => { holders.delete(holder); };
}

/** A streamed reply is open; call the returned function (once) when its body has ended. */
export function holdStream(): () => void {
  fetchesHeld += 1;
  let done = false;
  return () => {
    if (done) return;
    done = true;
    fetchesHeld = Math.max(0, fetchesHeld - 1);
  };
}

/** The long-lived connections this tab holds now. */
export function streamsOpenHere(): number {
  let n = fetchesHeld;
  for (const h of holders) {
    try { n += h.held(); } catch { /* a holder that cannot say holds nothing */ }
  }
  return n;
}

/** A navigation stuck behind this tab's own streams: many requests waiting and a stream open. */
export function looksStarved(requestsInFlight: number): boolean {
  return requestsInFlight >= STARVED_IN_FLIGHT && streamsOpenHere() > 0;
}

/** Let go of every stream this tab holds (the safety net). Streamed replies run to their end. */
export function releaseStreamsHere(): void {
  for (const h of [...holders]) {
    try { h.release(); } catch { /* keep releasing the rest */ }
  }
}

/** The navigation landed: what was let go opens again. */
export function resumeStreamsHere(): void {
  for (const h of [...holders]) {
    try { h.resume(); } catch { /* keep resuming the rest */ }
  }
}

/** The console's event stream (lib/live-stream.ts only). */
export function openEventStream(url: string): EventSourceLike {
  return new window.EventSource(url) as unknown as EventSourceLike;
}

export type SideStreamHandlers = {
  /** Named events and what to do with their data (`message` is the unnamed one). */
  events: Record<string, (data: string) => void>;
  onOpen?: () => void;
  /** `closed`: the browser gave up (it will not reconnect by itself). */
  onError?: (closed: boolean) => void;
  /** The stream was reopened from the start (the tab was hidden, or the safety net let it go):
   *  forget what it sent before. */
  onRestart?: () => void;
};

export type SideStream = { close(): void };

/** Whether side streams can be opened in this browser. */
export function canStream(): boolean {
  return typeof window !== "undefined" && typeof window.EventSource === "function";
}

let side: { holder: StreamHolder; close(): void } | null = null;
let watching = false;
const sideHolders = new Set<{ hide(): void; show(): void }>();

function watchVisibility(): void {
  if (watching || typeof document === "undefined") return;
  watching = true;
  document.addEventListener("visibilitychange", () => {
    const hidden = document.visibilityState === "hidden";
    for (const s of [...sideHolders]) (hidden ? s.hide : s.show)();
  });
}

/**
 * A side stream (a preview's log): one per tab — opening another closes the one before — and none
 * while the tab is hidden.
 */
export function openSideStream(url: string, handlers: SideStreamHandlers): SideStream {
  side?.close();
  let es: EventSource | null = null;
  let closed = false;
  let parked = false;   // the safety net let it go
  let hiddenNow = false;
  const open = (restart: boolean) => {
    if (closed || es || parked || hiddenNow || !canStream()) return;
    if (restart) handlers.onRestart?.();
    const source = new window.EventSource(url);
    es = source;
    source.addEventListener("open", () => { if (es === source) handlers.onOpen?.(); });
    for (const [name, fn] of Object.entries(handlers.events)) {
      source.addEventListener(name, (ev) => { if (es === source) fn(String((ev as MessageEvent).data ?? "")); });
    }
    source.onerror = () => {
      if (es !== source) return;
      handlers.onError?.(source.readyState === 2 /* CLOSED */);
    };
  };
  const shut = () => { if (es) { es.onerror = null; es.close(); es = null; } };
  const holder: StreamHolder = {
    held: () => (es ? 1 : 0),
    release: () => { if (!es) return; parked = true; shut(); },
    resume: () => { if (!parked) return; parked = false; open(true); },
  };
  const vis = {
    hide: () => { hiddenNow = true; shut(); },
    show: () => { if (!hiddenNow) return; hiddenNow = false; open(true); },
  };
  const off = registerStreamHolder(holder);
  watchVisibility();
  sideHolders.add(vis);
  const handle = {
    holder,
    close() {
      if (closed) return;
      closed = true;
      shut();
      off();
      sideHolders.delete(vis);
      if (side === handle) side = null;
    },
  };
  side = handle;
  hiddenNow = typeof document !== "undefined" && document.visibilityState === "hidden";
  open(false);
  return { close: () => handle.close() };
}

/** Tests: forget every holder and count. */
export function resetLongLivedForTests(): void {
  side?.close();
  side = null;
  holders.clear();
  sideHolders.clear();
  fetchesHeld = 0;
}
