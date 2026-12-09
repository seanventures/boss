import { NextRequest, NextResponse } from "next/server";

import {
  collectorMachinePost, collectorPathOf, idpBackchannelPost, localHttp, networkTrustedConsole, sameOriginMutation,
  secureConsoleTransport,
} from "./lib/console-session";
import { hasSessionCookie, isPreviewCapabilityPath } from "./lib/identity/forward";
import { machineRequest, protocolKind } from "./lib/identity/protocol-proxy";
import { isOidcPath } from "./lib/oidc-proxy";
import { monitoringPath, oddMonitoringSpelling } from "./lib/monitoring-proxy";
import { isPublicConsolePath, PATH_HEADER, SEARCH_HEADER } from "./lib/identity/pages";
import { githubWebOrigins, HANDOFF_PATH } from "./lib/identity/github-manifest";
import { INTENT_HEADER, intentFromActionBody } from "./lib/api-write";
import { consoleParams } from "./app/legacy-areas";

/**
 * Lift a server action's press into a request header.
 *
 * A browser cannot add headers to a server action's POST, but SubmitButton puts the press's key
 * in the form (`__boss_intent`), and lib/call-action.ts sends it as the first argument of
 * app/press-relay.ts when code invokes an action. The action's API calls happen on the server, where only request
 * headers are reachable, so the key is moved here — the one place every action passes — and
 * lib/api-write.ts derives each call's Idempotency-Key from it. Next tees the body for
 * middleware, so reading a clone leaves the action's own copy intact. Large bodies (uploads) are
 * not read: they carry no press worth the cost, and behave as before.
 */
async function pressIntentHeaders(request: NextRequest): Promise<Headers | null> {
  if (request.method !== "POST" || !request.headers.get("next-action")) return null;
  const length = Number(request.headers.get("content-length") ?? "0");
  if (!length || length > 256_000) return null;
  try {
    const intent = intentFromActionBody(await request.clone().text());
    if (!intent) return null;
    const headers = new Headers(request.headers);
    headers.set(INTENT_HEADER, intent);
    return headers;
  } catch {
    return null;
  }
}

/**
 * ROUTING ONLY (IDENTITY.md §4.1): send a visitor with no session to the sign-in page, require
 * HTTPS when remote, refuse cross-site writes. It decides nothing about WHO may do WHAT — the API
 * does, on every call, from the session cookie this file only checks is present.
 */
