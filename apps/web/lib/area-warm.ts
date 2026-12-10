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
/** The init flag a warming request carries (the fetch wrapper passes it straight through). */
export const WARM_MARK = "__bossWarm";

const STORE_PREFIX = "boss.warm1:";
const PROJECT = "{p}";

type Fetch = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;

let scope: string | null = null;
let learned: Record<string, string[]> | null = null;
let recording: { area: string; project: string | null; until: number; urls: string[] } | null = null;
const warm = new Map<string, { at: number; p: Promise<Response>; area: string; template: string; pressed: boolean }>();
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

/** Who is signed in (lib/px-cache.ts setPxCacheScope): what was learned is theirs. */
export function setWarmScope(next: string | null): void {
  if (next === scope) return;
  scope = next;
  learned = null;
  recording = null;
  warm.clear();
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

/** The area landed: learn what it reads in the next LEARN_WINDOW_MS. */
export function learnArea(area: string, project: string | null): void {
  finishLearning();
  recording = { area, project, until: now() + LEARN_WINDOW_MS, urls: [] };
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
  const list = load()[area] ?? [];
  let n = 0;
  for (const t of list) {
    const url = urlFrom(t, project);
    if (!url) continue;
    const have = warm.get(url);
    if (have && now() - have.at < WARM_TTL_MS) { if (how === "press") have.pressed = true; continue; }
    let p: Promise<Response>;
    try {
      p = fetcher(url, { cache: "no-store", credentials: "same-origin", [WARM_MARK]: true } as RequestInit);
    } catch { continue; }
    p.catch(() => { if (warm.get(url)?.p === p) warm.delete(url); });
    warm.set(url, { at: now(), p, area, template: t, pressed: how === "press" });
    warmedCount += 1;
    n += 1;
  }
  return n;
}

/** A warmed read nobody took within WARM_TTL_MS was not one the area makes as it opens (a
 *  shell-wide read that happened to fall in the window, a panel the area no longer shows) — when
 *  the area was opened (pressed), not only pointed at: it is
 *  forgotten, so the next press does not ask for it again. */
function sweep(): void {
  for (const [url, w] of warm) {
    if (now() - w.at <= WARM_TTL_MS) continue;
    warm.delete(url);
    // Only when the area WAS opened: a rest on its rail item that led nowhere says nothing.
    if (!w.pressed) continue;
    const all = load();
    const list = all[w.area];
    if (list?.includes(w.template)) {
      all[w.area] = list.filter((t) => t !== w.template);
      save();
    }
  }
}

/** The fetch wrapper's question: is there a warmed answer for this request? Used once. */
export function takeWarm(input: RequestInfo | URL, init?: RequestInit): Promise<Response> | null {
  if (!warm.size) return null;
  if ((init as Record<string, unknown> | undefined)?.[WARM_MARK]) return null;
  const key = readKey(input, init);
  if (!key) return null;
  const hit = warm.get(key);
  if (!hit) return null;
  warm.delete(key);
  if (now() - hit.at > WARM_TTL_MS) return null;
  servedCount += 1;
  return hit.p.then((r) => r.clone());
}

/** Whether a request is a warming one (the wrapper passes it on untouched and uncounted). */
export function isWarming(init?: RequestInit): boolean {
  return Boolean((init as Record<string, unknown> | undefined)?.[WARM_MARK]);
}

/** Something changed (a write): no warmed answer outlives it. */
export function dropWarm(): void {
  warm.clear();
}

export function warmStats(): { warmed: number; served: number; pending: number } {
  return { warmed: warmedCount, served: servedCount, pending: warm.size };
}

/** Tests: a clock, and forget everything. */
export function resetWarmForTests(clock?: () => number): void {
  now = clock ?? (() => Date.now());
  scope = null;
  learned = null;
  recording = null;
  warm.clear();
  warmedCount = 0;
  servedCount = 0;
}
