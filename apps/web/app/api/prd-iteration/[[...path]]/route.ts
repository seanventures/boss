import { NextResponse } from "next/server";

import { API_URL, authHeaders } from "../../../../lib/client";
import { apiWrite } from "../../../../lib/api-write";
import { rawRequestUrl } from "../../../../lib/raw-request-url";

/**
 * A PRD talked through with its author (engine services/prd_iteration.py): the console's door to
 * `/v1/decisions/{id}/prd-iteration[/diff|/messages|/approve]` (app/prd-iteration.tsx).
 *
 *   GET  /api/prd-iteration/<decision>                the PRD, its versions and the thread
 *   GET  /api/prd-iteration/<decision>/diff?from_version=&to_version=
 *   POST /api/prd-iteration/<decision>/messages       {body, wants}
 *   POST /api/prd-iteration/<decision>/approve        {version}
 *
 * A refusal answers with the API's own words in `error`.
 */
export const dynamic = "force-dynamic";

const ID = /^[A-Za-z0-9_-]{1,80}$/;
const READS = new Set(["", "diff"]);
const WRITES = new Set(["messages", "approve"]);

function target(path: string[] | undefined, allowed: Set<string>, search = ""): string | null {
  const [decision, action = "", ...rest] = path ?? [];
  if (!decision || !ID.test(decision) || rest.length || !allowed.has(action)) return null;
  return `${API_URL}/v1/decisions/${decision}/prd-iteration${action ? `/${action}` : ""}${search}`;
}

async function answer(r: Response): Promise<Response> {
  const raw = await r.text();
  let parsed: unknown;
  try { parsed = JSON.parse(raw); } catch { parsed = { detail: raw }; }
  if (r.ok) return NextResponse.json(parsed, { status: r.status });
  const detail = (parsed as { detail?: unknown })?.detail;
  const error = typeof detail === "string" ? detail : `The request was refused (${r.status}).`;
  return NextResponse.json({ error }, { status: r.status });
}

export async function GET(req: Request, ctx: { params: Promise<{ path?: string[] }> }) {
  const { path } = await ctx.params;
  const url = target(path, READS, rawRequestUrl(req).search);
  if (!url) return NextResponse.json({ error: "Not a PRD path." }, { status: 400 });
  try {
    return await answer(await fetch(url, { headers: authHeaders({}), cache: "no-store" }));
  } catch (e) {
    return NextResponse.json({ error: String((e as Error)?.message ?? e) }, { status: 502 });
  }
}

export async function POST(req: Request, ctx: { params: Promise<{ path?: string[] }> }) {
  const { path } = await ctx.params;
  const url = target(path, WRITES);
  if (!url) return NextResponse.json({ error: "Not a PRD path." }, { status: 400 });
  try {
    return await answer(await apiWrite(url, {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: await req.text(),
      cache: "no-store",
    }));
  } catch (e) {
    return NextResponse.json({ error: String((e as Error)?.message ?? e) }, { status: 502 });
  }
}
