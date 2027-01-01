// The portal's HTTP API on plain node:http, so any pack app can mount it: as a node:http
// handler, or in Express with app.use(handler) (it calls next() for paths it does not own).
//
//   GET  {api}/branding                         the overlay branding + item nouns (public)
//   POST {api}/sign-in          {contact}       email a sign-in link + code (same answer for anyone)
//   POST {api}/sign-in/link     {token}         redeem the link (POST, so a mail scanner's GET
//                                               prefetch cannot spend it)
//   POST {api}/sign-in/code     {contact, code} redeem the code
//   POST {api}/sign-out
//   GET  {api}/items                            the signed-in customer's items
//   GET  {api}/items/:ref                       one item: timeline, requested documents, messages
//   POST {api}/items/:ref/documents/:id         {filename, content_type, data_base64}
//   POST {api}/items/:ref/messages              {body}
//   GET  {api}/notifications
//   POST {api}/notifications/:id/read
//
// Every POST must be JSON (a cross-site form cannot send one) and the session cookie is
// HttpOnly, SameSite=Strict and Secure; together they stop cross-site request forgery.

import { PortalError } from "./portal.mjs";

const COOKIE = "portal_session";

function readCookie(req, name) {
  for (const part of String(req.headers.cookie || "").split(";")) {
    const [k, ...v] = part.trim().split("=");
    if (k === name) return decodeURIComponent(v.join("="));
  }
  return null;
}

function send(res, status, body, headers = {}) {
  const data = body === null ? "" : JSON.stringify(body);
  res.writeHead(status, {
    "content-type": "application/json; charset=utf-8",
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    ...headers,
  });
  res.end(data);
}

function readJson(req, maxBytes) {
  return new Promise((resolve, reject) => {
    const type = String(req.headers["content-type"] || "");
    if (!/^application\/json\b/i.test(type)) {
      reject(new PortalError("json_required", 415, "Send JSON."));
      req.resume();
      return;
    }
    let size = 0;
    const chunks = [];
    req.on("data", (c) => {
      size += c.length;
      if (size > maxBytes) {
        reject(new PortalError("too_large", 413, "The request is too large."));
        req.destroy();
        return;
      }
      chunks.push(c);
    });
    req.on("end", () => {
      try {
        resolve(chunks.length ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : {});
      } catch {
        reject(new PortalError("bad_json", 400, "The request is not valid JSON."));
      }
    });
    req.on("error", reject);
  });
}

export function createPortalHandler(portal, {
  apiPath = "/portal/api", secureCookies = true, trustProxy = false, logger = console,
} = {}) {
  // Base64 grows a file by a third; leave room for the JSON around it.
  const maxBody = Math.ceil(portal.config.uploadMaxBytes * 1.37) + 4096;

  function clientIp(req) {
    if (trustProxy) {
      const fwd = String(req.headers["x-forwarded-for"] || "").split(",")[0].trim();
      if (fwd) return fwd;
    }
    return req.socket?.remoteAddress || "unknown";
  }

  function cookie(value, maxAge) {
    return `${COOKIE}=${encodeURIComponent(value)}; Path=/; HttpOnly; SameSite=Strict; Max-Age=${maxAge}` +
      (secureCookies ? "; Secure" : "");
  }

  async function who(req) {
    const s = await portal.session(readCookie(req, COOKIE));
    if (!s) throw new PortalError("signed_out", 401, "Please sign in.");
    return s;
  }

  const routes = [
    ["GET", /^\/branding$/, async () => [200, portal.branding()]],
    ["POST", /^\/sign-in$/, async (req, body) => {
      await portal.requestSignIn({ contact: body.contact, ip: clientIp(req) });
      return [202, { status: "sent", message: "If that address has a case with us, we have emailed a sign-in link and code." }];
    }],
    ["POST", /^\/sign-in\/link$/, async (req, body) => {
      const s = await portal.signInWithLink({ token: body.token, ip: clientIp(req) });
      return [200, { status: "signed_in" }, { "set-cookie": cookie(s.sessionId, s.maxAgeSeconds) }];
    }],
    ["POST", /^\/sign-in\/code$/, async (req, body) => {
      const s = await portal.signInWithCode({ contact: body.contact, code: body.code, ip: clientIp(req) });
      return [200, { status: "signed_in" }, { "set-cookie": cookie(s.sessionId, s.maxAgeSeconds) }];
    }],
    ["POST", /^\/sign-out$/, async (req) => {
      await portal.signOut(readCookie(req, COOKIE));
      return [200, { status: "signed_out" }, { "set-cookie": cookie("", 0) }];
    }],
    ["GET", /^\/items$/, async (req) => [200, { items: await portal.listItems(await who(req)) }]],
    ["GET", /^\/items\/([^/]+)$/, async (req, _b, m) =>
      [200, await portal.getItem(await who(req), decodeURIComponent(m[1]))]],
    ["POST", /^\/items\/([^/]+)\/documents\/([^/]+)$/, async (req, body, m) => {
      const doc = await portal.uploadDocument(await who(req), decodeURIComponent(m[1]), decodeURIComponent(m[2]),
        { filename: body.filename, content_type: body.content_type, data: body.data_base64 });
      return [200, doc];
    }],
    ["POST", /^\/items\/([^/]+)\/messages$/, async (req, body, m) =>
      [201, await portal.postMessage(await who(req), decodeURIComponent(m[1]), body.body)]],
    ["GET", /^\/notifications$/, async (req) => [200, { notifications: await portal.listNotifications(await who(req)) }]],
    ["POST", /^\/notifications\/([^/]+)\/read$/, async (req, _b, m) => {
      await portal.markNotificationRead(await who(req), decodeURIComponent(m[1]));
      return [200, { status: "read" }];
    }],
  ];

  return async function portalHandler(req, res, next) {
    const url = new URL(req.url, "http://portal.invalid");
    if (!url.pathname.startsWith(apiPath + "/")) {
      if (next) return next();
      return send(res, 404, { error: "not_found" });
    }
    const path = url.pathname.slice(apiPath.length);
    const route = routes.find(([method, re]) => method === req.method && re.test(path));
    if (!route) return send(res, 404, { error: "not_found", message: "No such route." });
    try {
      const body = req.method === "POST" ? await readJson(req, maxBody) : {};
      const [status, payload, headers] = await route[2](req, body || {}, path.match(route[1]));
      return send(res, status, payload, headers);
    } catch (err) {
      if (err instanceof URIError) return send(res, 404, { error: "not_found", message: "No such route." });
      if (err instanceof PortalError) {
        const headers = err.retryAfter ? { "retry-after": String(err.retryAfter) } : {};
        return send(res, err.status, { error: err.code, message: err.message }, headers);
      }
      logger.error?.(`portal ${req.method} ${path} failed: ${err.message}`);
      return send(res, 500, { error: "internal", message: "Something went wrong. Please try again." });
    }
  };
}
