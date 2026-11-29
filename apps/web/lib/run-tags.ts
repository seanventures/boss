/**
 * Run tags and bulk run actions, the parts with no React in them (BOSSAPP-1519).
 *
 * The rules themselves are the API's (boss_engine/services/run_tags.py, run_bulk.py): this file
 * only shapes what the Runs view sends and says what came back. A term the API would refuse is
 * caught here so a chip never sits on the screen filtering nothing, with the same rule words.
 */

/** keys: a letter, then a-z 0-9 _ . : -, at most 64; values at most 256 (run_tags.py). */
const KEY = /^[a-z][a-z0-9_.:-]{0,63}$/;
export const MAX_FILTER_TERMS = 8;

/** One filter chip from what was typed: `k=v`, or a bare `k` meaning "has k". */
export function parseTagTerm(raw: string): { term: string } | { error: string } {
  const text = raw.trim();
  if (!text) return { error: "Type a tag, key=value" };
  const at = text.indexOf("=");
  const key = (at < 0 ? text : text.slice(0, at)).trim().toLowerCase();
  const value = at < 0 ? null : text.slice(at + 1).trim();
  if (!KEY.test(key)) return { error: "A key starts with a letter and uses a-z 0-9 _ . : -" };
  if (value !== null && value.length > 256) return { error: "A value is at most 256 characters" };
  return { term: value === null ? key : `${key}=${value}` };
}

/** Add a chip, once, within the API's limit on terms. */
export function addTerm(terms: string[], term: string): string[] {
  if (terms.includes(term) || terms.length >= MAX_FILTER_TERMS) return terms;
  return [...terms, term];
}

/** The runs list's filter, passed through by the proxy: chips one per line (a value never holds
 *  a newline) become repeated `tag=`; `status` is comma-separated. */
export function runFilterQuery(params: URLSearchParams): string {
  const out = new URLSearchParams();
  for (const term of (params.get("tag") ?? "").split("\n")) {
    if (term.trim()) out.append("tag", term.trim());
  }
  for (const status of (params.get("status") ?? "").split(",")) {
    if (status.trim()) out.append("status", status.trim());
  }
  const text = out.toString();
  return text ? `&${text}` : "";
}

export type BulkAction = "cancel" | "rerun" | "purge";

/** What a bulk action selects: the chips, narrowed to the ticked runs when any are ticked. */
export function bulkFilter(projectId: string, terms: string[], selected: string[]) {
  return {
    project_id: projectId,
    ...(terms.length ? { tag: terms } : {}),
    ...(selected.length ? { run_ids: selected } : {}),
  };
}

export type BulkPreview = {
  action: BulkAction;
  matched: number;
  count: number;
  run_ids: string[];
  /** A digest of exactly `run_ids`: sent back to act, so the runs acted on are the runs shown. */
  selection: string;
  remaining: number;
  limit: number;
  refused_count: number;
  refused: Array<{ id: string; reason: string }>;
  not_applicable?: { count: number; reason: string };
};

export const BULK_VERB: Record<BulkAction, string> = {
  cancel: "Stop", rerun: "Run again", purge: "Purge",
};

/** The sentence over the confirm buttons: what will happen, and to how many. */
export function previewSentence(p: BulkPreview): string {
  const verb = BULK_VERB[p.action];
  if (!p.count) {
    return p.matched
      ? `${p.matched} run${p.matched === 1 ? "" : "s"} match, and none can be ${p.action === "cancel" ? "stopped" : p.action === "rerun" ? "run again" : "purged"}.`
      : "No run matches.";
  }
  const left = p.refused_count ? ` ${p.refused_count} left out.` : "";
  const more = p.remaining ? ` ${p.remaining} more after this batch of ${p.limit}.` : "";
  return `${verb} ${p.count} run${p.count === 1 ? "" : "s"}?${left}${more}`;
}

/** The line after the action ran. */
export function resultSentence(action: BulkAction, body: Record<string, unknown>): string {
  const done = (action === "cancel" ? body.cancelled : action === "purge" ? body.deleted
    : body.started) as unknown[] | undefined;
  const n = done?.length ?? 0;
  const refused = ((body.refused as unknown[] | undefined) ?? []).length;
  const already = ((body.already as unknown[] | undefined) ?? []).length;
  const word = action === "cancel" ? "Stopped" : action === "purge" ? "Purged" : "Started again";
  return `${word} ${n} run${n === 1 ? "" : "s"}.`
    + (already ? ` ${already} already started by this press.` : "")
    + (refused ? ` ${refused} refused, each with why below.` : "")
    + (action === "purge" && n ? " Recorded in the audit log." : "");
}
