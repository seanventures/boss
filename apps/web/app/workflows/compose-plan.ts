/**
 * The New project composer's plan, as pure functions: which paths it offers in each mode, the
 * timeline a path draws, who does each step, what a start sends, and the words around them.
 *
 * Kept apart from the component so every rule the screen shows can be tested without a browser
 * (tests/new-project-compose.test.ts), and so the two modes — a new app, and a feature added to
 * an app that already exists — read their differences from one table rather than from two
 * screens that drift.
 */

/** The composer's two jobs: a new app, or a feature on an app that exists (the everyday one).
 *  There is no "template" job any more (operator, 2026-10-13): login and payments are
 *  CONNECTORS either job can add, and the starters are IDEAS a new app starts from. */
export type ComposeMode = "new" | "add";

/** A path card. `key` is a workflow key, or `@quick` / `@spec` for the two change routes that
 *  are not workflows (the feedback proposal and the spec-first panel). */
export type PathCard = { key: string; short: string; tip: string; recommended?: boolean };

/** A new app: the five catalogue paths, smallest to largest. Standard is the one to pick. */
export const NEW_PATHS: PathCard[] = [
  { key: "fast_fix", short: "Fast fix", tip: "A small, known fix. No panel." },
  { key: "minor_feature", short: "Small", tip: "A small addition. Skips research." },
  { key: "standard_product_delivery", short: "Standard", tip: "Research, a panel, a spec you approve, then the build.",
    recommended: true },
  { key: "major_feature", short: "Major", tip: "A big change. More review, more gates." },
  { key: "research_led_discovery", short: "Discovery", tip: "Find out first. Ends in a decision, not code." },
];

export const QUICK = "@quick";
export const SPEC = "@spec";

/** Adding to an app: every one of these builds ONTO the app's branch, never a fresh scaffold. */
export const ADD_PATHS: PathCard[] = [
  { key: QUICK, short: "Quick change", tip: "An agent scopes it; you confirm the proposal before anything runs." },
  { key: "minor_feature", short: "Small", tip: "A panel scopes it, then it is built on the app's branch.",
    recommended: true },
  { key: SPEC, short: "Discuss it first", tip: "You talk it through with the agent panel, it writes a spec for this feature, then it is built onto the app." },
  { key: "major_feature", short: "Major", tip: "A big change, fully reviewed, on the app's branch." },
];

/** The default path for a mode: the recommended one when this project has it installed.
 *  A FIRST-TIME PERSON adding a feature discusses it with the agents first (SPEC, "Discuss it
 *  first"); every other path stays one click away. Experienced people keep the recommended one. */
export function defaultPath(mode: ComposeMode, installed: readonly string[],
                            who: { firstTime?: boolean | null } = {}): string {
  if (mode === "add" && who.firstTime === true) return SPEC;
  const rec = (mode === "new" ? NEW_PATHS : ADD_PATHS).find((p) => p.recommended)!;
  if (rec.key.startsWith("@") || installed.includes(rec.key)) return rec.key;
  return mode === "add" ? QUICK : "";
}

/** The cards a mode draws: its table, less any workflow this project does not have. */
export function pathCards(mode: ComposeMode, installed: readonly string[]): PathCard[] {
  return (mode === "new" ? NEW_PATHS : ADD_PATHS)
    .filter((p) => p.key.startsWith("@") || installed.includes(p.key));
}

/** A step as the installed list carries it (delivery-workflows-ui `Installed.steps`). */
export type InstalledStep = { id: string; label?: string; kind?: string; approval?: string;
                              captain?: string; agent_work?: boolean; capability?: string | null;
                              /** The name a person reads (the capability's label), from the
                               *  server's step outline: `label` can be a raw capability key. */
                              title?: string;
                              /** A Deploy step's words, from the server's one answer
                               *  (deploy_policy.step_answer) — never written here. */
                              says?: string; policy?: string };

/** Who does a step: an agent (its captain), BOSS's own machinery, or you at a gate. */
export type Who = { kind: "agent"; role: string } | { kind: "boss" } | { kind: "you" };

