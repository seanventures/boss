/**
 * AN AREA'S READS START WITH THE PRESS, NOT AFTER THE RENDER (release re-measure, 2026-12-09).
 *
 * A rail move to an area not on the page was two round trips in a row: the server render (about
 * 0.75 s with the API idle) and only after it committed, the area's own reads from the browser
 * (Activity's histogram, facets and list: first useful 1736 ms; Workflows' six views: 2905 ms).
 * Areas already on the page show in 22-41 ms.
 *
 * So the browser remembers which reads each area makes as it opens, and asks them again the
 * moment the area is asked for (the press, or a rest on its rail item), alongside the router's
 * request. When the area mounts and asks, its fetch is answered from that request — already
 * landed, or still on its way — instead of starting a new one. One place, under every way the
 * console reads (px-cache, usePolled, usePolledRead, useLiveRefetch, a panel's own fetch): the
 * fetch wrapper in lib/px-cache.ts.
 *
 *   * LEARNED, NOT LISTED: the same-origin GETs an area makes in the LEARN_WINDOW_MS after it
 *     lands (newest kept, at most MAX_PER_AREA), with the project id as a placeholder so another
 *     project's visit is warmed too. Kept per signed-in person (localStorage), never a response.
 *   * A WARMED ANSWER IS USED ONCE, within WARM_TTL_MS, by a plain GET of exactly that URL (no
 *     body, no If-None-Match, not the router's). Anything else is fetched as before. A write
 *     (px-cache's change epoch) drops every warmed answer: none outlives what it describes.
 *   * Never ahead of the router: the shell pushes first, then warms (a browser gives the host
 *     six connections, and the render is what the person waits on first).
 *
 * Pure apart from the injected fetch and storage, so it is tested for real
 * (tests/an-areas-reads-start-with-the-press.test.ts).
 */

export const LEARN_WINDOW_MS = 4_000;
export const MAX_PER_AREA = 10;
export const WARM_TTL_MS = 15_000;
/** Warming requests in flight at once: warming never holds more than these of the browser's six
 *  connections to the host (#511): with the event stream holding one, a navigation always has at
 *  least two. */
export const MAX_WARM_IN_FLIGHT = 3;
/** Warmed answers held in memory, in all. */
export const MAX_WARM_BYTES = 2 * 1024 * 1024;
/** The init flag a warming request carries (the fetch wrapper passes it straight through). */
export const WARM_MARK = "__bossWarm";

const STORE_PREFIX = "boss.warm1:";
const PROJECT = "{p}";

type Fetch = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;

let scope: string | null = null;
let learned: Record<string, string[]> | null = null;
let recording: { area: string; project: string | null; until: number; urls: string[] } | null = null;
/** A warmed answer, READ WHOLE as it arrives: an unread body keeps its connection (the browser
 *  holds the socket while the stream waits for a reader), and a warmed answer may never be taken. */
type Buffered = { status: number; statusText: string; headers: [string, string][]; body: ArrayBuffer | null };
type Entry = {
  url: string; at: number; area: string; template: string; pressed: boolean;
  state: "queued" | "flying" | "done";
  abort: AbortController | null;
  p: Promise<Buffered | null>;
  settle: (b: Buffered | null) => void;
  bytes: number;
  /** Discarded (dropped, expired, over budget): never served. */
  dropped: boolean;
  /** Handed to the area's fetch: its bytes are the area's now, not the warm budget's. */
  taken: boolean;
};
const warm = new Map<string, Entry>();
const queue: Entry[] = [];
let flyingNow = 0;
let bytesHeld = 0;
let fetcherNow: Fetch | null = null;
let now: () => number = () => Date.now();
let warmedCount = 0;
let servedCount = 0;

function store(): Storage | null {
  try { return typeof window !== "undefined" ? window.localStorage : null; } catch { return null; }
}

function load(): Record<string, string[]> {
  if (learned) return learned;
  learned = {};
  if (!scope) return learned;
  try {
    const raw = store()?.getItem(`${STORE_PREFIX}${scope}`);
    const parsed = raw ? JSON.parse(raw) : null;
    if (parsed && typeof parsed === "object") {
      for (const [k, v] of Object.entries(parsed)) {
        if (Array.isArray(v)) learned[k] = v.filter((u): u is string => typeof u === "string").slice(-MAX_PER_AREA);
      }
    }
  } catch { /* unreadable: start empty */ }
  return learned;
}