export async function middleware(request: NextRequest) {
  const path = request.nextUrl.pathname;
  if (path.startsWith("/_next/static/") || path.startsWith("/_next/image/") ||
      path === "/favicon.ico" || path === "/robots.txt" || path === "/sitemap.xml" ||
      (process.env.NODE_ENV === "development" && path.startsWith("/_next/webpack-hmr"))) {
    return NextResponse.next();
  }
  const api = path.startsWith("/api/") || path.startsWith("/v1/");
  // A collector route spelled any other way than plainly (`%69ngest`, `//ingest`): the matcher
  // could not exclude it, so Next is already teeing its body here. Refused, connection closed —
  // the plain spellings (with or without a trailing slash or a query) never reach middleware and
  // are checked in the /v1 route (re-check 4, item 1).
  if (collectorPathOf(request.url) && !PLAIN_COLLECTOR.test(path)) {
    return NextResponse.json({ detail: "collector_path_not_plain" },
      { status: 404, headers: { Connection: "close", "Cache-Control": "no-store" } });
  }
  // Another install's heartbeat to this collector: a machine POST, no session, no Origin
  // (lib/console-session.ts collectorMachinePost). Straight to the /v1 proxy, which adds no key.
  if (collectorMachinePost(request)) return NextResponse.next();
  // An IdP's back-channel logout (lib/console-session.ts idpBackchannelPost): a machine POST to
  // exactly that path, forwarded speaking for nobody; the API verifies the signed logout token.
  if (idpBackchannelPost(request)) return NextResponse.next();
  // Monitoring's machine routes (lib/monitoring-proxy.ts): the plain spellings skip middleware
  // (the matcher below); any that reach here pass to the /v1 route, which adds nothing to them.
  // Any other spelling of the two prefixes is refused.
  if (monitoringPath(path)) return NextResponse.next();
  if (oddMonitoringSpelling(path)) {
    return NextResponse.json({ detail: "not_found" }, { status: 404, headers: { Connection: "close", "Cache-Control": "no-store" } });
  }
  if (!secureConsoleTransport(request) && !networkTrustedConsole()) {
    return NextResponse.json({ error: "The console requires HTTPS for remote access." },
      { status: 426, headers: { "Cache-Control": "no-store" } });
  }
  // BOSS'S GIT REMOTE (BOSSAPP-948, app/git/[...path]/route.ts): git carries its own credential
  // (HTTP Basic with a BOSS token) and no browser cookie or Origin; the API decides who it is.
  if (path.startsWith("/git/")) return NextResponse.next();
  // A PREVIEW PATH, IN ANY SPELLING, is never served on this origin: the /v1 route sends it to
  // the preview origin (lib/identity/forward.ts isPreviewCapabilityPath, which judges the
  // normalised path) and forwards nothing. No session is needed for a redirect, and none is used.
  if (isPreviewCapabilityPath(path)) return NextResponse.next();
  // SAML AND SCIM ON THE PUBLIC ORIGIN (lib/identity/protocol-proxy.ts). No session: SCIM carries
  // its own bearer and is forwarded with nothing else, and only as a machine request; the SAML
  // metadata is a public GET. The ACS POST — exactly `/saml/v2/acs` — is the ONE write allowed
  // past the cross-site refusal: an IdP's form POST is cross-site by design.
  const protocol = protocolKind(request.method, path);
  if (protocol === "scim") {
    return machineRequest(request.headers) ? NextResponse.next()
      : NextResponse.json({ detail: "scim_is_server_to_server" }, { status: 403, headers: { "Cache-Control": "no-store" } });
  }
  if (protocol === "saml-metadata" || protocol === "saml-acs") return NextResponse.next();
  // BOSS AS AN OIDC PROVIDER (lib/oidc-proxy.ts): the issuer's endpoints, exactly. Apps call
  // token/userinfo server to server and post logout forms cross-site by design; the API checks
  // each step's own credential (client auth, PKCE, the session plus the consent CSRF token) and
  // sets its pages' CSP, so no console session check or console CSP applies here.
  if (isOidcPath(path)) return NextResponse.next();
  // The sign-in pages and the public sign-in API (rate-limited and CSRF-checked by the API).
  if (isPublicConsolePath(path)) return passThrough(request);
  // A NETWORK-TRUSTED INSTALL (before and up to 30 days after its claim) has no
  // cookie to check: the API's network bridge decides who the visitor is (§4.12, S5). Once the
  // bridge ends, the API answers 401 and the console sends the visitor to sign in like anyone.
  if (networkTrustedConsole() || hasSessionCookie(request.headers.get("cookie"))) {
    return passThrough(request);
  }
  // GitHub's setup_url redirect is a cross-site navigation. SameSite=Lax is not sent on that
  // first hop when it is a form POST, so a signed-in operator would see the 401 below before
  // the API could read the session. A document that refreshes to the same URL is a same-origin
  // navigation, and the cookie is sent then. The retry has no cross-site mark, so a visitor
  // who still has no cookie is refused below and this cannot loop. The page is built only from
  // an installation id and an allowlisted action — the request's query is not copied in.
  const githubRetry = githubInstallRetry(request);
  if (githubRetry) return githubRetry;
  if (api) return NextResponse.json({ error: "unauthenticated" },
    { status: 401, headers: { "Cache-Control": "no-store" } });
  // Keep a local tunnel on its original browser host. Behind a TLS proxy,
  // redirect to the configured public origin: Next's internal listener is HTTP.
  const local = localHttp(request);
  const login = new URL("/login", local || !process.env.BOSS_CONSOLE_PUBLIC_ORIGIN ? request.url : process.env.BOSS_CONSOLE_PUBLIC_ORIGIN);
  login.searchParams.set("next", path + request.nextUrl.search);
  // An EMPTY fragment on purpose: a redirect without one inherits the request's fragment, and a
  // link's token (`#t=…`) would ride into /login, which ignores it. Pages a link lands on are
  // public (lib/identity/pages.ts PUBLIC_AUTH_PATHS) and never get here.
  const response = local ? NextResponse.rewrite(login) : NextResponse.redirect(`${login.toString()}#`);
  response.headers.set("Cache-Control", "no-store");
  return response;
}

