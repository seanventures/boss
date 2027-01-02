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
 *     tab (an older panel is paused, says so, and resumes), closed while the tab is hidden,
 *     reopened (from the start) when it is shown again.
 *   * A streamed reply (a chat turn, an agent test, a protocol run) asks with `STREAM_ACCEPT`
 *     and holds `holdStream()` until its body ends, so this tab knows what it has open.
 *   * `new EventSource` and the `text/event-stream` literal appear nowhere else in client code.
 *
 * THE STARVED-NAVIGATION SAFETY NET (app/ConsoleShell.tsx): a navigation that has not landed after
 * SOFT_SLOW_MS while this tab has requests queued and streams open closes this tab's streams and
 * asks once more. It never reloads the page. Only the leader tab holds the event stream, so in a
 * follower tab the net acts only on that tab's side streams; in the leader, letting the event
 * stream go hands it to another visible tab (one per browser either way).
 */
import type { EventSourceLike } from "./console-refresh";

/** The Accept header of a streamed reply. */
export const STREAM_ACCEPT = "text/event-stream";

/** Does a request with these headers ask for a streamed reply? (lib/px-cache.ts never puts its
 *  read deadline on one.) */
export function asksForStream(headers: HeadersInit | undefined): boolean {
  try { return (new Headers(headers ?? undefined).get("accept") ?? "").includes(STREAM_ACCEPT); }
  catch { return false; }
}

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
  /** Another panel's log took this tab's one side stream (`true`): say "Paused" with Resume. It
   *  came back (`false`): `onRestart` follows, and the log streams again from the start. */
  onPause?: (paused: boolean) => void;
  /** Whether the panel is on screen now (`elementShown`): a paused stream resumes by itself
   *  when the newer one closes only if its panel is still shown. */
  shown?: () => boolean;
};

export type SideStream = {
  close(): void;
  /** The panel's Resume: take the tab's side stream back (the other panel pauses). */
  resume(): void;
};

/** Whether side streams can be opened in this browser. */
export function canStream(): boolean {
  return typeof window !== "undefined" && typeof window.EventSource === "function";
}

/** Whether an element is on screen: in the document and laid out (a kept, hidden area is not). */
export function elementShown(el: Element | null | undefined): boolean {
  return !!el && el.isConnected && el.getClientRects().length > 0;
}

type Side = {
  closed: boolean;
  paused: boolean;
  pause(): void;
  wake(): void;
  shown(): boolean;
  hide(): void;
  show(): void;
};

/** Every open side stream of this tab, oldest first; at most one is not paused. */
const sides: Side[] = [];
let watching = false;

function watchVisibility(): void {
  if (watching || typeof document === "undefined") return;
  watching = true;
  document.addEventListener("visibilitychange", () => {
    const hidden = document.visibilityState === "hidden";
    for (const s of [...sides]) (hidden ? s.hide : s.show)();
  });
}

/** Pause every side stream but `keep`. */
function pauseOthers(keep: Side): void {
  for (const s of sides) if (s !== keep && !s.closed && !s.paused) s.pause();
}

/**
 * A side stream (a preview's log): ONE per tab, none while the tab is hidden.
 *
 * Areas stay mounted while hidden, so two log panels can be open at once (a build's startup log in
 * the Factory, a preview's log in Infra). The newer one takes the connection; the older one is
 * told it is PAUSED (onPause), says so with Resume, and resumes by itself when the newer one
 * closes if its panel is still shown — never a frozen log that still says "streaming".
 */
export function openSideStream(url: string, handlers: SideStreamHandlers): SideStream {
  let es: EventSource | null = null;
  let parked = false;   // the safety net let it go
  let hiddenNow = typeof document !== "undefined" && document.visibilityState === "hidden";
  const open = (restart: boolean) => {
    if (me.closed || me.paused || es || parked || hiddenNow || !canStream()) return;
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
  const me: Side = {
    closed: false,
    paused: false,
    pause() {
      if (me.closed || me.paused) return;
      me.paused = true;
      shut();
      handlers.onPause?.(true);
    },
    wake() {
      if (me.closed || !me.paused) return;
      pauseOthers(me);
      me.paused = false;
      handlers.onPause?.(false);
      open(true);
    },
    shown: () => (handlers.shown ? handlers.shown() : true),
    hide() { hiddenNow = true; shut(); },
    show() { if (!hiddenNow) return; hiddenNow = false; open(true); },
  };
  const holder: StreamHolder = {
    held: () => (es ? 1 : 0),
    release: () => { if (!es) return; parked = true; shut(); },
    resume: () => { if (!parked) return; parked = false; open(true); },
  };
  pauseOthers(me);
  sides.push(me);
  const off = registerStreamHolder(holder);
  watchVisibility();
  open(false);
  return {
    close() {
      if (me.closed) return;
      const wasActive = !me.paused;
      me.closed = true;
      shut();
      off();
      const at = sides.indexOf(me);
      if (at >= 0) sides.splice(at, 1);
      // The newest paused panel still on screen gets the stream back.
      if (wasActive) {
        for (let k = sides.length - 1; k >= 0; k -= 1) {
          const s = sides[k];
          if (!s.closed && s.paused && s.shown()) { s.wake(); break; }
        }
      }
    },
    resume: () => me.wake(),
  };
}

/** Tests: forget every holder and count. */
export function resetLongLivedForTests(): void {
  sides.length = 0;
  holders.clear();
  fetchesHeld = 0;
}