function save(): void {
  if (!scope || !learned) return;
  try { store()?.setItem(`${STORE_PREFIX}${scope}`, JSON.stringify(learned)); } catch { /* full or refused */ }
}

/** How long each learned read took last time (ms), so the slowest is asked first: with at most
 *  MAX_WARM_IN_FLIGHT at once, the one the area waits on longest must not wait in the queue. */
let durations: Record<string, number> | null = null;
/** Per learned read: how often it was warmed for a press, and how often the area then took it
 *  (1.4.1-pre: 0 of 10 taken on Workflows, 0 of 6 on Activity — reads competing with the render
 *  they were meant to speed up, on a one-worker API). */
let tally: Record<string, { w: number; t: number }> | null = null;
function loadTally(): Record<string, { w: number; t: number }> {
  if (tally) return tally;
  tally = {};
  if (!scope) return tally;
  try {
    const parsed = JSON.parse(store()?.getItem(`${STORE_PREFIX}${scope}~tally`) ?? "null");
    if (parsed && typeof parsed === "object") {
      for (const [k, v] of Object.entries(parsed as Record<string, { w?: unknown; t?: unknown }>)) {
        if (v && typeof v.w === "number" && typeof v.t === "number") tally[k] = { w: v.w, t: v.t };
      }
    }
  } catch { /* unreadable */ }
  return tally;
}
function saveTally(): void {
  if (!scope || !tally) return;
  try { store()?.setItem(`${STORE_PREFIX}${scope}~tally`, JSON.stringify(tally)); } catch { /* full */ }
}
/** Warmed at least this many times before its record decides. */
export const WARM_TRIAL = 3;
/** Taken at least this share of the times it was warmed, or it is no longer warmed. */
export const WARM_MIN_TAKEN = 0.5;
/** Whether a learned read is worth warming: on trial, or taken often enough. */
export function worthWarming(template: string): boolean {
  const r = loadTally()[template];
  return !r || r.w < WARM_TRIAL || r.t / r.w >= WARM_MIN_TAKEN;
}
function loadMs(): Record<string, number> {
  if (durations) return durations;
  durations = {};
  if (!scope) return durations;
  try {
    const parsed = JSON.parse(store()?.getItem(`${STORE_PREFIX}${scope}~ms`) ?? "null");
    if (parsed && typeof parsed === "object") {
      for (const [k, v] of Object.entries(parsed)) if (typeof v === "number") durations[k] = v;
    }
  } catch { /* unreadable */ }
  return durations;
}

/** The wrapper's note when a read it passed on has answered (a learned one's time is kept). */
export function noteReadTook(input: RequestInfo | URL, init: RequestInit | undefined, ms: number): void {
  if (!scope && !learned) return;
  const key = readKey(input, init);
  if (!key) return;
  const all = load();
  const ms0 = loadMs();
  let hit = false;
  for (const list of Object.values(all)) {
    for (const t of list) {
      // The project placeholder matches any value there.
      const re = new RegExp(`^${t.split(PROJECT).map(escapeRe).join("[^&/?#]+")}$`);
      if (re.test(key)) { ms0[t] = Math.round(ms); hit = true; }
    }
  }
  if (!hit || !scope) return;
  const keep = new Set(Object.values(all).flat());
  for (const k of Object.keys(ms0)) if (!keep.has(k)) delete ms0[k];
  try { store()?.setItem(`${STORE_PREFIX}${scope}~ms`, JSON.stringify(ms0)); } catch { /* full */ }
}

/** Who is signed in (lib/px-cache.ts setPxCacheScope): what was learned is theirs. */
export function setWarmScope(next: string | null): void {
  if (next === scope) return;
  // What one person's areas read (project and run ids, a search's `q=`) leaves with them, at
  // rest too, the way their drafts do (lib/px-cache.ts setPxCacheScope).
  if (scope !== null) dropLearned(); else if (next !== null) dropLearned(`${STORE_PREFIX}${next}`);
  scope = next;
  learned = null;
  durations = null;
  tally = null;
  lastVisit = null;
  recording = null;
  dropWarm();
}

