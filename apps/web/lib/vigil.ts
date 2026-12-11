import { apiWrite } from "./api-write";

/**
 * Operation Vigil (BOSSAPP-1675). A run's legal hold: PUT /v1/vigil/runs/{id}/legal-hold, which
 * needs vigil:legal_hold (owner, admin) and a fresh second factor. The press goes through apiWrite,
 * so the step-up sheet opens on the press (and only then) when the API answers step_up_required.
 * Held files are never deleted by retention; every change is audited.
 */
export type LegalHoldResult = { ok: true; legalHold: boolean } | { ok: false; error: string };

export async function setLegalHold(runId: string, on: boolean, reason = ""): Promise<LegalHoldResult> {
  try {
    const r = await apiWrite(`/v1/vigil/runs/${encodeURIComponent(runId)}/legal-hold`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ on, reason }),
    }, { press: { scope: "vigil-legal-hold", label: on ? "Hold" : "Release hold" } });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const detail = (body as { detail?: unknown; message?: string }).detail;
      return { ok: false, error: String((body as { message?: string }).message ?? (typeof detail === "string" ? detail : `BOSS answered ${r.status}`)) };
    }
    return { ok: true, legalHold: Boolean((body as { run?: { legal_hold?: boolean } }).run?.legal_hold) };
  } catch (error) {
    return { ok: false, error: error instanceof Error ? error.message : String(error) };
  }
}
