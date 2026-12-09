/**
 * The Workflows area's two calls to its proxy: read one view, and post one action.
 *
 * Shared by the area (delivery-workflows-ui.tsx) and the Runs composer, so both read refusals
 * the same way: a start refused for what the project lacks carries the readiness checklist.
 */
import { apiWrite } from "../../lib/api-write";
import { pxGet } from "../../lib/px-cache";
import { askConsent, consentFromBody } from "../../lib/identity/consent";
import type { Readiness } from "../workflow-readiness-ui";

/**
 * ONE REQUEST PER VIEW, HOWEVER MANY ASK AT ONCE (console navigation perf, 2026-12-08). Opening
 * Workflows sent `/api/delivery-workflows` ten times, `view=runs` twice (the area's load and the
 * live re-read mounting together) — and that view took 1.5-3 s. Readers of the same view now
 * share the request in flight (lib/px-cache.ts); a write's `boss:changed` still makes the next
 * read a new one.
 */
export async function get<T>(view: string, projectId: string, extra?: Record<string, string>): Promise<T | { error: string }> {
  const params = new URLSearchParams({ view });
  if (projectId) params.set("project_id", projectId);
  if (extra) for (const [k, v] of Object.entries(extra)) if (v) params.set(k, v);
  try {
    const r = await pxGet(`/api/delivery-workflows?${params}`);
    if (!r.parsed) return { error: `API returned ${r.status}` };
    const body = r.body as { error?: string } | null;
    return r.ok ? (body as T) : { error: body?.error ?? `API returned ${r.status}` };
  } catch (e) {
    return { error: String((e as Error)?.message ?? e) };
  }
}

export /** POST one run action. `key` is the press's Idempotency-Key when a press sends it; without
 *  one (a background recheck) apiWrite mints its own and takes no press scope. */
async function post(action: string, payload: Record<string, unknown>, key?: string) {
  try {
    const send = (k?: string) => apiWrite("/api/delivery-workflows", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, ...payload }),
    }, { key: k });
    let r = await send(key);
    let body = await r.json();
    // NEEDS YOUR CONSENT (409 consent_required): ask, and once granted re-send the same start —
    // with a fresh key, since the refused press's key would replay the refusal.
    if (!r.ok) {
      const asked = consentFromBody(body);
      if (asked && await askConsent(asked)) {
        r = await send(undefined);
        body = await r.json();
      }
    }
    // A start refused for what the project lacks carries the checklist, so the form can draw it.
    return r.ok ? { ok: true as const, data: body }
      : { ok: false as const, error: body?.error, status: r.status,
          readiness: (body?.readiness ?? undefined) as Readiness | undefined };
  } catch (e) {
    return { ok: false as const, error: String((e as Error)?.message ?? e) };
  }
}