/**
 * THE OLD IDENTITY AREA IS NOW /identity. `?area=enterprise` (and the `sso`/`identity` aliases
 * people type) answer with a redirect to the Identity home, keeping the org — a bookmark to the
 * providers screen lands on Sign-in & SSO.
 */
function identityRedirect(request: NextRequest): NextResponse | null {
  if (request.method !== "GET" || request.nextUrl.pathname !== "/") return null;
  const area = request.nextUrl.searchParams.get("area");
  if (area !== "enterprise" && area !== "identity" && area !== "sso") return null;
  const target = new URL(area === "sso" ? "/identity/sign-in" : "/identity", behindProxy(request) ? browserOrigin(request) : request.url);
  const org = request.nextUrl.searchParams.get("org");
  if (org) target.searchParams.set("org", org);
  return new NextResponse(null, { status: 307, headers: { Location: target.toString(), "Cache-Control": "no-store" } });
}

/**
 * A link to a retired area is rewritten by an HTTP redirect, before anything renders.
 *
 * page.tsx's redirect() runs after the shell has streamed, so the browser followed it as a
 * client navigation and dropped the URL's fragment: `?area=delivery#hardware-manager` (the old
 * "Where apps install" anchor) landed on Infra › Fleet with no `#hardware-manager` left to open
 * This computer (P-I-07). The answer is a small page that moves itself (`location.replace`, which
 * keeps the fragment and the origin; see below for why not a 307). Document loads only: an RSC
 * fetch or a server action is the client's own navigation, which the shell rewrites itself.
 */
function legacyRedirect(request: NextRequest, stamp: (search: string) => { headers: Headers; policy: string | null }): NextResponse | null {
  if (request.method !== "GET" || request.nextUrl.pathname !== "/") return null;
  // A CLIENT NAVIGATION IS NOT REDIRECTED (re-check item 5). Next strips the `RSC` header before
  // middleware sees it, so that test never fired and router.push to an alias area got a 307
  // instead of a page. A client navigation is recognised by what survives: the `_rsc` query, the
  // router's state header, a fetch's `Sec-Fetch-Dest: empty`. It passes through, and page.tsx
  // renders the area the URL means (consoleParams) with a 200.
  if (isClientNavigation(request)) return null;
  const meant = consoleParams(request.nextUrl.searchParams);
  if (!meant.changed) return null;
  // DIRECT TO THIS SERVER (no proxy in front, a local tunnel, 127.0.0.1): REWRITE, don't redirect.
  // Next hands middleware an internal `localhost` host, so no Location built here can be the host
  // the browser typed — a browser on 127.0.0.1 was sent to localhost, another origin, signed out.
  // A rewrite renders the target with a 200 on the browser's own address (fragment kept: no
  // navigation happens), and the shell writes the meant URL into the address bar.
  //
  // THE REWRITE CARRIES WHAT EVERY OTHER PAGE REQUEST CARRIES (re-walk 4, R4-4). It returned before
  // passThrough stamped the page's path header, so a page opened by an alias (`?area=approvals`)
  // rendered with no x-boss-path: the render's writing-GET twins (/v1/decisions/inbox/load) were
  // not recognised as a PAGE read, a link opened from elsewhere left with no Origin, and the API
  // refused the inbox `403 csrf_failed` — "Decision API unavailable" and Needs you 0 beside a rail
  // that said 12. The rewritten render now gets the same headers and CSP as `?area=decisions`.
  if (!behindProxy(request)) {
    const target = new URL(request.url);
    target.search = `?${meant.params}`;
    const { headers, policy } = stamp(target.search);
    const rewritten = NextResponse.rewrite(target, { request: { headers } });
    if (policy) rewritten.headers.set("Content-Security-Policy", policy);
    rewritten.headers.set("Cache-Control", "no-store");
    return rewritten;
  }
  // AN ABSOLUTE LOCATION, ON THE BROWSER'S OWN ORIGIN. Next's middleware adapter parses a
  // redirect's Location with `new NextURL(location)` and NO base: a relative `/?area=budget`
  // throws "Invalid URL" and every alias answered 500 (an existing install, `?area=govern`). The origin is
  // the public one when the console sits behind a proxy, never the internal listener's.
  return new NextResponse(null, {
    status: 307,
    headers: { Location: `${browserOrigin(request)}/?${meant.params}`, "Cache-Control": "no-store" },
  });
}

