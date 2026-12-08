/**
 * THE ONE WAY A PANEL REWRITES THE ADDRESS BAR (re-walk 3 Q-6).
 *
 * Next's app router patches `history.pushState`/`replaceState`: a call whose state carries its
 * own markers (`__NA`, which `window.history.state` always holds inside the console) is taken as
 * the router's own and NOT synced into the router. The address bar changes, the router keeps the
 * old URL, and the router's next commit (a refresh, a modal opening) writes that old URL back.
 *
 * That is how Knowledge Graph's one-shot `kg_focus=dq-rulebook` came back: the arrival dropped
 * it with `replaceState(window.history.state, …)`, and opening Add a project re-added it and it
 * stayed. Every panel writes the URL through here, with a null state, so the router always
 * learns the new URL (tests/url-writes-reach-the-router.test.ts keeps it that way).
 */

/** Replace the current entry's URL (no new history entry). */
export function replaceUrl(href: string): void {
  try { window.history.replaceState(null, "", href); } catch { /* not a browser */ }
}

/** Push a new history entry for `href` (Back returns to where you were). */
export function pushUrl(href: string): void {
  try { window.history.pushState(null, "", href); } catch { /* not a browser */ }
}