/** Forget every person's learned reads in this browser (sign-out), or all but `keep`'s. */
export function dropLearned(keep?: string): void {
  const st = store();
  if (!st) return;
  try {
    for (let i = st.length - 1; i >= 0; i -= 1) {
      const k = st.key(i);
      if (k && k.startsWith(STORE_PREFIX) && k !== keep && k !== `${keep}~ms` && k !== `${keep}~tally` && k !== `${keep}~last`) st.removeItem(k);
    }
  } catch { /* storage refused */ }
  if (!keep) { learned = null; durations = null; tally = null; lastVisit = null; }
}

/** A same-origin GET path+query, or null when this request is not one to learn or serve. */
function readKey(input: RequestInfo | URL, init?: RequestInit): string | null {
  try {
    const method = String(init?.method ?? (typeof Request !== "undefined" && input instanceof Request ? input.method : "GET")).toUpperCase();
    if (method !== "GET" || init?.body) return null;
    const raw = typeof input === "string" ? input : input instanceof URL ? input.href : (input as Request).url;
    const base = typeof window !== "undefined" ? window.location.href : "http://console.invalid/";
    const url = new URL(raw, base);
    if (url.origin !== new URL(base).origin) return null;
    if (!url.pathname.startsWith("/api/") && !url.pathname.startsWith("/v1/")) return null;
    if (url.pathname.startsWith("/api/events/") || url.pathname.startsWith("/api/preview-logs")) return null;
    const h = new Headers((init?.headers as HeadersInit | undefined) ?? (input instanceof Request ? input.headers : undefined));
    if (h.has("if-none-match") || h.has("rsc") || h.has("next-router-prefetch") || h.has("range")) return null;
    if ((h.get("accept") ?? "").includes("event-stream")) return null;   // a stream (lib/long-lived.ts)
    return `${url.pathname}${url.search}`;
  } catch {
    return null;
  }
}

function escapeRe(s: string): string { return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }

/** The project id as a placeholder, where it is a whole token (`helpdesk` in `helpdesk-laptop`
 *  is not one). */
export function templateOf(url: string, project: string | null): string {
  if (!project) return url;
  const enc = encodeURIComponent(project);
  return url.replace(new RegExp(`(^|[=/])${escapeRe(enc)}(?=$|[&/?#])`, "g"), `$1${PROJECT}`);
}

export function urlFrom(template: string, project: string | null): string | null {
  if (!template.includes(PROJECT)) return template;
  return project ? template.split(PROJECT).join(encodeURIComponent(project)) : null;
}

/** WHAT EACH AREA READ ON ITS LAST VISIT, plainly (#519: 10 warmed, 0 taken on Workflows; 8 and 0
 *  on Govern — reads learned once, never asked that way again, warmed on every press). Only these
 *  are warmed at the next press: a read the area made (or took warmed) when it last opened. */
let lastVisit: Record<string, string[]> | null = null;
function loadLast(): Record<string, string[]> {
  if (lastVisit) return lastVisit;
  lastVisit = {};
  if (!scope) return lastVisit;
  try {
    const parsed = JSON.parse(store()?.getItem(`${STORE_PREFIX}${scope}~last`) ?? "null");
    if (parsed && typeof parsed === "object") {
      for (const [k, v] of Object.entries(parsed)) if (Array.isArray(v)) lastVisit[k] = v.filter((x): x is string => typeof x === "string");
    }
  } catch { /* unreadable */ }
  return lastVisit;
}
function saveLast(): void {
  if (!scope || !lastVisit) return;
  try { store()?.setItem(`${STORE_PREFIX}${scope}~last`, JSON.stringify(lastVisit)); } catch { /* full */ }
}
function sawOnVisit(area: string, template: string): void {
  const all = loadLast();
  const list = all[area] ?? (all[area] = []);
  if (!list.includes(template)) { list.push(template); saveLast(); }
}
/** The reads the area made, plainly, on its last visit (tests, diagnostics). */
export function lastVisitReads(area: string): string[] { return [...(loadLast()[area] ?? [])]; }

/** The area landed: learn what it reads in the next LEARN_WINDOW_MS. This visit's reads replace the
 *  last visit's. */
export function learnArea(area: string, project: string | null): void {
  finishLearning();
  recording = { area, project, until: now() + LEARN_WINDOW_MS, urls: [] };
  const all = loadLast();
  all[area] = [];
  saveLast();
}

