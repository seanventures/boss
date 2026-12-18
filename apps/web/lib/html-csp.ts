/**
 * NO HTML THE CONSOLE RELAYS RUNS SCRIPT ON ITS ORIGIN BY DEFAULT (security audit C-01).
 *
 * The /v1 pass-through relays the API's answers on the console's own origin, where a script
 * could act as the signed-in operator. The API sends a no-script Content-Security-Policy with
 * every HTML answer (apps/api/app/html_pages.py); if one ever arrives without a policy, the
 * console adds this one rather than relay a page that may run anything.
 */
export const DEFAULT_RELAYED_HTML_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'";

/** Adds the default policy (and nosniff) to relayed headers carrying HTML with no CSP. */
export function guardRelayedHtml(headers: Headers): Headers {
  const type = (headers.get("content-type") ?? "").toLowerCase();
  if (type.startsWith("text/html") && !headers.get("content-security-policy")) {
    headers.set("content-security-policy", DEFAULT_RELAYED_HTML_CSP);
    headers.set("x-content-type-options", "nosniff");
  }
  return headers;
}