export type TimelineStep = { id: string; name: string; line: string; who: Who;
                             /** The regression check every change to an app passes. */
                             keep?: boolean;
                             /** The merge approval a build raises: an ask, not a step of the workflow. */
                             merge?: boolean;
                             /** Another question asked between steps (a spec approval on a
                             *  workflow with no spec_review step). Counted, not numbered. */
                             ask?: boolean;
                             /** A Deploy step (any id: deploy, deploy_again, inc2_deploy). */
                             deploy?: boolean };

/** One time the operator will be asked, as GET /v1/delivery-workflows/asks lists it — the one
 *  source the cards, the timeline and the footer count from. */
export type Ask = { step_id: string; label?: string; kind: "gate" | "spec" | "merge"; who: "you" | "boss";
                    /** A Deploy step's words and, when the environment's policy ships it
                     *  unasked, that environment — the runner's own answer (deploy_policy). */
                    says?: string; policy?: string; promised?: boolean };
export type Asks = { prd_auto_approve?: boolean; workflows?: Record<string, Ask[]>;
                     routes?: Record<string, Ask[]> };

/** Plain names and one-line descriptions, by step id. The mockup's words. */
const WORDS: Record<string, [string, string]> = {
  research: ["Research", "Looks at what exists and what users need"],
  meeting: ["Panel", "Agents debate it and write the spec"],
  spec_review: ["Approve the spec", "You read the spec before any code"],
  "spec_review@auto": ["Spec sign-off", "The panel's decision approves it"],
  architecture: ["Architecture", "The architect designs it; you approve the design"],
  build: ["Build", "Branch, code and tests"],
  preview: ["Preview", "A running copy you can click"],
  plrr: ["Launch check", "Production-readiness review"],
  report: ["Report", "What was built, what it cost"],
  // A DEPLOY'S LINE IS THE SERVER'S (ask.says / step.says, deploy_policy.step_answer): the
  // promise and the behaviour come from one function. These two are only for a plan drawn
  // with no server answer at all, and neither promises what a policy could take away.
  deploy: ["Deploy", "Ships only when you say yes"],
  "deploy@auto": ["Deploy", "Your environment's deploy policy decides"],
  monitor: ["Watch", "Keeps an eye on it after launch"],
  notify: ["Notify", "Tells the channel it is live"],
  ux_review: ["UX sign-off", "You use the preview and sign off"],
  document: ["Write it up", "A decision document, not code"],
  review: ["Review", "Agents review the change"],
  test: ["Test", "The suite runs"],
};

/** The same steps, said about a change to an app that already exists. */
function addWords(app: string): Record<string, [string, string]> {
  return {
    meeting: ["Scope the change", "The panel reads the app and agrees what changes"],
    build: ["Build on its branch", `Adds to ${app || "the app"} — no re-scaffold`],
    preview: ["Preview", "The app with the new feature, running"],
    report: ["Report", "What changed, what it cost"],
  };
}

export const KEEP_STEP: TimelineStep = {
  id: "keep", name: "Keep what works", line: "Its existing tests must still pass before the PR",
  who: { kind: "agent", role: "qa" }, keep: true,
};

/** The merge question every build raises ("approve to merge"). */
export function mergeStep(who: "you" | "boss" = "you", after = "build", says?: string): TimelineStep {
  // THE SERVER'S WORDS FIRST (workflow_asks.merge_answer_for — the same route the merge card
  // takes): the promise names its condition ("a failing check waits for you"), never only the
  // happy path (video 2, round 3). These defaults are for a plan drawn with no server answer.
  const line = (says ?? "").trim();
  return who === "you"
    ? { id: `merge-${after}`, name: "Merge", line: line || "You approve the PR before it lands", who: { kind: "you" }, merge: true }
    : { id: `merge-${after}`, name: "Merge", line: line || "BOSS merges it when its checks pass; a failing check waits for you",
        who: { kind: "boss" }, merge: true };
}

/** Build-like steps: each raises its own merge question. */
const BUILDS = new Set(["build", "retry_build"]);

/** Whether a step stops for a person: the catalogue's own gate list when it has one (the PRD
 *  approval is answered by the panel and is not one), else the step's effective approval. */
export function stopsForYou(step: InstalledStep, gates?: readonly string[] | null,
                            automatic?: readonly string[] | null): boolean {
  if (gates) return gates.includes(step.id);
  if (automatic?.includes(step.id)) return false;
  return String(step.approval ?? "") === "manual";
}

