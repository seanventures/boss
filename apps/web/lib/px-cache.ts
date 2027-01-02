/**
 * ONE ANSWER PER READ, SHARED, AND THE LAST ONE SHOWN WHILE THE NEXT IS ASKED (console navigation
 * perf, 2026-12-08).
 *
 * Measured on the laptop install: every console load asked GET /v1/projects/summary three or four
 * times at once — the rail's project list, the breadcrumbs, the Command Center and the bell each
 * had their own usePxRead — and each one started from nothing, so the rail drew a skeleton for
 * the 1.5-2.8 s those calls took, on EVERY navigation (a rail click to an area the page has not
 * rendered yet is a document load: ConsoleShell.ensureLoaded). The summary is the API's heaviest
 * read; four copies of it at once queued every other read of the page behind them (a 15 ms
 * read answered in 1.3 s beside three summaries, 13 ms alone).
 *
 * So a read is:
 *   * SHARED while it is in flight: the second, third and fourth reader of the same URL wait on
 *     the first request instead of sending their own;
 *   * KEPT, so a reader mounting later (a tab switched back to, a remount) starts from the last
 *     answer and refreshes it in the background — stale-while-revalidate, never a skeleton twice;
 *   * KEPT ACROSS A PAGE LOAD in this tab (sessionStorage), scoped to the signed-in person, so the
 *     rail and the tab you land on draw what they drew a moment ago instead of a skeleton while
 *     the first fetch is in flight. Bounded in size and age; a different person, or none, never
 *     reads another's entries.
 *
 * A console change (app/changed.ts) asks with `fresh`, which never joins a request sent before it,
 * and it ENDS every kept answer: memory and this tab's storage are emptied, and an answer whose
 * request started before the change (a poll still in flight when Approve was pressed) is never
 * kept. An answer is also never kept over one whose request started later. Signing out, or
 * another person signing in, empties this tab's storage.
 */

/** A kept answer older than this is not drawn after a page load (it would mislead, not help). */
import { fetchRsc } from "./rsc-guard";
import { dropLearned, dropWarm, isWarming, noteRead, noteReadTook, setWarmScope, takeWarm } from "./area-warm";
import { onChanged } from "../app/changed";
import { WRITING_GET_TWIN_HEADER, WRITING_GET_TWIN_SUFFIX } from "./writing-get";
import { asksForStream } from "./long-lived";

export const KEEP_MAX_AGE_MS = 30 * 60_000;
/** One entry larger than this is kept in memory only. */
export const KEEP_MAX_CHARS = 256_000;
const PREFIX = "boss.px1:";


export type PxAnswer = { ok: boolean; status: number; body: unknown; parsed: boolean };
/** `kept`: read back from this tab's storage after a page load. `seq`: when its request started
 *  (this document's order of requests and changes; a kept entry from storage has none). */
type Entry = { body: unknown; at: number; kept?: boolean; seq?: number };

const memory = new Map<string, Entry>();
const inflight = new Map<string, { at: number; seq: number; p: Promise<PxAnswer> }>();
let scope: string | null = null;
let sent = 0;
let transport: unknown = null;
/** One counter orders every request start and every console change in this document. */
let order = 0;
let changedAt = 0;
let listening = false;

/** Readers that keep their own answers outside this cache (a module-level promise) and must forget
 *  them on the same change: `onPxChanged(fn)` returns its unsubscribe. */
const forgetters = new Set<() => void>();
export function onPxChanged(fn: () => void): () => void {
  forgetters.add(fn);
  return () => { forgetters.delete(fn); };
}

/** A console change (app/changed.ts `boss:changed`, fired by every write that succeeded): nothing
 *  read before it may be drawn as the current answer again. */
export function pxChanged(): void {
  dropWarm();
  for (const fn of [...forgetters]) { try { fn(); } catch { /* never fail a change over a reader */ } }
  order += 1;
  changedAt = order;
  memory.clear();
  // No reader may join a request sent before the change either.
  inflight.clear();
  dropKept();
}

// ── EVERY WRITE ENDS THE KEPT ANSWERS, CENTRALLY (review of #505) ─────────────────────────────
//
// Waiting for each write to announce `boss:changed` left ~180 writers that never did (Start now,
// onboarding, answer cards, server actions...), so an answer read before Start could be drawn as
// the current Runs list. The console's fetch is wrapped instead, like the identity read gate
// (lib/identity/read-gates.ts): any successful same-origin request that is not a read — a
// `/v1` or `/api` write, a server action (Next posts those through the same fetch) — ends every
// kept answer the moment it lands. A writer cannot forget it, because it is not the writer's job.
// tests/every-write-ends-the-kept-answers.test.ts keeps the other transports (XHR, beacons, a
// fetch captured before this wraps it) out of the console.