const GITHUB_INSTALL_CALLBACK = "/v1/identity/github/app/installed";
const GITHUB_SETUP_ACTIONS = new Set(["install", "update", "request"]);

/** HTML that navigates to this callback on this origin. Null unless the request is GitHub's
 *  cross-site document navigation and its query is only an installation id and a known action. */
export function githubInstallRetry(request: NextRequest): NextResponse | null {
  if (request.method !== "GET" && request.method !== "POST") return null;
  if (request.nextUrl.pathname !== GITHUB_INSTALL_CALLBACK) return null;
  const site = (request.headers.get("sec-fetch-site") || "").toLowerCase();
  const mode = (request.headers.get("sec-fetch-mode") || "").toLowerCase();
  const dest = (request.headers.get("sec-fetch-dest") || "").toLowerCase();
  if (site !== "cross-site" || mode !== "navigate" || dest === "empty") return null;
  const id = request.nextUrl.searchParams.get("installation_id") ?? "";
  const action = request.nextUrl.searchParams.get("setup_action") ?? "";
  const state = request.nextUrl.searchParams.get("state") ?? "";
  if (!/^[0-9]{1,40}$/.test(id)) return null;
  if (action !== "" && !GITHUB_SETUP_ACTIONS.has(action)) return null;
  if (state !== "" && !/^[A-Za-z0-9._-]{1,600}$/.test(state)) return null;
  const params = new URLSearchParams({ installation_id: id });
  if (action) params.set("setup_action", action);
  if (state) params.set("state", state);
  const href = `${GITHUB_INSTALL_CALLBACK}?${params.toString()}`.replace(/&/g, "&amp;").replace(/"/g, "&quot;");
  const html = "<!doctype html><html><head><meta charset=\"utf-8\">"
    + `<meta http-equiv="refresh" content="0;url=${href}">`
    + "<title>Returning to BOSS</title></head><body>"
    + `<p><a href="${href}">Continue</a></p></body></html>`;
  return new NextResponse(html, {
    status: 200,
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-store",
      "Content-Security-Policy": "default-src 'none'; base-uri 'none'; form-action 'none'",
    },
  });
}

/** The origin the browser used: the configured public one, else what the proxy forwarded, else
 *  the Host header (a local tunnel), else the request's own. */
/** A public origin is configured, or a proxy says which host the browser asked for. */
export function behindProxy(request: NextRequest): boolean {
  if (process.env.BOSS_CONSOLE_PUBLIC_ORIGIN) return true;
  const fwd = (request.headers.get("x-forwarded-host") || "").split(",")[0].trim();
  return Boolean(fwd) && !LOOPBACK.test(fwd);
}

/** Sec-Fetch-Dest and Accept survive Next's header stripping; RSC, the router state and `_rsc`
 *  do not (they are read too, for the server actions and tests that send them). */
export function isClientNavigation(request: NextRequest): boolean {
  const h = request.headers;
  return Boolean(request.nextUrl.searchParams.has("_rsc") || h.get("rsc") || h.get("next-action")
    || h.get("next-router-state-tree") || h.get("next-router-prefetch")
    || h.get("sec-fetch-dest") === "empty" || (h.get("accept") || "").includes("text/x-component"));
}

