/**
 * The web-to-API auth handoff. The browser only ever talks to this web server; the pack API
 * (case-core) wants `Authorization: Bearer <token>`. The token lives in an httpOnly,
 * SameSite=Strict cookie scoped to the proxy path, so page script never reads it, and the
 * proxy turns it into the bearer header on the way through. Nothing else of the browser's
 * cookies reaches the API.
 */
export const SESSION_COOKIE = "cm_session";
export const PROXY_PATH = "/v1/packs/case-mgmt";

/** Headers worth passing on; everything else (cookies, hop-by-hop) stays at the edge. */
const PASS = ["content-type", "accept", "idempotency-key", "x-request-id"];

export function apiOrigin(env: Record<string, string | undefined> = process.env): string {
  const port = env.CASE_API_PORT || env.BOSS_SANDBOX_LOOPBACK_PORT_START || "4100";
  return env.CASE_API_ORIGIN || `http://127.0.0.1:${port}`;
}

export function readCookie(header: string | null, name: string): string | null {
  for (const part of (header ?? "").split(";")) {
    const [k, ...v] = part.trim().split("=");
    if (k === name && v.length) return decodeURIComponent(v.join("="));
  }
  return null;
}

export async function forward(req: Request, origin = apiOrigin(), fetchImpl: typeof fetch = fetch): Promise<Response> {
  const url = new URL(req.url);
  if (!url.pathname.startsWith(PROXY_PATH + "/") && url.pathname !== PROXY_PATH) {
    return Response.json({ reason: "Not found" }, { status: 404 });
  }
  const headers = new Headers();
  for (const h of PASS) {
    const v = req.headers.get(h);
    if (v) headers.set(h, v);
  }
  const token = readCookie(req.headers.get("cookie"), SESSION_COOKIE);
  const bearer = req.headers.get("authorization");
  if (token) headers.set("authorization", `Bearer ${token}`);
  else if (bearer?.toLowerCase().startsWith("bearer ")) headers.set("authorization", bearer); // API clients
  const hasBody = !["GET", "HEAD"].includes(req.method);
  let res: Response;
  try {
    res = await fetchImpl(origin + url.pathname + url.search, {
      method: req.method, headers, body: hasBody ? await req.arrayBuffer() : undefined, redirect: "manual",
    });
  } catch {
    return Response.json({ reason: "The case service is not answering. Try again shortly." }, { status: 502 });
  }
  const out = new Headers();
  for (const h of ["content-type", "content-disposition"]) {
    const v = res.headers.get(h);
    if (v) out.set(h, v);
  }
  return new Response(res.body, { status: res.status, headers: out });
}

/** The Set-Cookie value that starts (or, with no token, ends) a session. */
export function sessionCookie(token: string | null, secure: boolean): string {
  const attrs = [`Path=${PROXY_PATH}`, "HttpOnly", "SameSite=Strict", ...(secure ? ["Secure"] : [])];
  return token
    ? [`${SESSION_COOKIE}=${encodeURIComponent(token)}`, ...attrs, "Max-Age=28800"].join("; ")
    : [`${SESSION_COOKIE}=`, ...attrs, "Max-Age=0"].join("; ");
}
