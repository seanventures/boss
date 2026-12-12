/**
 * Vigil's writes: one door (BOSSAPP-1678). Every press goes through `obsWrite` (lib/api-write: one
 * press, one effect, an Idempotency-Key per press, consent and step-up asked in words) to the
 * same-origin `/v1` proxy, and says what happened in one toast.
 */
import { showToast } from "../client-forms";
import { obsWrite, type WriteResult } from "../observability/obs-write";

export async function vgWrite<T = Record<string, unknown>>(
  path: string, body: Record<string, unknown>, label: string,
  method: "POST" | "PATCH" | "PUT" | "DELETE" = "POST",
  /** `ownError`: the caller shows the failure itself (in place, in words), so no toast repeats it. */
  opts: { quiet?: boolean; done?: string; ownError?: boolean } = {},
): Promise<WriteResult<T>> {
  const got = await obsWrite<T>(path, body, { scope: "vigil", label }, method);
  if (!got.ok && !opts.ownError) showToast("error", `${label}: ${got.error ?? "it did not go through"}`);
  else if (!opts.quiet) showToast("success", opts.done ?? label);
  return got;
}