/** Who answers for a step that is not a gate: its captain, else BOSS. */
function whoDoes(step: InstalledStep): Who {
  return step.captain ? { kind: "agent", role: step.captain } : { kind: "boss" };
}

/** A step with no label, said in words: `investigate_incident` → "Investigate incident" (the
 *  start form's rail drew the raw key, cut under the agent's face; UI re-walk 2 M-2). */
export function stepWords(id: string): string {
  const words = String(id || "").replace(/[_.-]+/g, " ").replace(/\s+/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : id;
}

/** A name that is a key, not words: lowercase, no spaces (`investigate_incident`, `report`). */
export function isRawKey(name: string | null | undefined): boolean {
  return /^[a-z0-9]+(?:[_.-][a-z0-9]+)*$/.test(String(name ?? "").trim());
}

/**
 * THE NAME A RAIL ROW SHOWS, for every row on every path (re-walk 3 M-2). The step outline's
 * `label` falls back to the capability key (`investigate_incident`, `wait_for_ci`), and only an
 * unlabelled step was said in words, so Incident Response drew five raw keys. A name a person
 * gave wins; then the server's readable title; then the key, said in words.
 */
export function railName(name: string | null | undefined, step?: Pick<InstalledStep, "id" | "title">): string {
  for (const candidate of [name, step?.title]) {
    const text = String(candidate ?? "").trim();
    if (text && !isRawKey(text)) return text;
  }
  return stepWords(String(name ?? "").trim() || step?.id || "");
}

/** A workflow's steps as the timeline draws them. In add mode the change is said as a change,
 *  and "Keep what works" follows the build: the app's existing tests gate the PR. */
export function timelineOf(o: { steps: readonly InstalledStep[]; gates?: readonly string[] | null;
                                automatic?: readonly string[] | null; mode: ComposeMode; app?: string;
                                asks?: readonly Ask[] | null }
): TimelineStep[] {
  const words = o.mode === "add" ? { ...WORDS, ...addWords(o.app ?? "") } : WORDS;
  const out: TimelineStep[] = [];
  // A WORKFLOW WITH ITS OWN MERGE STEP (Onboard a config file) is asked to merge THERE: never a
  // second "Merge" drawn after the build, before Review, beside a lowercase "merge".
  const ownMerge = o.steps.find((s) => s.id === "merge" || s.capability === "merge");
  for (const s of o.steps) {
    if (s === ownMerge) {
      // The build's merge question is the one this step asks; you, unless the server says BOSS.
      const ask = o.asks?.find((a) => a.kind === "merge");
      const m = mergeStep(ask?.who ?? "you", s.id, ask?.says);
      out.push({ id: s.id, name: m.name, line: m.line, who: m.who });
      continue;
    }
    // THE SERVER'S ANSWER when it gave one: who is asked at this step (a gate, or the spec
    // approval, which is the panel's or yours by the project's setting). Else the catalogue's.
    const ask = o.asks?.find((a) => a.step_id === s.id && a.kind !== "merge");
    // A spec approval on the panel's own step (no spec_review step): the panel still runs it,
    // and the approval is drawn as its own question after it.
    const specAfter = ask?.kind === "spec" && s.id !== "spec_review" ? ask : undefined;
    const gate = o.asks ? (ask?.who === "you" && !specAfter) : stopsForYou(s, o.gates, o.automatic);
    // A PRD approval the panel answers is not yours: said as what it is, not "Approve the spec".
    const [name, wordsLine] = (!gate && words[`${s.id}@auto`]) || words[s.id] || [railName(s.label, s), ""];
    // A DEPLOY SAYS WHAT THE SERVER SAYS IT WILL DO (deploy_policy.step_answer). "Ships only
    // when you say yes" beside a step the staging policy shipped unasked was the D2 promise
    // nobody kept (2026-10-18).
    const isDeploy = s.capability === "deploy" || s.id === "deploy";
    // "You say yes" exactly when you are asked; otherwise the policy's own words, or that the
    // policy decides when no project answer names it.
    const line = !isDeploy ? wordsLine
      : gate ? WORDS.deploy[1]
      : (ask?.who === "boss" && ask.says) || (s.policy && s.says) || WORDS["deploy@auto"][1];
    out.push({ id: s.id, name: s.label && !words[s.id] ? railName(s.label, s) : name, line,
               who: gate ? { kind: "you" } : whoDoes(s), ...(isDeploy ? { deploy: true } : {}) });
    if (specAfter?.who === "you") {
      out.push({ id: `spec-${s.id}`, name: "Approve the spec", line: "You read the spec before any code",
                 who: { kind: "you" }, ask: true });
    }
    if (o.mode === "add" && s.id === "build") out.push(KEEP_STEP);
    // EVERY BUILD ASKS TO MERGE. Listed where it is asked, so the count is every question.
    const merge = ownMerge ? undefined : o.asks ? o.asks.find((a) => a.kind === "merge" && a.step_id === s.id)
      : BUILDS.has(s.id) ? { who: "you" as const } : undefined;
    if (merge) out.push(mergeStep(merge.who, s.id, "says" in merge ? merge.says : undefined));
  }
  // EVERY ROW, whichever branch above drew it, shows words, never a key.
  return out.map((row) => (isRawKey(row.name) ? { ...row, name: railName(row.name) } : row));
}

/** The two change routes that are not workflows, drawn the same way. */
export function routeTimeline(key: string, app: string, asks?: readonly Ask[] | null): TimelineStep[] {
  const build: TimelineStep = { id: "build", name: "Build on its branch",
                                line: `Adds to ${app || "the app"} — no re-scaffold`,
                                who: { kind: "agent", role: "engineering_captain" } };
  const mergeAsk = asks?.find((a) => a.kind === "merge");
  const merge = mergeStep(mergeAsk?.who ?? "you", "build", mergeAsk?.says);
  if (key === QUICK) {
    return [
      { id: "scope", name: "Scope it", line: "An agent proposes the change", who: { kind: "agent", role: "pm" } },
      { id: "confirm", name: "Confirm it", line: "Nothing runs until you say so", who: { kind: "you" } },
      build, KEEP_STEP, merge,
      { id: "preview", name: "Preview", line: "The app with the change, running", who: { kind: "agent", role: "engineering_captain" } },
    ];
  }
  const spec = asks?.find((a) => a.kind === "spec");
  const yours = spec ? spec.who === "you" : true;
  return [
    { id: "meeting", name: "Spec the feature", line: "A panel writes the spec for this feature",
      who: { kind: "agent", role: "pm" } },
    yours ? { id: "spec_review", name: "Approve the spec", line: "You read it before any code", who: { kind: "you" } }
      : { id: "spec_review", name: "Spec sign-off", line: "The panel's decision approves it", who: { kind: "boss" } },
    build, KEEP_STEP, merge,
    { id: "preview", name: "Preview", line: "The app with the feature, running", who: { kind: "agent", role: "engineering_captain" } },
  ];
}

/** "N steps · you approve K times", counted from what the timeline draws (Keep what works is
 *  part of the build, not a step of its own). `prs` counts the merge rows the rail draws as "PR",
 *  so a header never says "9 steps" over ten rows (re-walk 3 Q-10). */
export function counts(steps: readonly TimelineStep[]): { steps: number; approvals: number; prs: number } {
  return { steps: steps.filter((s) => !s.keep && !s.merge && !s.ask).length,
           approvals: steps.filter((s) => s.who.kind === "you").length,
           prs: steps.filter((s) => s.merge).length };
}

/** THE ONE WAY A PLAN'S SIZE IS SAID: the card, the plan header and the footer all read it, from
 *  the rail's own rows: "9 steps + PR", "4 steps", "12 steps + 2 PRs". */
export function stepsWord(c: { steps: number; prs?: number }): string {
  const steps = c.steps === 1 ? "1 step" : `${c.steps} steps`;
  const prs = c.prs ?? 0;
  return prs === 0 ? steps : prs === 1 ? `${steps} + PR` : `${steps} + ${prs} PRs`;
}

export function approvalsWord(n: number): string {
  return n === 0 ? "0 approvals" : n === 1 ? "1 approval" : `${n} approvals`;
}

export function youApproveWord(n: number): string {
  return n === 0 ? "no approvals" : n === 1 ? "you approve once" : `you approve ${n} times`;
}

/** What one workflow has cost before, from GET /v1/delivery-workflows/costs. */
export type CostHistory = { runs: number; low_usd: number; high_usd: number; metered?: boolean };

function dollars(n: number): string {
  if (n < 1) return n > 0 ? `$${n.toFixed(2)}` : "$0";
  return `$${Math.round(n)}`;
}

/** "$4–$7", or "$3" when the range is one number; null without history (the line is hidden). */
export function costRange(c: CostHistory | null | undefined): string | null {
  if (!c || !c.runs || !(c.high_usd > 0)) return null;
  const lo = dollars(c.low_usd);
  const hi = dollars(c.high_usd);
  return lo === hi ? hi : `${lo}–${hi}`;
}

/** The history a path's cost line reads: a workflow's own, or quick changes' (`@change`). */
export function costKey(path: string): string {
  return path === QUICK ? "@change" : path === SPEC ? "@spec" : path;
}

// ── Apps ──────────────────────────────────────────────────────────────────────────────────

const letters = (s: string) => s.toLowerCase().replace(/[^a-z]/g, "");

/** The template idea an app was built from, matched by name (Lead-Triage Inbox ↔ Lead triage
 *  inbox); null when none matches and the card draws a monogram instead. */
export function matchIdea<T extends { title: string }>(app: string, ideas: readonly T[]): T | null {
  const n = letters(app);
  if (n.length < 4) return null;
  for (const idea of ideas) {
    const k = letters(idea.title);
    if (k.slice(0, 10) === n.slice(0, 10) || (k.length > 5 && n.includes(k)) || (n.length > 5 && k.includes(n))) {
      return idea;
    }
  }
  return null;
}

/** An app's monogram: two initials and a hue fixed by its name. */
export function monogram(app: string): { initials: string; hue: number } {
  const words = app.match(/[A-Za-z0-9]+/g) ?? [];
  const initials = words.slice(0, 2).map((w) => w[0]).join("").toUpperCase() || "?";
  const hue = ([...app].reduce((n, ch) => n + ch.charCodeAt(0), 0) * 37) % 360;
  return { initials, hue };
}

/** The app card's second line: its PR and how many builds. */
export function appLine(a: { prNumber?: number; prState?: string; word: string; builds: { length: number } }): string {
  const n = a.builds.length;
  const pr = a.prNumber ? `PR #${a.prNumber} ${a.prState ?? "open"}` : a.word;
  return `${pr} · ${n} build${n === 1 ? "" : "s"}`;
}

/** Does this app match the search box? Name, brief or repository. */
export function appMatches(a: { app: string; brief?: string; repo?: string }, q: string): boolean {
  const t = q.trim().toLowerCase();
  return !t || a.app.toLowerCase().includes(t) || (a.brief ?? "").toLowerCase().includes(t)
    || (a.repo ?? "").toLowerCase().includes(t);
}

/** The app a deep link names: by its key, or by any of its builds. */
export function findApp<T extends { key: string; builds: { runId: string }[] }>(apps: readonly T[], id: string | null | undefined): T | null {
  if (!id) return null;
  return apps.find((a) => a.key === id) ?? apps.find((a) => a.builds.some((b) => b.runId === id)) ?? null;
}

// ── What a start sends in add mode ──────────────────────────────────────────────────────────

/** The check every change starts with. */
export const KEEPS_WORKING = "Everything that worked before still works";

/** The chips' kinds, toggled: each one's expected outcome is a Done-when check. */
export function toggleKind(picked: readonly string[], key: string): string[] {
  return picked.includes(key) ? picked.filter((k) => k !== key) : [...picked, key];
}

/** The checks with a chip's outcome added or taken away, keeping what the operator typed. */
export function checksWithKind(checks: readonly string[], expected: string, on: boolean): string[] {
  const outcome = expected.charAt(0).toUpperCase() + expected.slice(1);
  const rest = checks.filter((c) => c !== outcome);
  return on ? [...rest.filter((c) => c !== KEEPS_WORKING), outcome,
               ...(rest.includes(KEEPS_WORKING) ? [KEEPS_WORKING] : [])] : rest;
}

/** A title for the change: the app's name and the first words of what it should gain. */
export function changeTitle(app: string, gain: string): string {
  const first = gain.trim().split(/[.\n]/)[0].trim();
  const short = first.length > 60 ? `${first.slice(0, 57)}…` : first;
  return short ? `${app}: ${short}` : app;
}

/** What a workflow run started on an app is given. `extends_run_id` is the contract with the
 *  engine: the build step builds onto that run's branch (create_code_task → start_followup_task). */
export function featureInput(o: { app: string; runId: string; gain: string; kinds: readonly string[];
                                  checks: readonly string[]; links: readonly string[] }) {
  const directive = [o.gain.trim(), o.kinds.length ? `Kind of change: ${o.kinds.join(", ")}` : ""]
    .filter(Boolean).join("\n");
  const criteria = o.checks.map((c) => c.trim()).filter(Boolean);
  const links = o.links.map((l) => l.trim()).filter((l) => /^https?:\/\//i.test(l));
  return {
    title: changeTitle(o.app, o.gain), directive, extends_run_id: o.runId,
    ...(criteria.length ? { acceptance_criteria: criteria } : {}),
    ...(links.length ? { reference_links: links } : {}),
  };
}

/** The quick change's message and its Done when, as the feedback proposal reads them. */
export function quickChange(o: { gain: string; kinds: readonly string[]; checks: readonly string[];
                                 links: readonly string[] }): { message: string; expected: string } {
  const links = o.links.map((l) => l.trim()).filter(Boolean);
  const message = [o.gain.trim(), o.kinds.length ? `Kind of change: ${o.kinds.join(", ")}` : "",
                   links.length ? `Read first: ${links.join(" ")}` : ""].filter(Boolean).join("\n");
  return { message, expected: o.checks.map((c) => c.trim()).filter(Boolean).join("; ") };
}

// ── Remembering the mode ────────────────────────────────────────────────────────────────────

const MODE_KEY = "boss.compose.mode";

/** The mode last used, per browser. A convenience: anything unreadable is "new". */
export function rememberedMode(): ComposeMode {
  try {
    const m = window.localStorage.getItem(MODE_KEY);
    // An old "template" choice (the retired tab) opens New app, where the ideas are.
    return m === "add" ? "add" : "new";
  } catch {
    return "new";
  }
}

export function rememberMode(mode: ComposeMode): void {
  try { window.localStorage.setItem(MODE_KEY, mode); } catch { /* private mode */ }
}

/** A readiness item as the plan's dot row says it: two words, the full label in its tooltip. */
const READY_WORDS: Record<string, [string, string]> = {
  model: ["Models ready", "No model"],
  repository: ["Repo connected", "No repo"],
  deployment_target: ["Deploy target", "No deploy target"],
  budget: ["Budget OK", "Over budget"],
  email: ["Email ready", "No email"],
  notify_channel: ["Channel ready", "No channel"],
};

export function readyWord(key: string, label: string, missing: boolean): string {
  const w = READY_WORDS[key];
  if (w) return missing ? w[1] : w[0];
  if (key.startsWith("role:")) return missing ? "No approver" : "Approver set";
  if (key.startsWith("channel:")) return missing ? "No channel" : "Channel ready";
  return label;
}

/** "Lands as", from the app's real state: an open PR is updated by the build (it pushes to that
 *  PR's branch); a merged or closed one means a new PR; no PR yet, a PR on its branch. */
export function landsAs(a: { prNumber?: number; prState?: string } | null): string {
  if (!a) return "—";
  if (a.prNumber && (a.prState ?? "open") === "open") return `Updates PR #${a.prNumber}`;
  if (a.prNumber) return "A new PR";
  return "A PR on its branch";
}

/** "Working today" only when something shows it working: a live preview or a healthy latest
 *  deploy. Otherwise the PR is all that is known. */
export function workingWord(a: { preview: { status: string } | null; deploys: { ok: boolean }[];
                                 prNumber?: number; prState?: string; word: string }): { working: boolean; text: string } {
  const live = a.preview?.status === "running" || a.preview?.status === "verified" || a.deploys[0]?.ok === true;
  if (live) return { working: true, text: "Working today — the change is added, nothing is rebuilt" };
  if (a.prNumber) return { working: false, text: `PR #${a.prNumber} ${a.prState ?? "open"}` };
  return { working: false, text: `Its newest build: ${a.word}` };
}

/** A notify channel as BOSS reads it: a bare address is an email channel. */
export function normalizeChannel(value: string): string {
  const v = value.trim();
  return /^[^\s:@]+@[^\s@]+\.[^\s@]+$/.test(v) ? `email:${v}` : v;
}
