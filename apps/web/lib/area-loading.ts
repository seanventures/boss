/**
 * WHICH AREAS THE SERVER RENDERS: the one asked for, plus the ones this session has opened.
 *
 * The trade has swung twice, and both ends were reported as unusable:
 *
 *   * Every area on every load (shows() === true): 8.3 MB and 6-9 s for the first paint, and
 *     every auto-refresh repeated it. An operator's laptop heated up on a video call.
 *   * One area per request: 25-235 KB, but every rail click became a server round trip and a
 *     full React teardown — "it is taking really really horrible time to load".
 *
 * Neither is necessary. The first full load renders ONLY the requested area, so the first
 * paint is one area's worth. Opening another area for the first time adds it to a session
 * cookie and refreshes; the server then renders every area this session has opened, at the
 * same positions in the tree, so the ones already on screen are updated rather than remounted.
 * After that first visit a click is the old pure CSS reveal — no fetch, no mount. The shell
 * shows a real loading state for the first visit (ConsoleShell, `area-loading`).
 *
 * Pure, so the rule is testable without a server.
 */

export const LOADED_AREAS_COOKIE = "boss_areas";
/** One area the shell asks the next render to draw in full although the URL names another (the
 *  draft-keeping refresh: ConsoleShell ensureLoaded). Cleared once that area is on the page. */
export const FULL_AREA_COOKIE = "boss_area_full";

/** Area ids are short snake/kebab words. Anything else in the cookie is ignored. */
const AREA_ID = /^[a-z][a-z0-9_-]{0,39}$/;
/** More than every area there is; a bound so a forged cookie cannot ask for a thousand. */
const MAX_AREAS = 64;

export function parseLoadedAreas(raw: string | null | undefined): string[] {
  if (!raw) return [];
  let decoded = raw;
  try {
    decoded = decodeURIComponent(raw);
  } catch {
    /* a malformed escape is just ignored below */
  }
  const out: string[] = [];
  for (const part of decoded.split(/[,\s]+/)) {
    if (AREA_ID.test(part) && !out.includes(part)) out.push(part);
    if (out.length >= MAX_AREAS) break;
  }
  return out;
}

/**
 * WHICH AREAS THE SESSION KEEPS RENDERED, BY WHAT THEY COST (release measurement, 2026-12-10).
 *
 * The cookie used to only grow: with every area named, the Command Center's document was 6.4 MB
 * and took 7.2 s, and each of those areas re-read everything on a project switch. #507 capped it
 * at the last 3 areas, and soft moves did not add to it at all, so nearly every rail move paid a
 * server render (Agent Studio 3.8 s, Projects 6.2 s; p50 1.7 s over 30 moves).
 *
 * An area does not cost what another does. Measured HTML above the shell (~80 KB) per area on
 * the laptop install (AREA_WEIGHT_KB): five areas are 120-410 KB and read on the server; most are
 * 1-20 KB and read nothing there (their panels read in the browser, once on screen). So the
 * session keeps, newest first:
 *
 *   * the newest KEPT_ALWAYS whatever they cost (the area being left, which may hold a draft),
 *   * then at most KEPT_HEAVY areas whose server render reads (SERVER_FED_AREAS), within
 *     KEPT_BUDGET_KB of their HTML (the asked-for area comes on top),
 *   * and areas that read nothing on the server (1-20 KB each) freely, up to KEPT_MAX in all.
 *
 * Measured worst case: the largest asked-for area (410 KB) + two heavy kept (747 KB) + every
 * light area (~70 KB) + the shell (~80 KB) is ~1.3 MB; a typical page stays under 1 MB.
 *
 * `keptAreas` is the one rule: the shell writes the cookie with it (cookieWith) and the server
 * renders with it (areasToRender), so the areas the client believes are on the page are the
 * ones the server renders (tests/a-soft-move-always-lands.test.tsx).
 */

/** HTML each area adds to the document, KB (laptop install, 2026-12-10, project helpdesk). */
export const AREA_WEIGHT_KB: Readonly<Record<string, number>> = {
  decisions: 410, overview: 337, org: 209, ops: 203, workforce: 138, meetings: 120, code_tasks: 87,
  activity: 19, skills: 12, agent: 6, discovery: 5, observability: 5, infra: 4, budget: 4,
  projects: 3, agent_ops: 3, project: 1, delivery_workflows: 1, self_fixes: 1, setup: 1,
  knowledge: 0,
};
/** An area nobody measured counts as a heavy one. */
export const UNMEASURED_KB = 150;
/** HTML the kept server-fed areas may add (beyond the newest KEPT_ALWAYS). */
export const KEPT_BUDGET_KB = 600;
/** Kept areas whose server render reads (each costs its reads again on every render). */
export const KEPT_HEAVY = 2;
/** Kept areas in all. */
export const KEPT_MAX = 16;
/** The newest this many are kept whatever they cost (a draft's area is pinned newest). */
export const KEPT_ALWAYS = 2;
/** @deprecated the cap is by cost now (keptAreas); kept for callers that only need "a few". */
export const KEPT_AREAS = KEPT_HEAVY;

/**
 * AREAS WHOSE SERVER RENDER READS: page.tsx fetches for them before it renders
 * (`needs(...)` / `shows(...)` ahead of the JSX). tests/a-soft-move-always-lands.test.tsx reads
 * page.tsx and fails when an area starts reading there without being named here.
 */
export const SERVER_FED_AREAS: readonly string[] = [
  "agent", "capabilities", "code_tasks", "comms", "dashboard", "decisions", "discovery",
  "enterprise", "github", "health", "meetings", "ops", "org", "overview", "portfolio",
  "reports", "sandboxes", "shepherd", "skills", "work", "workforce",
  // Not "reliability": Reliability and AI SRE folded into Health & Reports (BOSSAPP-1678); both
  // ids are aliases that land on "health" (legacy-areas.ts), which is the area that reads.
];