const LOOPBACK = /^(?:127(?:\.\d{1,3}){3}|localhost|\[::1\]|::1)(?::\d+)?$/i;

export function browserOrigin(request: NextRequest): string {
  const configured = (process.env.BOSS_CONSOLE_PUBLIC_ORIGIN || "").replace(/\/+$/, "");
  if (configured) return configured;
  const host = request.headers.get("x-forwarded-host") || request.headers.get("host");
  const proto = (request.headers.get("x-forwarded-proto") || request.nextUrl.protocol.replace(":", "") || "http")
    .split(",")[0].trim();
  return host ? `${proto}://${host.split(",")[0].trim()}` : request.nextUrl.origin;
}

/** The headers a page request reaches the render with: its path and query (for the layouts'
 *  guards and the writing-GET twins' page-read rule) and its CSP. One builder for a plain page and
 *  an alias rewritten to its area, so the two can never differ (re-walk 4, R4-4). */
function stampedPage(request: NextRequest, forwarded: Headers, search: string): { headers: Headers; policy: string | null } {
  // THE PAGE BEING OPENED, for the Identity and My-account layouts' guards (lib/identity/pages):
  // a layout is not told its pathname. Set here, never from the client (any client copy is
  // overwritten), and stripped before any call reaches the API (every X-Boss-* is).
  forwarded.set(PATH_HEADER, request.nextUrl.pathname);
  // The query too (a dead session's sign-in comes back to ?org=). Never the client's copy.
  forwarded.set(SEARCH_HEADER, search);
  // THE CSP (IDENTITY.md §14.1 I, A10): pages only — never the /v1 proxy, which also serves the
  // previewed apps, nor the hand-written /api routes. Next reads the nonce from the request's
  // CSP header and stamps it on its own scripts; nothing else may run.
  const page = !request.nextUrl.pathname.startsWith("/v1/") && !request.nextUrl.pathname.startsWith("/api/");
  // The GitHub App manifest hand-off is the one page that may post a form to GitHub.
  const formTargets = request.nextUrl.pathname === HANDOFF_PATH ? githubWebOrigins() : [];
  const policy = page ? contentSecurityPolicy(btoa(crypto.randomUUID()), undefined, formTargets,
    previewFrameSources(request.headers.get("host"), request.nextUrl.protocol === "https:" ? "https" : "http")) : null;
  if (policy) forwarded.set("content-security-policy", policy);
  return { headers: forwarded, policy };
}

/** A request that may reach the console: still never a cross-site write. */
async function passThrough(request: NextRequest) {
  if (!sameOriginMutation(request)) {
    return NextResponse.json({ error: "Cross-origin console mutation denied." },
      { status: 403, headers: { "Cache-Control": "no-store" } });
  }
  const moved = identityRedirect(request) ?? legacyRedirect(request, (search) => stampedPage(request, new Headers(request.headers), search));
  if (moved) return moved;
  const { headers: forwarded, policy } = stampedPage(request, (await pressIntentHeaders(request)) ?? new Headers(request.headers),
    request.nextUrl.search);
  const response = NextResponse.next({ request: { headers: forwarded } });
  if (policy) response.headers.set("Content-Security-Policy", policy);
  response.headers.set("Cache-Control", "private, no-store");
  return response;
}

/**
 * THE APP'S PREVIEW, FRAMED ON ITS PROJECT PAGE (BOSSAPP-1575, W1). A preview is served on its own
 * origin, never the console's (apps/api/app/preview_origin.py): BOSS_PREVIEW_ORIGIN, else this
 * host on BOSS_PREVIEW_PORT (3001), each preview on its own label host (`prev-x.<host>`, an IP's
 * parent being localhost) — the engine's preview_origin_for / per_preview_origin. Only those
 * origins may be framed here; the page itself still may not be framed by anyone (frame-ancestors).
 */
