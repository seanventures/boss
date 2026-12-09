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

/** The lengths the engine cuts a stored title at (a run's title from its brief: 80; a decision's
 *  question: 120). A title exactly that long, ending inside a word, was cut there. */
const ENGINE_CUTS = new Set([80, 120]);

/** A TITLE CUT MID-WORD READS AS A CUT (re-walk 4 R4-16/R4-17: "…gets it going aga: steer",
 *  "(urgent 1h, hi"). The engine stored the first N characters; a person reads whole words and an
 *  ellipsis. An unclosed bracket clause the cut left behind goes too ("(urgent 1h, hi" → "…").
 *  A title that was not cut is returned unchanged. */
export function healCut(text: string, cuts: ReadonlySet<number> = ENGINE_CUTS): string {
  const t = text.replace(/\s+$/, "");
  const cut = cuts.has(text.length) && /[\p{L}\p{N}]$/u.test(t);
  const open = Math.max(t.lastIndexOf("("), t.lastIndexOf("["));
  const unclosed = open >= 0 && !/[)\]]/.test(t.slice(open));
  if (!cut && !unclosed) return text;
  let out = unclosed ? t.slice(0, open) : t.replace(/\s*\S+$/, "");
  if (!out.trim()) out = t.replace(/\s*\S+$/, "") || t;
  return `${out.replace(/[\s,;:—–-]+$/, "")}…`;
}

/** Words for the engine's own keys in a learned item's title (the supervisor's reasons and
 *  actions, a decision's chosen option): what the person reads instead of `round_cap`. */
const KEY_WORDS: Record<string, string> = {
  round_cap: "the repair-round cap", repeated_failure: "the same failure again", environment_only: "only environment faults",
  stalled: "no progress", refusal: "a refusal", fix_app: "fix the app", steer: "steer the build", retry: "retry",
  abort: "stop the build", escalate: "ask a person",
};
const keyWords = (key: string): string => KEY_WORDS[key] ?? key.replace(/_/g, " ");

/** A LEARNED ITEM'S TITLE, IN WORDS (re-walk 4 R4-16). The engine titles a decision
 *  "<question, cut at 120>: <chosen key>" ("…gets it going aga: steer") and names its reasons by
 *  key ("round_cap"). Read: the question whole-worded, "chose <words>", keys as words, run ids as
 *  tidyIds reads them. Display only: the stored title is left as it is (the tooltip keeps it). */
export function learnedTitle(title: string): string {
  const t = title.trim();
  const body = (s: string) => tidyRunIds(s).replace(/(?<![\w/=.-])([a-z]+(?:_[a-z]+)+)(?![\w/=.-])/g, (_x, k: string) => keyWords(k));
  const m = /^([\s\S]+?):\s*([a-z][a-z0-9]*(?:_[a-z0-9]+)*)$/.exec(t);
  if (m) return `${body(healCut(m[1], new Set([120])))}: chose ${keyWords(m[2])}`;
  return body(t);
}