const READS = new Set(["GET", "HEAD", "OPTIONS"]);
/** `__bossInner`: the fetch a console wrapper wraps (this one, the identity read gate), so a
 *  wrapper installed later is known to be the same transport underneath. */
type Fetch = typeof fetch & { __bossPxWrites?: true; __bossInner?: unknown };

function hasHeader(input: RequestInfo | URL, init: RequestInit | undefined, name: string): boolean {
  const headers = init?.headers ?? (typeof Request !== "undefined" && input instanceof Request ? input.headers : undefined);
  if (!headers) return false;
  if (typeof Headers !== "undefined" && headers instanceof Headers) return headers.has(name);
  if (Array.isArray(headers)) return headers.some(([k]) => k.toLowerCase() === name);
  return Object.keys(headers).some((k) => k.toLowerCase() === name);
}

/** Does this answered request change what BOSS would say? A same-origin non-read that succeeded. */
export function endsKeptAnswers(input: RequestInfo | URL, init: RequestInit | undefined,
                                response: Pick<Response, "ok">): boolean {
  if (!response.ok) return false;
  const method = String(init?.method ?? (typeof Request !== "undefined" && input instanceof Request
    ? input.method : "GET")).toUpperCase();
  if (READS.has(method)) return false;
  try {
    const raw = typeof input === "string" ? input : input instanceof URL ? input.toString()
      : (input as Request).url;
    const here = typeof window !== "undefined" ? window.location.href : "http://localhost/";
    const url = new URL(raw, here);
    // A WRITING GET'S POST TWIN (lib/writing-get.ts, `<read>/load`) is a read the API answers
    // through POST because it seeds or opens as it answers. Known by the request itself — the
    // header only the console's twin call sends, on a `/load` path — never by the path alone:
    // `POST /v1/ambient/demo/load` (Load demo) is a real write.
    if (url.pathname.endsWith(WRITING_GET_TWIN_SUFFIX) && hasHeader(input, init, WRITING_GET_TWIN_HEADER)) return false;
    return url.origin === new URL(here).origin;
  } catch {
    return false;
  }
}

/** Requests this tab has sent whose answer has not begun to arrive (the starved-navigation
 *  safety net, lib/long-lived.ts: a pool held by streams shows as requests that never start). */
let flying = 0;
/** Next's router marks its prefetches with this header. */
export const PREFETCH_HEADER = "next-router-prefetch";
export function requestsInFlight(): number { return flying; }
const flights = new Map<number, number>();
let flightSeq = 0;
/** How long the oldest request still waiting has waited (ms); 0 when none. The API looks busy
 *  when a request has waited long (the rail's dwell warms nothing then: ConsoleShell). */
/** The router's page requests on their way (not prefetches): what the soft-move watchdog asks —
 *  a move whose request is out is being answered, however slowly (lib/soft-move.ts). */
const rscFlights = new Map<number, string>();
export function rscPending(): string[] { return [...rscFlights.values()]; }
function urlOf(input: RequestInfo | URL): string {
  try { return typeof input === "string" ? input : input instanceof URL ? input.href : (input as Request).url; }
  catch { return ""; }
}

/** A request that took this long says the API is stalling; it looks slow for API_SLOW_FOR_MS. */
export const API_SLOW_MS = 2_000;
export const API_SLOW_FOR_MS = 10_000;
let slowUntil = 0;
/** Whether the API looks slow now: a request has waited over a second, or one recently took over
 *  API_SLOW_MS (an identity probe, a read). Nothing is warmed then: warmed reads would queue
 *  behind the stall with the render the person waits on (#519: a warmed read took 7.9 s). */
/** Tests: forget a slow answer seen earlier (module state outlives a test's fake clock). */
export function resetApiSlowForTests(): void { slowUntil = 0; flights.clear(); rscFlights.clear(); }
export function apiLooksSlow(now = Date.now()): boolean {
  return now < slowUntil || oldestInFlightMs(now) > 1_000;
}

export function oldestInFlightMs(now = Date.now()): number {
  let oldest = 0;
  for (const at of flights.values()) oldest = Math.max(oldest, now - at);
  return oldest;
}