export function previewFrameSources(hostHeader: string | null | undefined, scheme: "http" | "https",
  env: { origin?: string; port?: string } = { origin: process.env.BOSS_PREVIEW_ORIGIN, port: process.env.BOSS_PREVIEW_PORT }): string[] {
  const labelled = (sch: string, host: string, port: string) => {
    const parent = host.includes(":") || /^\d{1,3}(\.\d{1,3}){3}$/.test(host) ? "localhost" : host;
    return [`${sch}://${host.includes(":") ? `[${host}]` : host}${port}`, `${sch}://*.${parent}${port}`];
  };
  const configured = (env.origin ?? "").trim();
  if (configured) {
    try {
      const u = new URL(configured);
      // ONLY A PLAIN HOST NAME OR IP. WHATWG URL keeps `*` and `;` in a host (`http://*`,
      // `http://a;script-src`), which would widen frame-src to any origin or end the directive.
      const host = u.hostname.replace(/^\[|\]$/g, "").toLowerCase();
      const plain = /^[a-z0-9-]+(\.[a-z0-9-]+)*$/.test(host) || (host.includes(":") && /^[0-9a-f:.]+$/.test(host));
      if ((u.protocol === "http:" || u.protocol === "https:") && plain && !u.username && !u.password) {
        return labelled(u.protocol.slice(0, -1), host, u.port ? `:${u.port}` : "");
      }
    } catch { /* invalid: as unset */ }
    return [];
  }
  const raw = (env.port ?? "").trim().toLowerCase();
  if (["0", "off", "false", "no", "none"].includes(raw)) return [];
  const n = raw ? Number(raw) : 3001;
  const port = Number.isInteger(n) && n > 0 && n < 65536 ? n : 3001;
  const found = /^(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::\d{1,5})?$/i.exec((hostHeader ?? "").trim());
  if (!found) return [];
  return labelled(scheme, found[1].replace(/^\[|\]$/g, "").toLowerCase(), `:${port}`);
}

/**
 * Scripts: only Next's own, carrying this response's nonce ('strict-dynamic' lets them load their
 * chunks). Styles may be inline (the console sets custom properties and generated rules), fonts
 * come from Google Fonts, the page talks only to its own origin, and nothing may frame it. Dev
 * adds what Next's dev server needs (eval for fast refresh, ws for HMR).
 */
export function contentSecurityPolicy(nonce: string, dev = process.env.NODE_ENV === "development",
  formTargets: readonly string[] = [], frameSources: readonly string[] = []): string {
  return [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${dev ? " 'unsafe-eval'" : ""}`,
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com data:",
    "img-src 'self' data: blob: https:",
    `connect-src 'self'${dev ? " ws: wss:" : ""}`,
    `frame-src 'self'${frameSources.map((o) => ` ${o}`).join("")}`,
    "frame-ancestors 'none'",
    "base-uri 'self'",
    `form-action 'self'${formTargets.map((o) => ` ${o}`).join("")}`,
    "object-src 'none'",
  ].join("; ");
}

/**
 * Every path but the Improve BOSS collector's three machine POSTs. Next TEES a request's body for
 * middleware — buffering it whatever the middleware does — so a 150 MB POST to the collector
 * cost this process ~200 MB before the route's own cap could refuse it (re-check item 3). Those
 * three paths need nothing from middleware: no session (another install has none), no CSRF
 * check (they carry no credential: the /v1 proxy attaches no key to them). Monitoring's machine
 * routes too (lib/monitoring-proxy.ts): 4 MB ingest bodies and an email's ack link, plain
 * spellings only — the route checks the same pattern and forwards the sender's own credential.
 */
export const config = {
  matcher: ["/((?!v1/telemetry/(?:ingest|delete|share)/*$|v1/ingest(?:/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)+$|v1/alert-actions/[A-Za-z0-9_~-][A-Za-z0-9._~-]*$).*)"],
};

/** The spellings the matcher above excludes — the same pattern, anchored. */
const PLAIN_COLLECTOR = /^\/v1\/telemetry\/(?:ingest|delete|share)\/*$/;
