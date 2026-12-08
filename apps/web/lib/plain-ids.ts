/**
 * RAW IDS IN PROSE, AS A PERSON READS THEM: THE console's one rule (the engine's twin is
 * plain_words.plain_ids). Kept apart from lib/work-links so any reader of engine prose — the
 * Knowledge Graph's names and titles among them (re-walk 3, Q-7: "Learned so far" showed
 * "run crun_1343da4a350647…") — applies it without pulling in the Work model.
 */
/** Engine prose names builds by their raw id (`crun_ad50ce9f01e14534b230`); a person reads
 *  "build ad50ce9f" ("build crun_…" and "run crun_…" never read "build build …" or "run build …"), an error code before its colon
 *  reads as words ("no_authority:" → "no authority:"). Shas are cut to 7. THE SAME RULE as the
 *  engine's plain_words.plain_ids (UI walk 2026-12-08, P-9); the raw text goes in a tooltip. */
export function tidyIds(text: string): string {
  return tidyRunIds(text)
    .replace(/(?<![\w/=.-])([a-z]+(?:_[a-z]+)+)(?=:\s)/g, (_m, code: string) => code.replace(/_/g, " "))
    .replace(/\b([0-9a-f]{7})[0-9a-f]{5,33}\b/g, "$1");
}

/** Only the run-id half of tidyIds: `crun_…` / `wfr_…` — ids only the engine writes. What a graph
 *  read's names and titles get (lib/kg-view localizeNames): those strings can be a person's own
 *  (a rule's title, edited and saved back), so the wider rules (snake_case before a colon, a
 *  long hex cut to 7) would rewrite their words on the next save. */
export function tidyRunIds(text: string): string {
  return text
    .replace(/(?<![=/\w])(?:(?:build|run)\s+)?crun_([0-9a-f]{8})[0-9a-f]*\b/gi, (_m, id: string) => `build ${id.toLowerCase()}`)
    .replace(/(?<![=/\w])(?:run\s+)?wfr_([0-9a-z]{8})[0-9a-z]*\b/gi, (_m, id: string) => `run ${id.toLowerCase()}`);
}
