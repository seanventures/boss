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
import { onChanged } from "../app/changed";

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

/** A console change (app/changed.ts `boss:changed`, fired by every write that succeeded): nothing
 *  read before it may be drawn as the current answer again. */
export function pxChanged(): void {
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
    return new URL(raw, here).origin === new URL(here).origin;
  } catch {
    return false;
  }
}

// ── READ SERVER ACTIONS (review of #506) ─────────────────────────────────────────────────────
//
// A server action is a POST whatever it does, so the watcher above must count it as a write —
// and the console still loads several panels through read actions (the Task Shepherd's 20 s
// overview, a deployment's 4 s status, a build's activity), each of which emptied every kept
// answer. Which actions only read is declared in ONE place: the permission each declares
// (lib/identity/action-permissions.ts, `x:read`), which `callAction` passes. A read action's
// call opens a claim; the next server-action POST to START takes it and ends nothing. A write
// action called meanwhile holds every claim off (its POST must end the kept answers), so the
// worst a race can do is end them once more than needed — never keep one past a write.

let readClaims = 0;
let writesCalling = 0;

/** Is this permission a read (`deployment:read`, `autopilot:read`)? The one classification. */
export function isReadPermission(permission: string | undefined | null): boolean {
  return typeof permission === "string" && /:read$/.test(permission);
}

/** Run `call` (one server action invocation) as a read or a write, by its declared permission. */
export async function asServerActionCall<R>(permission: string | undefined | null,
                                            call: () => Promise<R>): Promise<R> {
  const read = isReadPermission(permission);
  if (read) readClaims += 1; else writesCalling += 1;
  try {
    return await call();
  } finally {
    if (read) readClaims = Math.max(0, readClaims - 1);
    else writesCalling = Math.max(0, writesCalling - 1);
  }
}

function claimRead(): boolean {
  if (readClaims <= 0 || writesCalling > 0) return false;
  readClaims -= 1;
  return true;
}

function isServerAction(input: RequestInfo | URL, init: RequestInit | undefined): boolean {
  const method = String(init?.method ?? (typeof Request !== "undefined" && input instanceof Request
    ? input.method : "GET")).toUpperCase();
  if (method !== "POST") return false;
  const headers = init?.headers ?? (typeof Request !== "undefined" && input instanceof Request ? input.headers : undefined);
  if (!headers) return false;
  if (typeof Headers !== "undefined" && headers instanceof Headers) return headers.has("next-action");
  if (Array.isArray(headers)) return headers.some(([k]) => k.toLowerCase() === "next-action");
  return Object.keys(headers).some((k) => k.toLowerCase() === "next-action");
}

/** Wrap the current fetch (once per fetch function) so its writes end the kept answers. */
export function watchWrites(): void {
  if (typeof window === "undefined" || typeof globalThis.fetch !== "function") return;
  const current = globalThis.fetch as Fetch;
  if (current.__bossPxWrites) return;
  const watched: Fetch = Object.assign(async (input: RequestInfo | URL, init?: RequestInit) => {
    // A READ SERVER ACTION is a POST too: claimed at its start (see `asReadAction`), it ends nothing.
    const read = isServerAction(input, init) && claimRead();
    const response = await current.call(globalThis, input, init);
    try {
      if (!read && endsKeptAnswers(input, init, response)) pxChanged();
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
export function setPxCacheScope(next: string | null): void {
  if (next === scope) return;
  // Signed out, or someone else signed in: what the last person read leaves this tab, at rest too.
  if (scope !== null) {
    memory.clear();
    dropKept();
  } else if (next !== null) {
    dropKept(`${PREFIX}${next}:`);   // another person's, left in this tab: never theirs to see
  }
  scope = next;
}

/** Sign-out: empty this tab's kept reads before leaving (components/identity/account-menu). */
export function dropPxKept(): void {
  memory.clear();
  dropKept();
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
  readClaims = 0;
  writesCalling = 0;
  order = 0;
  changedAt = 0;
}
