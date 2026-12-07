// The contract (contract/openapi.json) as a checker for live answers: the subset of JSON Schema
// the contract uses (type, required, properties, items, enum, pattern, $ref).
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { handle } from "../src/app.js";

export const CONTRACT = JSON.parse(readFileSync(new URL("../contract/openapi.json", import.meta.url)));

function deref(node) {
  let n = node;
  while (n && n.$ref) {
    n = n.$ref.replace(/^#\//, "").split("/").reduce((o, k) => o?.[k], CONTRACT);
    if (!n) throw new Error(`unresolved ${node.$ref}`);
  }
  return n;
}

const TYPES = {
  object: (v) => v !== null && typeof v === "object" && !Array.isArray(v),
  array: Array.isArray,
  string: (v) => typeof v === "string",
  integer: Number.isInteger,
  number: (v) => typeof v === "number",
  boolean: (v) => typeof v === "boolean",
};

/** Problems with `value` against `schema`, as "path: why" lines (empty: it conforms). */
export function problems(value, schema, path = "$") {
  const s = deref(schema);
  const out = [];
  if (s.type && !TYPES[s.type](value)) return [`${path}: not ${s.type}`];
  if (s.enum && !s.enum.includes(value)) out.push(`${path}: ${JSON.stringify(value)} not in enum`);
  if (s.pattern && typeof value === "string" && !new RegExp(s.pattern).test(value)) {
    out.push(`${path}: ${value} does not match ${s.pattern}`);
  }
  for (const key of s.required || []) if (!(key in value)) out.push(`${path}.${key}: missing`);
  for (const [key, sub] of Object.entries(s.properties || {})) {
    if (value && key in value) out.push(...problems(value[key], sub, `${path}.${key}`));
  }
  if (s.items && Array.isArray(value)) value.forEach((v, i) => out.push(...problems(v, s.items, `${path}[${i}]`)));
  return out;
}

/** The schema the contract promises for `method path` answering `status`. */
export function responseSchema(method, path, status) {
  const op = CONTRACT.paths[path]?.[method.toLowerCase()];
  if (!op) throw new Error(`the contract has no ${method} ${path}`);
  const response = op.responses[String(status)];
  if (!response) throw new Error(`the contract has no ${status} for ${method} ${path}`);
  return deref(response).content?.["application/json"]?.schema ?? null;
}

export async function startService() {
  const server = createServer(handle);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  async function call(method, url, body) {
    const res = await fetch(base + url, {
      method,
      headers: { "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await res.text();
    return { status: res.status, body: text ? JSON.parse(text) : null };
  }
  return { call, close: () => new Promise((resolve) => server.close(resolve)) };
}
