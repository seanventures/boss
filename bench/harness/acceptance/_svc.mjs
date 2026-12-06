// Shared by the benchmark's held acceptance tests for the Rooms API tasks: the service's own
// handler on an ephemeral loopback port, and a checker for the BENCHMARK's copy of the contract
// (held here, so an agent cannot loosen the contract to pass).
import { createServer } from "node:http";
import { handle } from "../src/app.js";

const TIME = { type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}$" };
export const SCHEMAS = {
  Booking: { type: "object", required: ["id", "room", "title", "start", "end"],
    properties: { id: { type: "string" }, room: { type: "string" }, title: { type: "string" },
      start: TIME, end: TIME } },
  Error: { type: "object", required: ["error"], properties: { error: { type: "string" } } },
  Clash: { type: "object", required: ["error", "clash"],
    properties: { error: { type: "string", enum: ["room_taken"] }, clash: { type: "string" } } },
  FreeTime: { type: "object", required: ["room", "date", "free"],
    properties: { room: { type: "string" }, date: { type: "string" },
      free: { type: "array", items: { type: "object", required: ["start", "end"],
        properties: { start: TIME, end: TIME } } } } },
};

const TYPES = {
  object: (v) => v !== null && typeof v === "object" && !Array.isArray(v),
  array: Array.isArray, string: (v) => typeof v === "string", integer: Number.isInteger,
  boolean: (v) => typeof v === "boolean",
};

export function problems(value, s, path = "$") {
  if (s.type && !TYPES[s.type](value)) return [`${path}: not ${s.type}`];
  const out = [];
  if (s.enum && !s.enum.includes(value)) out.push(`${path}: not in enum`);
  if (s.pattern && !new RegExp(s.pattern).test(value)) out.push(`${path}: bad format`);
  for (const k of s.required || []) if (!(k in value)) out.push(`${path}.${k}: missing`);
  for (const [k, sub] of Object.entries(s.properties || {})) {
    if (k in (value || {})) out.push(...problems(value[k], sub, `${path}.${k}`));
  }
  if (s.items) value.forEach((v, i) => out.push(...problems(v, s.items, `${path}[${i}]`)));
  return out;
}

export async function startService() {
  const server = createServer(handle);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  async function call(method, url, body) {
    const res = await fetch(base + url, {
      method, headers: { "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await res.text();
    let json = null;
    try { json = text ? JSON.parse(text) : null; } catch { json = null; }
    return { status: res.status, body: json };
  }
  return { call, close: () => new Promise((resolve) => server.close(resolve)) };
}
