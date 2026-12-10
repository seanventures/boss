/**
 * An API refusal, as a sentence an operator can read.
 *
 * The console's route handlers forwarded FastAPI's `detail` as-is. For a refusal that is a
 * string, fine; for a validation error it is an ARRAY of {loc, msg} objects, and the screens
 * render errors with String(...) — so the operator read "[object Object]" (console walk on
 * boss-1, 2026-10-02, Skills and MCP; the same forwarding was in every route under app/api).
 * Every route handler builds its error text here; tests/every-api-error-reads-as-words.test.ts
 * fails on a route that forwards `detail` raw.
 */
export function apiErrorText(body: unknown, status: number): string {
  const fallback = `The BOSS API refused this (HTTP ${status}).`;
  if (body === null || body === undefined) return fallback;
  if (typeof body === "string") return body.trim() || fallback;
  if (typeof body !== "object") return fallback;
  const record = body as Record<string, unknown>;
  // A read the console's gate kept back (lib/identity/read-gates.ts): its reason, in useCan's words.
  if (record.error === "locked" && typeof record.reason === "string" && record.reason) return record.reason;
  const detail = "detail" in record ? record.detail : record.error;
  return describe(detail) || fallback;
}

/** The words in one `detail` value ("" when it says nothing). Shared with lib/start-refusal.ts,
 *  so the start doors and every other route read a refusal the same way. */
export function detailText(detail: unknown): string {
  return describe(detail);
}

function describe(detail: unknown): string {
  if (detail === null || detail === undefined) return "";
  if (typeof detail === "string") return detail.trim();
  if (typeof detail === "number" || typeof detail === "boolean") return String(detail);
  if (Array.isArray(detail)) {
    // FastAPI validation: [{loc: ["body", "name"], msg: "Field required", ...}, ...]
    return detail
      .map((item) => {
        if (item && typeof item === "object") {
          const entry = item as { loc?: unknown; msg?: unknown; message?: unknown };
          const where = Array.isArray(entry.loc)
            ? entry.loc.filter((part) => part !== "body" && part !== "query").join(".")
            : "";
          const what = typeof entry.msg === "string" ? entry.msg
            : typeof entry.message === "string" ? entry.message : "";
          if (what) return where ? `${where}: ${what}` : what;
        }
        return describe(item);
      })
      .filter(Boolean)
      .join("; ");
  }
  if (typeof detail === "object") {
    const entry = detail as Record<string, unknown>;
    // A REFUSAL SAID AS {headline, action} (StackDeployError, HostNotUsable): both, in words.
    // The App target sheet printed it as raw JSON ({"headline":"No such host…","action":…}).
    const headline = describe(entry.headline);
    if (headline) return [headline, describe(entry.action)].filter(Boolean).join(" ");
    for (const key of ["message", "reason", "error", "detail"]) {
      const text = describe(entry[key]);
      if (text) return text;
    }
    try {
      return JSON.stringify(detail).slice(0, 300);
    } catch {
      return "";
    }
  }
  return "";
}

/**
 * The technical line behind a failed agent turn, for a collapsed Details — never the sentence.
 *
 * The API says a failed turn as one sentence in `detail` and puts the database's or the
 * exception's own line in `failure.technical` (model_failures.explain_turn_failure). The raw
 * text used to BE the message: an existing install's dock showed "IntegrityError: (psycopg.errors.
 * UniqueViolation) … [SQL: INSERT INTO agent_threads …" to the operator.
 */
export function apiErrorTechnical(body: unknown): string {
  if (!body || typeof body !== "object") return "";
  const failure = (body as Record<string, unknown>).failure;
  if (!failure || typeof failure !== "object") return "";
  const technical = (failure as Record<string, unknown>).technical;
  return typeof technical === "string" ? technical.trim() : "";
}

/** The same reading, with a sentence for the statuses an operator meets most when the API
 *  gave none. Kept as a name because the skills-mcp stream's Skills/MCP route and its tests
 *  call it; it is NOT a second parser (integration of the skills-mcp and console-b streams,
 *  which each wrote one for the same "[object Object]" incident). */
export function describeApiError(data: unknown, status: number): string {
  const text = apiErrorText(data, status);
  if (text !== `The BOSS API refused this (HTTP ${status}).`) return text;
  if (status === 409) return "That conflicts with something that already exists.";
  if (status === 403) return "You do not have permission to change this in this project.";
  return text;
}

/**
 * THE STEP-UP CODE SURVIVES A ROUTE'S REWORDING. Today the API's step-up body is
 * `{"error":"step_up_required"}` and `describeApiError` keeps that word, so these routes already
 * passed it on; a refusal that also carries a `message` or a `detail`, which a route prefers,
 * would replace it, and then the browser's apiWrite could not see the API asking for "Confirm
 * it's you". A route that puts its own sentence in `error` spreads this in:
 * `{ error: sentence, ...stepUpCode(data) }`. Tested in tests/easy-mode-asks-confirm-its-you.test.tsx.
 */
export function stepUpCode(data: unknown): { code?: "step_up_required" } {
  const said = (v: unknown, depth = 0): boolean => v === "step_up_required"
    || (depth < 3 && !!v && typeof v === "object"
        && ["error", "code", "detail"].some((k) => said((v as Record<string, unknown>)[k], depth + 1)));
  return said(data) ? { code: "step_up_required" } : {};
}

/** Identity refusal codes as words, for display layers (the toast) that must never show a code.
 *  Only an exact code is replaced; any other text is returned as it is. */
const CODE_WORDS: Record<string, string> = {
  step_up_required: "Confirm it's you, then try again.",
  step_up_not_confirmed: "Confirm it's you, then try again.",
  step_up_cancelled: "Not sent: you cancelled the check. Try again to confirm it's you.",
  unauthenticated: "Your session ended. Sign in again.",
  csrf_failed: "This page is out of date. Reload it and try again.",
  forbidden: "You do not have permission to do this.",
};

export function codeInWords(message: string): string {
  const said = String(message ?? "").trim();
  if (CODE_WORDS[said]) return CODE_WORDS[said];
  // The console's own "<outcome>, <code>" toasts ("Test failed, step_up_required") keep their
  // outcome; any other sentence that happens to end in a code-like word keeps all its detail.
  const ours = /^(Test failed|Not saved|Not sent|Failed), ([a-z_]+)$/.exec(said);
  if (ours && CODE_WORDS[ours[2]]) return `${ours[1]}, ${CODE_WORDS[ours[2]]}`;
  return message;
}
