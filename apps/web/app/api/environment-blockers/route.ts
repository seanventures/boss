import { NextResponse } from "next/server";

import { API_URL, authHeaders } from "../../../lib/client";
import { rawRequestUrl } from "../../../lib/raw-request-url";

/** What parked work waits on: one banner per environment blocker (BOSSAPP-1561). */
export const dynamic = "force-dynamic";

export async function GET(req: Request) {
  const projectId = (rawRequestUrl(req).searchParams.get("project_id") ?? "").trim();
  try {
    const r = await fetch(
      `${API_URL}/v1/projects/${encodeURIComponent(projectId)}/environment-blockers`,
      { headers: authHeaders({ "Content-Type": "application/json" }), cache: "no-store" },
    );
    if (!r.ok) return NextResponse.json({ blockers: [] });
    return NextResponse.json(await r.json());
  } catch {
    // Silent: a hint about the environment must never itself become an error on the page.
    return NextResponse.json({ blockers: [] });
  }
}
