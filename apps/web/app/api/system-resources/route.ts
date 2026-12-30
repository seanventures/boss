import { NextResponse } from "next/server";

import { API_URL, authHeaders } from "../../../lib/client";

/**
 * Admission control (back-pressure): BOSS's machine as admission reads it (GET
 * /v1/system/resources): memory, swap, disk, running builds and previews, the level, what BOSS
 * does and what to do. 204 when the API cannot answer: the views then show nothing rather
 * than an error about the machine they are diagnosing.
 */
export const dynamic = "force-dynamic";

export async function GET() {
  try {
    const r = await fetch(`${API_URL}/v1/system/resources`, {
      headers: authHeaders({ "Content-Type": "application/json" }), cache: "no-store",
    });
    if (!r.ok) return new NextResponse(null, { status: 204 });
    return NextResponse.json(await r.json());
  } catch {
    return new NextResponse(null, { status: 204 });
  }
}