/** Close the window. */
export function finishLearning(): void {
  recording = null;
}

/** What the fetch wrapper calls for every request it passes on (not a warmed one): a read made in
 *  the window joins the area's list at once (newest kept), so a press moments later warms it. */
export function noteRead(input: RequestInfo | URL, init?: RequestInit): void {
  const r = recording;
  if (!r) return;
  if (now() > r.until) { finishLearning(); return; }
  if ((init as Record<string, unknown> | undefined)?.[WARM_MARK]) return;
  const key = readKey(input, init);
  if (!key || r.urls.includes(key)) return;
  r.urls.push(key);
  const all = load();
  const t = templateOf(key, r.project);
  sawOnVisit(r.area, t);
  const seen = (all[r.area] ?? []).filter((u) => u !== t);
  seen.push(t);
  all[r.area] = seen.slice(-MAX_PER_AREA);
  save();
}

/** The areas' learned reads (tests, diagnostics). */
export function learnedReads(area: string): string[] {
  return [...(load()[area] ?? [])];
}

/** Ask an area's learned reads now (the press, a rest on its rail item). `fetcher` is the page's
 *  fetch (through every wrapper, so the read gate still judges each one). Returns how many. */
export function warmArea(area: string, project: string | null, fetcher: Fetch,
                         how: "press" | "dwell" = "press"): number {
  sweep();
  fetcherNow = fetcher;
  const ms = loadMs();
  const list = [...(load()[area] ?? [])].sort((a, b) => (ms[b] ?? 0) - (ms[a] ?? 0));
  let n = 0;
  for (const t of list) {
    const url = urlFrom(t, project);
    if (!url) continue;
    const have = warm.get(url);
    if (have && now() - have.at < WARM_TTL_MS) { if (how === "press") have.pressed = true; continue; }
    // A read the area rarely takes is not asked for: on one worker it competes with the render.
    if (!worthWarming(t)) continue;
    // Only what the area read on its last visit (a read learned long ago, asked differently now —
    // conditionally, with other params — would only compete with the render).
    if (!(loadLast()[area] ?? []).includes(t)) continue;
    if (have) discard(have);
    let settle: (b: Buffered | null) => void = () => {};
    const p = new Promise<Buffered | null>((r) => { settle = r; });
    const e: Entry = { url, at: now(), area, template: t, pressed: how === "press", state: "queued",
                       abort: null, p, settle, bytes: 0, dropped: false, taken: false };
    warm.set(url, e);
    queue.push(e);
    warmedCount += 1;
    n += 1;
  }
  pump();
  return n;
}

const NULL_BODY = new Set([101, 204, 205, 304]);

/** Start queued warms while fewer than MAX_WARM_IN_FLIGHT fly and the byte budget allows. */
function pump(): void {
  while (flyingNow < MAX_WARM_IN_FLIGHT && queue.length && bytesHeld < MAX_WARM_BYTES) {
    const e = queue.shift()!;
    if (warm.get(e.url) !== e || e.state !== "queued") continue;
    const fetcher = fetcherNow;
    if (!fetcher) { discard(e); continue; }
    e.state = "flying";
    e.abort = typeof AbortController === "function" ? new AbortController() : null;
    flyingNow += 1;
    let p: Promise<Response>;
    try {
      p = fetcher(e.url, { cache: "no-store", credentials: "same-origin", signal: e.abort?.signal,
                           [WARM_MARK]: true } as RequestInit);
    } catch {
      flyingNow -= 1;
      discard(e);
      continue;
    }
    void p.then(async (r) => {
      // Read whole at once: the connection goes back to the pool now, taken or not.
      const body = NULL_BODY.has(r.status) ? null : await r.arrayBuffer();
      return { status: r.status, statusText: r.statusText, headers: [...r.headers.entries()], body } as Buffered;
    }).then((b) => {
      flyingNow -= 1;
      if (e.dropped) { e.settle(null); pump(); return; }   // dropped meanwhile
      e.state = "done";
      if (!e.taken) {
        e.bytes = b.body?.byteLength ?? 0;
        bytesHeld += e.bytes;
        // Over the budget: this answer goes, and nothing still queued is asked for.
        if (bytesHeld > MAX_WARM_BYTES) { discard(e); for (const q of queue.splice(0)) discard(q); pump(); return; }
      }
      e.settle(b);
      pump();
    }, () => {
      flyingNow -= 1;
      discard(e);
      e.settle(null);
      pump();
    });
  }
  // Over the byte budget: what is still queued is not asked for.
  if (bytesHeld >= MAX_WARM_BYTES) for (const e of queue.splice(0)) discard(e);
}

