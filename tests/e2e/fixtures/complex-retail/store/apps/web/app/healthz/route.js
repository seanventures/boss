// The storefront is healthy only when the API behind it can answer from its database: a page
// that renders "unavailable" with a 200 is not a working store.
import { apiBase } from "../../lib/api.mjs";

export const dynamic = "force-dynamic";

export async function GET() {
  const base = apiBase();
  try {
    const res = await fetch(`${base}/readyz`, { cache: "no-store" });
    if (res.ok) return Response.json({ ok: true });
    return Response.json({ ok: false, api: res.status }, { status: 503 });
  } catch (err) {
    console.error("[web] the API did not answer:", err.message);
    return Response.json({ ok: false, api: "unreachable" }, { status: 503 });
  }
}