export function areaWeightKb(area: string): number {
  return AREA_WEIGHT_KB[area] ?? UNMEASURED_KB;
}

/** The areas kept from `areas` (oldest first, newest last), in the same order: newest first
 *  until a bound is reached. Client-fed areas are in every render and take no place. */
export function keptAreas(areas: readonly string[], besides?: string): string[] {
  const out: string[] = [];
  let heavy = 0;
  let kb = 0;
  for (let i = areas.length - 1; i >= 0; i -= 1) {
    const a = areas[i];
    if (a === besides || CLIENT_FED_AREAS.includes(a) || out.includes(a)) continue;
    if (out.length >= KEPT_MAX) break;
    const isHeavy = SERVER_FED_AREAS.includes(a);
    const w = areaWeightKb(a);
    // The newest KEPT_ALWAYS are kept whatever they weigh: the area being left (it may hold a
    // draft: ConsoleShell pins draft areas newest) and the one before it.
    const always = out.length < KEPT_ALWAYS;
    // An area that reads nothing on the server (1-20 KB) is kept freely; one that reads is
    // bounded by count and by HTML.
    if (isHeavy && !always && (heavy >= KEPT_HEAVY || kb + w > KEPT_BUDGET_KB)) continue;
    if (isHeavy) { heavy += 1; kb += w; }
    out.unshift(a);
  }
  return out;
}

/** The cookie value with `area` added as the most recent, pruned by keptAreas. */
export function cookieWith(raw: string | null | undefined, area: string): string {
  // A client-fed area is in every render already: it never takes one of the kept places.
  const areas = parseLoadedAreas(raw).filter((a) => a !== area && !CLIENT_FED_AREAS.includes(a));
  if (AREA_ID.test(area) && !CLIENT_FED_AREAS.includes(area)) areas.push(area);
  return keptAreas(areas).join(",");
}

/**
 * The areas this render includes.
 *
 * `fullDocument` is a browser load or reload (not a router refresh, a soft navigation or a
 * server action's re-render): it renders the requested area alone, so the first paint is
 * fast however many areas an earlier tab opened. Everything else renders what the session
 * has opened, so a refresh never unmounts an area the operator already has on screen.
 */
/**
 * AREAS THE SERVER FETCHES NOTHING FOR: each reads its own views in the browser, only once it is
 * on screen (the Knowledge Graph: lib/kg-view.ts, useOnScreen). Rendering them costs the server
 * nothing, so they are in every render and opening one is the CSS reveal — never the
 * whole-page round trip that held NorthPeak Bank's graph on "Loading Knowledge Graph…" for ~20 s
 * while every other opened area's feeds were fetched again (tester round 2).
 */
export const CLIENT_FED_AREAS: readonly string[] = ["knowledge"];

export function areasToRender(input: {
  requested: string;
  cookie: string | null | undefined;
  fullDocument: boolean;
}): Set<string> {
  const requested = AREA_ID.test(input.requested) ? input.requested : "overview";
  if (input.fullDocument) return new Set([requested, ...CLIENT_FED_AREAS]);
  // The same rule the shell writes the cookie with (a cookie written before it, or by hand, is
  // held to it too), so what the client believes is kept is what this render has.
  return new Set([requested, ...keptAreas(parseLoadedAreas(input.cookie), requested), ...CLIENT_FED_AREAS]);
}

/**
 * Whether a request is a full document load, from its headers. A router refresh, a soft
 * navigation and a server action all re-render the page the operator already has open, so
 * all of them must keep its areas.
 *
 * NOT FROM `RSC` / `Next-Router-State-Tree`. Next.js 15 deletes its flight headers before page
 * code sees them (request-store `getHeaders` strips FLIGHT_HEADERS), so this used to answer
 * "full document" for EVERY request: each refresh rendered only the requested area and dropped
 * the rest, and every area switch on boss-1 waited 2-30s for a refetch (2026-10-03). The
 * browser says what it is fetching: `Sec-Fetch-Dest: document` for a page load, `empty` for
 * the router's fetch. A browser too old to send it falls back to `Accept`, which only a
 * document load sets to text/html.
 */
export function isFullDocumentRequest(header: (name: string) => string | null): boolean {
  if (header("next-action") || header("rsc") || header("next-router-state-tree")) return false;
  const dest = header("sec-fetch-dest");
  if (dest) return dest === "document" || dest === "iframe";
  return (header("accept") ?? "").includes("text/html");
}

/** Read the cookie value in the browser. */
export function loadedAreasCookieValue(cookieString: string): string {
  for (const part of cookieString.split(/;\s*/)) {
    const eq = part.indexOf("=");
    if (eq > 0 && part.slice(0, eq) === LOADED_AREAS_COOKIE) return part.slice(eq + 1);
  }
  return "";
}

/** The Set-Cookie string the shell writes: session-scoped, the whole console, never sent cross-site. */
export function loadedAreasCookie(value: string): string {
  return `${LOADED_AREAS_COOKIE}=${encodeURIComponent(value)}; path=/; SameSite=Lax`;
}

/** The key a kept area's held blocks belong to (app/kept-area.tsx): the project, the signed-in
 *  person and their org permission epoch. page.tsx makes it; the shell receives it. */
export function keptScopeOf(projectId: string | null | undefined, principal: string | null | undefined,
                            epoch: number | null | undefined): string {
  return `${projectId ?? ""}~${principal ?? "-"}~${epoch ?? 0}`;
}