// ── NO READ WAITS FOREVER (operator, 2027-01-02: the run page "loads forever") ──────────────────
//
// A console read the API never answers (a worker wedged, the host asleep, a proxy holding the
// socket) left its area on "Loading…" with nothing to press. Every same-origin GET the console
// sends through fetch now has a deadline for its ANSWER TO BEGIN: past READ_TIMEOUT_MS it is
// aborted and rejects with a `TimeoutError`, which every area's read already turns into its error
// state (and its Retry). Only the wait for the headers is bounded, never a body being streamed; a
// caller that passes its own `signal` keeps its own rule, and a streamed reply (lib/long-lived.ts asksForStream), the
// router's page requests (lib/rsc-guard.ts) and prefetches are left alone.
// tests/no-area-loads-forever.test.tsx pins it.

/** How long a console read may wait for its answer to begin. */
export const READ_TIMEOUT_MS = 30_000;
let readTimeoutMs = READ_TIMEOUT_MS;
/** Tests: a shorter deadline (restored with no argument). */
export function setReadTimeoutForTests(ms?: number): void { readTimeoutMs = ms ?? READ_TIMEOUT_MS; }

/** The error a read past its deadline rejects with (`name` is "TimeoutError", like
 *  AbortSignal.timeout's). */
export class ReadTimeoutError extends Error {
  constructor(seconds: number) {
    super(`BOSS did not answer within ${seconds} s`);
    this.name = "TimeoutError";
  }
}

function boundedRead(input: RequestInfo | URL, init: RequestInit | undefined): boolean {
  try {
    const method = String(init?.method ?? (typeof Request !== "undefined" && input instanceof Request
      ? input.method : "GET")).toUpperCase();
    if (method !== "GET" && method !== "HEAD") return false;
    if (init?.signal || (typeof Request !== "undefined" && input instanceof Request)) return false;
    if (hasHeader(input, init, "rsc") || hasHeader(input, init, PREFETCH_HEADER)) return false;
    if (asksForStream(init?.headers)) return false;
    const here = typeof window !== "undefined" ? window.location.href : "http://localhost/";
    return new URL(urlOf(input), here).origin === new URL(here).origin;
  } catch {
    return false;
  }
}

/** `send(init)`, aborted with a ReadTimeoutError when its answer has not begun by the deadline. */
async function withReadDeadline(send: (init: RequestInit | undefined) => Promise<Response>,
                                input: RequestInfo | URL, init: RequestInit | undefined): Promise<Response> {
  if (!boundedRead(input, init) || typeof AbortController === "undefined") return send(init);
  const ms = readTimeoutMs;
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, ms);
  try {
    return await send({ ...(init ?? {}), signal: controller.signal });
  } catch (e) {
    if (timedOut) throw new ReadTimeoutError(Math.round(ms / 1000));
    throw e;
  } finally {
    clearTimeout(timer);       // the answer has begun: its body is never cut off
  }
}

/** Wrap the current fetch (once per fetch function) so its writes end the kept answers, and count
 *  what is in flight. */
export function watchWrites(): void {
  if (typeof window === "undefined" || typeof globalThis.fetch !== "function") return;
  const current = globalThis.fetch as Fetch;
  if (current.__bossPxWrites) return;
  const watched: Fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
    // A prefetch (the rail's, ConsoleShell prefetchArea) is asked ahead of need: it is never a
    // request the person is waiting on, so it never makes the pool look starved.
    // AN AREA'S READS START WITH THE PRESS (lib/area-warm.ts): a read the area asked for ahead of
    // its render is answered from that request; a warming request itself, like a prefetch, is
    // never one the person waits on.
    const warming = isWarming(init);
    const warmed = warming ? null : takeWarm(input, init);
    if (warmed) {
      const answer = await warmed.catch(() => null);
      if (answer) return answer;
    }
    if (!warming) noteRead(input, init);
    const started = Date.now();
    let counted = false;
    try { counted = !warming && !hasHeader(input, init, PREFETCH_HEADER); } catch { counted = true; }
    const mine = counted ? (flightSeq += 1) : 0;
    if (counted) { flying += 1; flights.set(mine, Date.now()); }
    let response: Response;
    try {
      // The router's own request for a page (not its prefetch) is asked once more over a
      // transient failure, and a failure that would load the page is recorded (lib/rsc-guard.ts).
      const rsc = !warming && hasHeader(input, init, "rsc") && !hasHeader(input, init, PREFETCH_HEADER);
      if (rsc) rscFlights.set(mine || (flightSeq += 1), urlOf(input));
      response = rsc
        ? await fetchRsc((i, n) => current.call(globalThis, i, n), input, init)
        : await withReadDeadline((n) => current.call(globalThis, input, n), input, init);
    } finally {
      rscFlights.delete(mine);
      if (counted) { flying = Math.max(0, flying - 1); flights.delete(mine); }
    }
    if (!warming) { try { noteReadTook(input, init, Date.now() - started); } catch { /* diagnostics */ } }
    if (Date.now() - started > API_SLOW_MS) slowUntil = Date.now() + API_SLOW_FOR_MS;
    try {
      if (endsKeptAnswers(input, init, response)) pxChanged();
    } catch { /* never fail a request over the cache */ }
    return response;
  }, { __bossPxWrites: true as const, __bossInner: current });
  globalThis.fetch = watched;
}

