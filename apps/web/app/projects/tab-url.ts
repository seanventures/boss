/**
 * EACH TAB'S OWN PLACE IN THE ADDRESS STAYS ON ITS TAB (P-11, re-walk 2 M-12). A tab that keeps
 * where you were in the URL (Runs: its filters, search and open run; Repo: its view, ref, path,
 * compare, search) owns those keys; moving to another tab drops every key the tab you go to does
 * not own, so Repo › Code at a sha never leaves `rv=code&ref=…` on Runs, and a reload or a shared
 * link never brings back a place that means nothing there. A tab that adds keys lists them here.
 */
import type { Tab } from "../../lib/project-experience";
import { REPO_PARAMS } from "./repo/repo-state";
import { RUNS_URL_KEYS } from "./tab-runs";

export const TAB_URL_KEYS: Partial<Record<Tab, readonly string[]>> = {
  runs: RUNS_URL_KEYS,
  repo: REPO_PARAMS,
};

/** The URL patch for moving to `to`: every other tab's own key, cleared. */
export function leaveTabsUrl(to: Tab): Record<string, null> {
  const keep = new Set(TAB_URL_KEYS[to] ?? []);
  const out: Record<string, null> = {};
  for (const [t, keys] of Object.entries(TAB_URL_KEYS)) {
    if (t === to) continue;
    for (const k of keys ?? []) if (!keep.has(k)) out[k] = null;
  }
  return out;
}
