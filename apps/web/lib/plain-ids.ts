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
 *  ellipsis, and an unclosed bracket clause THE CUT left behind goes too ("(urgent 1h, hi" → "…").
 *  Only a title that WAS cut (exactly an engine cut length, ending inside a word) is touched: a
 *  person's own "Add retry to webhook sender (idempotent" or "Make login faster :(" is theirs. */
export function healCut(text: string, cuts: ReadonlySet<number> = ENGINE_CUTS): string {
  const t = text.replace(/\s+$/, "");
  const cut = cuts.has(text.length) && /[\p{L}\p{N}]$/u.test(t);
  if (!cut) return text;
  const open = Math.max(t.lastIndexOf("("), t.lastIndexOf("["));
  const unclosed = open >= 0 && !/[)\]]/.test(t.slice(open));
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
const isKey = (key: string): boolean => Object.prototype.hasOwnProperty.call(KEY_WORDS, key);

/** A LEARNED ITEM'S TITLE, IN WORDS (re-walk 4 R4-16). The engine titles a DECISION
 *  "<question, cut at 120>: <chosen key>" ("…gets it going aga: steer") and names the supervisor's
 *  reasons by key ("round_cap"). For a decision only: the question whole-worded, ": chose <words>"
 *  when the chosen option is one of the engine's own keys (KEY_WORDS), and only those keys turned
 *  into words. Any other title — and any other word, snake_case or not — is left as written
 *  ("Default branch: main" stays). Run ids read as tidyRunIds reads them. Display only. */
export function learnedTitle(title: string, kind?: string | null, question?: string | null, statement?: string | null): string {
  if (kind !== "decision") return tidyRunIds(title);
  const t = title.trim();
  const body = (s: string) => tidyRunIds(s).replace(/(?<![\w/=.-])([a-z]+(?:_[a-z]+)*)(?![\w/=.-])/g, (x, k: string) => (isKey(k) && k.includes("_") ? KEY_WORDS[k] : x));
  const m = /^([\s\S]+?):\s*([a-z][a-z0-9]*(?:_[a-z0-9]+)*)$/.exec(t);
  if (m) {
    const asked = cutQuestion(m[1], question, statement);
    return `${body(asked)}: ${isKey(m[2]) ? `chose ${KEY_WORDS[m[2]]}` : m[2]}`;
  }
  return body(t);
}

/** THE QUESTION PART OF A DECISION'S TITLE, ENDED ON A WHOLE WORD (re-walk 5, R4-16). The engine
 *  stored `question[:120]`, then collapsed its spaces, so the cut is rarely exactly 120 long and
 *  a length rule misses it ("…gets it going aga", "…going again,"). The decision's own full
 *  question (detail.question) says for certain: a title part that is a strict prefix of it was
 *  cut, and loses its partial word and any trailing comma; one that equals it is left whole.
 *  Without the question, only the exact-120 rule applies, and a comma or semicolon left before
 *  the colon goes (no question ends on one). */
export function cutQuestion(part: string, question?: string | null, statement?: string | null): string {
  const p = part.replace(/\s+$/, "");
  // EVERY SOURCE OF THE FULL QUESTION (re-walk 6, R4-16): detail.question, and the statement the
  // engine writes as "Decided <key> for “<question>”: <reason>" — a supervisor's decision stored
  // only its chosen key as detail.question, so the statement is the one that still holds the words.
  const quoted = /“([^”]+)”/.exec(String(statement ?? ""))?.[1] ?? null;
  for (const source of [question, quoted]) {
    const full = String(source ?? "").replace(/\s+/g, " ").trim();
    if (full && p.length < full.length && full.startsWith(p)) {
      const midWord = /[\p{L}\p{N}]$/u.test(p) && /^[\p{L}\p{N}]/u.test(full.slice(p.length));
      let head = midWord ? p.replace(/\s*\S+$/, "") : p;
      if (!head.trim()) head = p;
      return `${head.replace(/[\s,;:—–-]+$/, "")}…`;
    }
    if (full && full === p) return p;
  }
  const healed = healCut(p, new Set([120]));
  if (healed !== p) return healed;
  // NO SOURCE HOLDS IT: an engine question is a sentence (it ends on . ? ! or a bracket). A long
  // one that ends inside a word was cut at a length nobody recorded: it ends on its last whole
  // word and an ellipsis. Short or punctuated titles are whole and stay as written.
  if (p.length >= 100 && /[\p{L}\p{N}]$/u.test(p)) {
    const head = p.replace(/\s*\S+$/, "");
    if (head.trim()) return `${head.replace(/[\s,;:—–-]+$/, "")}…`;
  }
  return p.replace(/[,;]+$/, "");
}