function listen(): void {
  if (listening || typeof window === "undefined") return;
  listening = true;
  onChanged(() => pxChanged());
}
// At load, so this listener runs before any reader's own (each reader re-asks `fresh` on the same
// event, and that request must be ordered after the change), and every write is watched from the
// first one.
listen();
watchWrites();

/** AN ANSWER BELONGS TO THE TRANSPORT THAT FETCHED IT. When `fetch` itself is replaced (a test's
 *  stub, an instrumentation wrapper installed late), nothing fetched before is reused. */
function sameTransport(): void {
  watchWrites();
  const now = typeof globalThis !== "undefined" ? globalThis.fetch : undefined;
  if (now === transport) return;
  const first = transport === null;
  // A console wrapper installed later (the identity read gate) is the same transport underneath:
  // nothing is dropped. A replaced fetch (a test's stub) is another transport: nothing it did
  // not fetch is reused, in memory or in this tab's storage.
  let f = now as Fetch | undefined;
  let underneath = false;
  for (let i = 0; f && i < 8; i += 1) {
    if (f === transport) { underneath = true; break; }
    f = f.__bossInner as Fetch | undefined;
  }
  transport = now;
  if (first || underneath) return;
  memory.clear();
  inflight.clear();
  dropKept();
}

/** Drop this tab's kept reads — all of them, or all but those starting with `keep`. */
function dropKept(keep?: string): void {
  const store = storage();
  if (!store) return;
  try {
    for (let i = store.length - 1; i >= 0; i -= 1) {
      const k = store.key(i);
      if (k && k.startsWith(PREFIX) && !(keep && k.startsWith(keep))) store.removeItem(k);
    }
  } catch { /* storage refused */ }
}

/** Who is signed in (the identity provider sets it as it renders). Persisted entries belong to
 *  that person; a change of person drops what memory holds. */
const scopeListeners = new Set<(next: string | null) => void>();
/** Hear who is signed in change (lib/live-stream.ts: the browser's stream is shared per person). */
export function onPxScope(fn: (next: string | null) => void): () => void {
  scopeListeners.add(fn);
  return () => { scopeListeners.delete(fn); };
}

export function setPxCacheScope(next: string | null): void {
  if (next === scope) return;
  dropped();
  setWarmScope(next);
  for (const fn of [...scopeListeners]) {
    try { fn(next); } catch { /* a listener never stops the change */ }
  }
  // Signed out, or someone else signed in: what the last person read leaves this tab, at rest too.
  if (scope !== null) {
    memory.clear();
    dropKept();
    dropChatDrafts();
  } else if (next !== null) {
    dropKept(`${PREFIX}${next}:`);   // another person's, left in this tab: never theirs to see
    dropChatDrafts(`${CHAT_DRAFT_PREFIX}${next}:`);  // and their unsent words (#507 review)
  }
  scope = next;
}

/** Sign-out: empty this tab's kept reads before leaving (components/identity/account-menu). */
const droppers = new Set<() => void>();
/** Hear a sign-out or a change of person (app/kept-area.tsx: the areas the page keeps drawn). */
export function onPxDropped(fn: () => void): () => void {
  droppers.add(fn);
  return () => { droppers.delete(fn); };
}
function dropped(): void {
  for (const fn of [...droppers]) { try { fn(); } catch { /* the rest still drop */ } }
}

