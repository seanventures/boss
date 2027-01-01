// Small shared helpers for the claims screens: DOM building (no innerHTML: every value is a
// text node, so claim text can never become markup), formatting, and the API client.

export function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === false || value === null || value === undefined) continue;
    if (key === "class") el.className = value;
    else if (key.startsWith("on") && typeof value === "function") {
      el.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (key === "dataset") Object.assign(el.dataset, value);
    else if (value === true) el.setAttribute(key, "");
    else el.setAttribute(key, String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

export function money(minor, currency) {
  const value = (Number(minor) || 0) / 100;
  try {
    return new Intl.NumberFormat("en", { style: "currency", currency: currency || "USD" })
      .format(value);
  } catch {
    return `${currency || ""} ${value.toFixed(2)}`;
  }
}

export function toMinor(text) {
  const cleaned = String(text ?? "").replace(/[, ]/g, "");
  if (!/^\d+(\.\d{1,2})?$/.test(cleaned)) return null;
  const [whole, frac = ""] = cleaned.split(".");
  return Number(whole) * 100 + Number((frac + "00").slice(0, 2));
}

export function when(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString("en", { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" })
    + " UTC";
}

export function day(iso) {
  if (!iso) return "";
  const d = new Date(String(iso).length === 10 ? iso + "T00:00:00Z" : iso);
  return Number.isNaN(d.getTime()) ? String(iso)
    : d.toLocaleDateString("en", { dateStyle: "medium", timeZone: "UTC" });
}

export function words(key) {
  const text = String(key ?? "").replace(/_/g, " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export const QUEUE_LABELS = {
  fast_track: "Fast track", standard: "Standard", complex: "Complex",
  siu_review: "SIU review", coverage_review: "Coverage review",
};

export const SLA_TONE = {
  on_track: "ok", met: "ok", at_risk: "warn", missed: "bad", breached: "bad",
};

export function chip(text, tone, title) {
  return h("span", { class: `chip chip-${tone || "plain"}`, title }, text);
}

export function slaChip(sla) {
  const timer = sla.decision.status === "met" ? sla.first_contact : sla.decision;
  const label = { on_track: "On track", at_risk: "At risk", breached: "Breached",
    met: "Met", missed: "Missed" }[sla.overall] || words(sla.overall);
  return chip(label, SLA_TONE[sla.overall], `Decision due ${when(timer.due_at)}`);
}

// ---- the API client ----------------------------------------------------------------------

const TOKEN_KEY = "claims.session";

export const session = {
  get() {
    try { return sessionStorage.getItem(TOKEN_KEY) || ""; } catch { return ""; }
  },
  set(token) {
    try { sessionStorage.setItem(TOKEN_KEY, token); } catch { /* private mode: memory only */ }
    session.memory = token;
  },
  clear() {
    try { sessionStorage.removeItem(TOKEN_KEY); } catch { /* ignore */ }
    session.memory = "";
  },
  memory: "",
};

export class ApiError extends Error {
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

// Only this app's own API, on this page's origin: a path built from a route or a record can
// never send the session to another host or outside /api/.
export function apiUrl(path) {
  const url = new URL(String(path), window.location.origin);
  if (url.origin !== window.location.origin || !url.pathname.startsWith("/api/")) {
    throw new ApiError(0, "bad_path", "That address is not part of this app.");
  }
  return url.pathname + url.search;
}

export async function api(path, { method = "GET", body, form } = {}) {
  const headers = {};
  const token = session.get() || session.memory;
  if (token) headers.Authorization = `Bearer ${token}`;
  let payload;
  if (form) payload = form;
  else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  const response = await fetch(apiUrl(path), { method, headers, body: payload });
  const text = await response.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { message: text }; }
  if (!response.ok) {
    throw new ApiError(response.status, data?.error || "error",
      data?.message || (Array.isArray(data?.detail) ? "Some fields are not valid." : "Something went wrong."));
  }
  return data;
}
