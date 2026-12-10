/**
 * A SOFT MOVE NEVER BECOMES A PAGE LOAD OVER ONE BAD ANSWER (1.4.1-pre: moves #6 and #25 loaded
 * the page mid-move, 2.7 s after the press, not the 20 s watchdog).
 *
 * Next's router turns a navigation into a full page load whenever the answer to its RSC request
 * is not a clean one (next/dist/client/components/router-reducer/fetch-server-response.js): the
 * request failed, the status is not 2xx, or the body is not a flight payload. On a busy install a
 * single such answer — a dropped connection, a 502/503/504 from a proxy, the server restarting —
 * threw away the page the person was on.
 *
 * The console's fetch wrapper (lib/px-cache.ts) sends every RSC request (not a prefetch: Next
 * handles a failed prefetch itself) through `fetchRsc`:
 *
 *   * a TRANSIENT failure (the request rejected, or 502/503/504) that came back quickly is asked
 *     ONCE more after RSC_RETRY_MS; one that took longer than RSC_NO_RETRY_AFTER_MS is a stall
 *     and is not (retries never stack behind a stall). Only then does Next get the failure;
 *   * every answer that would make Next load the page is RECORDED (`boss.navfail` in this tab's
 *     sessionStorage: path, status, content type, whether it was retried) and, on the page that
 *     loads next, published as `window.__bossHardNav` — so the measurement says which it was.
 *
 * Never a retry of an aborted request (Next aborts its own superseded ones) or of a 4xx (an
 * answer, not a failure).
 */

export const RSC_RETRY_MS = 1_000;
/** An attempt that took longer than this is a stall, not a blip: it is not asked again (the
 *  retry would wait behind the same stall; #519 measured 5 RSC GETs of 4-8 s on one move). */
export const RSC_NO_RETRY_AFTER_MS = 3_000;
const TRANSIENT = new Set([502, 503, 504]);
const RECORD_KEY = "boss.navfail";
const FLIGHT = "text/x-component";

type Fetch = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;

export type NavFailure = {
  path: string; status: number | null; contentType: string | null; error: string | null;
  retried: boolean; at: number;
};

function pathOf(input: RequestInfo | URL): string {
  try {
    const raw = typeof input === "string" ? input : input instanceof URL ? input.href : (input as Request).url;
    const u = new URL(raw, typeof window !== "undefined" ? window.location.href : "http://console.invalid/");
    u.searchParams.delete("_rsc");
    return `${u.pathname}${u.search}`;
  } catch { return "?"; }
}

function aborted(init: RequestInit | undefined, error: unknown): boolean {
  return Boolean(init?.signal?.aborted) || (error instanceof Error && error.name === "AbortError");
}

/** Would Next load the page over this answer? */
export function wouldLoadPage(r: Response): boolean {
  return !r.ok || !r.body || !(r.headers.get("content-type") ?? "").startsWith(FLIGHT);
}

function record(f: NavFailure): void {
  try { window.sessionStorage.setItem(RECORD_KEY, JSON.stringify(f)); } catch { /* storage refused */ }
}

/** The page that loaded after a failed answer: what it was (and forget it). */
export function takeNavFailure(): NavFailure | null {
  try {
    const raw = window.sessionStorage.getItem(RECORD_KEY);
    if (!raw) return null;
    window.sessionStorage.removeItem(RECORD_KEY);
    return JSON.parse(raw) as NavFailure;
  } catch { return null; }
}

const wait = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

/** An RSC request, asked once more over a transient failure. */
export async function fetchRsc(send: Fetch, input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  // Only the router's page reads: a GET is safe to ask twice; anything else is passed on as is.
  const method = String(init?.method ?? (typeof Request !== "undefined" && input instanceof Request ? input.method : "GET")).toUpperCase();
  if (method !== "GET") return send(input, init);
  const once = async (): Promise<{ r: Response | null; e: unknown }> => {
    try { return { r: await send(input, init), e: null }; } catch (e) { return { r: null, e }; }
  };
  const started = Date.now();
  let first = await once();
  if (first.e && aborted(init, first.e)) throw first.e;
  const took = Date.now() - started;
  const transient = (x: { r: Response | null; e: unknown }) => x.r === null || TRANSIENT.has(x.r.status);
  let retried = false;
  if (transient(first) && took <= RSC_NO_RETRY_AFTER_MS) {
    retried = true;
    await wait(RSC_RETRY_MS);
    if (init?.signal?.aborted) { if (first.e) throw first.e; return first.r!; }
    first = await once();
    if (first.e && aborted(init, first.e)) throw first.e;
  }
  if (first.r === null || wouldLoadPage(first.r)) {
    record({
      path: pathOf(input), status: first.r?.status ?? null,
      contentType: first.r?.headers.get("content-type") ?? null,
      error: first.e ? String((first.e as Error)?.name ?? first.e) : null, retried, at: Date.now(),
    });
  }
  if (first.r === null) throw first.e;
  return first.r;
}