export function dropPxKept(): void {
  dropped();
  // What each area was learned to read (area-warm: project and run ids, a search's text) too.
  dropLearned();
  dropWarm();
  memory.clear();
  dropKept();
  dropChatDrafts();
}

/** Where a conversation's unsent words are kept: `boss.chat.draft:<principal>:<conversation>`. */
export const CHAT_DRAFT_PREFIX = "boss.chat.draft:";

/** Who is signed in, for keys that must belong to one person (a chat draft); null when unknown. */
export function pxCacheScope(): string | null {
  return scope;
}

/** The unsent words kept for each conversation (app/agent-ui.tsx): the person's, so they go too.
 *  `keep`: the new person's own prefix, kept. */
function dropChatDrafts(keep?: string): void {
  const store = storage();
  if (!store) return;
  try {
    for (let i = store.length - 1; i >= 0; i -= 1) {
      const k = store.key(i);
      if (k && k.startsWith(CHAT_DRAFT_PREFIX) && !(keep && k.startsWith(keep))) store.removeItem(k);
    }
  } catch { /* storage refused */ }
}

function storage(): Storage | null {
  try { return typeof window !== "undefined" ? window.sessionStorage : null; } catch { return null; }
}

function keyOf(url: string): string | null {
  return scope ? `${PREFIX}${scope}:${url}` : null;
}

function persist(url: string, entry: Entry): void {
  const key = keyOf(url);
  const store = storage();
  if (!key || !store) return;
  let raw: string;
  try { raw = JSON.stringify(entry); } catch { return; }
  if (raw.length > KEEP_MAX_CHARS) return;
  try {
    store.setItem(key, raw);
  } catch {
    // Full: drop every kept read (they are a convenience) and try once more.
    dropKept();
    try { store.setItem(key, raw); } catch { /* storage refused: memory only */ }
  }
}

/** The last answer for `url`, from memory or (after a page load) this tab's storage. */
export function cachedPx(url: string, now = Date.now()): Entry | null {
  sameTransport();
  listen();
  const hit = memory.get(url);
  if (hit) return hit;
  const key = keyOf(url);
  const store = storage();
  if (!key || !store) return null;
  try {
    const raw = store.getItem(key);
    if (!raw) return null;
    const entry = JSON.parse(raw) as Entry;
    if (!entry || typeof entry.at !== "number" || now - entry.at > KEEP_MAX_AGE_MS) return null;
    const back = { body: entry.body, at: entry.at, kept: true };
    memory.set(url, back);
    return back;
  } catch {
    return null;
  }
}

function remember(url: string, body: unknown, seq: number): void {
  // Asked before the last change: what it says may be what the change just undid.
  if (seq < changedAt) return;
  // A later request already answered: an older one landing after it never replaces it.
  const held = memory.get(url);
  if (held && held.seq !== undefined && held.seq > seq) return;
  const entry = { body, at: Date.now(), seq };
  memory.set(url, entry);
  persist(url, { body, at: entry.at });
}

/**
 * GET `url` once for every reader asking now. `fresh` (after a console change) joins only a
 * request sent after the last change; `own` (a person's Retry) always sends its own.
 */
export function pxGet(url: string, opts: { fresh?: boolean; own?: boolean } = {}): Promise<PxAnswer> {
  sameTransport();
  listen();
  const now = Date.now();
  const flying = inflight.get(url);
  // A change makes every reader re-ask at once: they share ONE request sent after the change.
  // `own` (a person's Retry) never joins anything: it is its own request, sent now.
  if (flying && !opts.own && (!opts.fresh || flying.seq > changedAt)) return flying.p;
  sent += 1;
  order += 1;
  const seq = order;
  const p = (async (): Promise<PxAnswer> => {
    const r = await fetch(url, { cache: "no-store" });
    let body: unknown = null;
    let parsed = false;
    try { body = await r.json(); parsed = true; } catch { /* not JSON */ }
    if (r.ok && parsed) remember(url, body, seq);
    return { ok: r.ok, status: r.status, body, parsed };
  })();
  const mine = { at: now, seq, p };
  inflight.set(url, mine);
  const clear = () => { if (inflight.get(url) === mine) inflight.delete(url); };
  p.then(clear, clear);
  return p;
}

/** Tests: how many requests went out, and a clean slate. */
export function pxRequestsSent(): number { return sent; }
export function resetPxCache(): void {
  memory.clear();
  inflight.clear();
  sent = 0;
  scope = null;
  transport = null;
  order = 0;
  changedAt = 0;
}