/** Forget an entry: a flying request is cancelled, a buffered body released. */
function discard(e: Entry): void {
  if (e.dropped) return;
  e.dropped = true;
  if (warm.get(e.url) === e) warm.delete(e.url);
  const i = queue.indexOf(e);
  if (i >= 0) queue.splice(i, 1);
  if (e.state === "flying") { try { e.abort?.abort(); } catch { /* gone */ } }
  if (e.state === "done") { bytesHeld = Math.max(0, bytesHeld - e.bytes); e.bytes = 0; }
  if (e.state !== "flying") { e.settle(null); e.state = "done"; }
}

/** A warmed read nobody took within WARM_TTL_MS was not one the area makes as it opens (a
 *  shell-wide read that happened to fall in the window, a panel the area no longer shows) — when
 *  the area was opened (pressed), not only pointed at: it is
 *  forgotten, so the next press does not ask for it again. */
function sweep(): void {
  for (const [url, w] of warm) {
    if (now() - w.at <= WARM_TTL_MS) continue;
    discard(w);
    // Only when the area WAS opened: a rest on its rail item that led nowhere says nothing.
    if (w.pressed) record(w.template, false);
  }
}

/** One trial of a learned read: warmed for a press, and taken by the area or not. */
function record(template: string, taken: boolean): void {
  const all = loadTally();
  const r = all[template] ?? { w: 0, t: 0 };
  r.w += 1;
  if (taken) r.t += 1;
  // Recent behaviour counts most: halve old records so a read the area starts using again recovers.
  if (r.w > 20) { r.w = Math.ceil(r.w / 2); r.t = Math.floor(r.t / 2); }
  all[template] = r;
  saveTally();
}

/** The fetch wrapper's question: is there a warmed answer for this request? Used once. */
export function takeWarm(input: RequestInfo | URL, init?: RequestInit): Promise<Response> | null {
  if (!warm.size) return null;
  if ((init as Record<string, unknown> | undefined)?.[WARM_MARK]) return null;
  const key = readKey(input, init);
  if (!key) return null;
  const hit = warm.get(key);
  if (!hit) return null;
  // Not started yet: the area asks for itself, now.
  if (hit.state === "queued" || now() - hit.at > WARM_TTL_MS) { discard(hit); return null; }
  warm.delete(key);
  servedCount += 1;
  hit.taken = true;
  // Taken: the area still reads it this way. It counts for the next press like a read it made.
  if (recording && recording.area === hit.area && now() <= recording.until) sawOnVisit(hit.area, hit.template);
  if (hit.pressed) record(hit.template, true);
  if (hit.bytes) { bytesHeld = Math.max(0, bytesHeld - hit.bytes); hit.bytes = 0; }
  return hit.p.then((b) => {
    if (!b) throw new Error("warm read dropped");
    return new Response(b.body === null ? null : b.body.slice(0), {
      status: b.status, statusText: b.statusText, headers: b.headers });
  });
}

/** Whether a request is a warming one (the wrapper passes it on untouched and uncounted). */
export function isWarming(init?: RequestInit): boolean {
  return Boolean((init as Record<string, unknown> | undefined)?.[WARM_MARK]);
}

/** Something changed (a write): no warmed answer outlives it. */
export function dropWarm(): void {
  for (const e of [...warm.values()]) discard(e);
  queue.length = 0;
}

export function warmStats(): { warmed: number; served: number; pending: number; flying: number; bytes: number } {
  return { warmed: warmedCount, served: servedCount, pending: warm.size, flying: flyingNow, bytes: bytesHeld };
}

/** Tests: a clock, and forget everything. */
export function resetWarmForTests(clock?: () => number): void {
  now = clock ?? (() => Date.now());
  scope = null;
  learned = null;
  durations = null;
  tally = null;
  lastVisit = null;
  recording = null;
  dropWarm();
  flyingNow = 0;
  bytesHeld = 0;
  fetcherNow = null;
  warmedCount = 0;
  servedCount = 0;
}
