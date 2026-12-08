/**
 * THE START CARD'S AGENTS (BOSSAPP-1568, wireframe boss-start-card-agents-wireframes.html):
 * who BOSS picked for every step of the work New work would start, and the person's swaps.
 *
 *   POST /v1/projects/{id}/work/staffing   the card: {steps[], start_agents, refused[], counts,
 *                                          model, can_start, can_add_agents}  (project:read; a read
 *                                          that writes nothing: the judgment already kept, or the rule's)
 *   POST /v1/projects/{id}/work/staffing/judge   the same card, the decision model asked once for
 *                                          these words and the judgment kept (workflow_run:start)
 *   POST /v1/projects/{id}/work            Start, with `step_agents` = the swaps (this run only)
 *
 * The card is collapsed by default (G1): one line, "Agents picked for N steps · Change". The
 * engine decides everything here — what may be swapped, who may take a step, what a swap moves
 * (Preview follows Build; whoever builds never checks) — and the console only shows it.
 */
import { apiWrite } from "./api-write";
import { a, isPxDemo, n, o, parseAgent, s, type Agent } from "./project-experience";

type R = Record<string, unknown>;

export type StepTag = "prompt" | "default" | "follows" | "fixed" | "you" | "picked" | "moved" | "auto";
export type Signal = { kind: string; label: string; value: string };
export type Candidate = Agent & {
  roleName: string; template: { id: string; name: string } | null; skills: string[]; score: number;
  eligible: boolean; blockedBy: "sod" | "skill" | "passport" | "paused" | null; blockedWhy: string;
  bossPick: boolean; isDefault: boolean;
};
export type TemplateOffer = { templateId: string; name: string; division: string; fit: number; why: string };
export type CardStep = {
  id: string; label: string; you: boolean; approve: string; agent: Agent | null; how: string; tag: StepTag;
  why: string; whyShort: string; defaultKey: string; follows: string; previous: string; swappable: boolean;
  lockedWhy: string; weak: boolean; defaultAgent: Agent | null; bestFit: number | null; suggest: TemplateOffer | null; signals: Signal[];
  candidates: Candidate[]; templates: TemplateOffer[];
};
export type Refused = { stepId: string; roleKey: string; reason: string };
export type AgentsCard = {
  enabled: boolean; available: boolean; reason: string; steps: CardStep[]; startAgents: Record<string, string>;
  refused: Refused[]; pending: boolean; canStart: boolean; canAddAgents: boolean;
  /** G9: whom a person who cannot start work asks (the project's owners, names only). */
  ask: string[];
  counts: { steps: number; agents: number; staffed: number; you: number; moved: number; weak: number };
  model: { connected: boolean; asked: boolean; status: string; cached: boolean; steps: number };
};

const TAGS: StepTag[] = ["prompt", "default", "follows", "fixed", "you", "picked", "moved", "auto"];
const BLOCKS = ["sod", "skill", "passport", "paused"] as const;

const offer = (v: unknown): TemplateOffer | null => {
  const x = o(v);
  return s(x.template_id) ? { templateId: s(x.template_id), name: s(x.name), division: s(x.division), fit: n(x.fit), why: s(x.why) } : null;
};

export function parseCard(v: unknown): AgentsCard {
  const x = o(v);
  const c = o(x.counts);
  const m = o(x.model);
  return {
    enabled: x.enabled !== false, available: x.available === true, reason: s(x.reason),
    steps: a(x.steps).map((z): CardStep => {
      const y = o(z);
      return {
        id: s(y.id), label: s(y.label), you: y.you === true, approve: s(y.approve), agent: parseAgent(y.agent), how: s(y.how),
        tag: (TAGS as string[]).includes(s(y.tag)) ? (s(y.tag) as StepTag) : "default",
        why: s(y.why), whyShort: s(y.why_short), defaultKey: s(y.default), follows: s(y.follows), previous: s(y.previous),
        swappable: y.swappable === true, lockedWhy: s(y.locked_why), weak: y.weak === true, defaultAgent: parseAgent(y.default_agent),
        bestFit: typeof y.best_fit === "number" ? y.best_fit : null, suggest: offer(y.suggest_template),
        signals: a(y.signals).map((g) => ({ kind: s(o(g).kind), label: s(o(g).label), value: s(o(g).value) })),
        candidates: a(y.candidates).map((q): Candidate => {
          const w = o(q);
          const t = o(w.template);
          const agent = parseAgent(w) ?? { name: s(w.role_key), role_key: s(w.role_key), avatar: "" };
          return {
            ...agent, roleName: s(w.role), template: s(t.name) ? { id: s(t.id), name: s(t.name) } : null,
            skills: a(w.skills).map((k) => s(k)).filter(Boolean), score: n(w.score), eligible: w.eligible === true,
            blockedBy: (BLOCKS as readonly string[]).includes(s(w.blocked_by)) ? (s(w.blocked_by) as Candidate["blockedBy"]) : null,
            blockedWhy: s(w.blocked_why), bossPick: w.boss_pick === true, isDefault: w.is_default === true,
          };
        }),
        templates: a(y.templates).map(offer).filter((t): t is TemplateOffer => t !== null),
      };
    }).filter((z) => z.id),
    startAgents: Object.fromEntries(Object.entries(o(x.start_agents)).map(([k, w]) => [k, s(w)])),
    refused: a(x.refused).map((r) => ({ stepId: s(o(r).step_id), roleKey: s(o(r).role_key), reason: s(o(r).reason) })),
    pending: x.pending === true, canStart: x.can_start !== false, canAddAgents: x.can_add_agents === true,
    ask: a(x.ask).map((v) => s(v)).filter(Boolean),
    counts: { steps: n(c.steps), agents: n(c.agents), staffed: n(c.staffed), you: n(c.you), moved: n(c.moved), weak: n(c.weak) },
    model: { connected: m.connected === true, asked: m.asked === true, status: s(m.status), cached: m.cached === true, steps: n(m.steps) },
  };
}

export const staffingPath = (projectId: string) => `/v1/projects/${encodeURIComponent(projectId)}/work/staffing`;
export const judgePath = (projectId: string) => `${staffingPath(projectId)}/judge`;

/** Is the judgment worth asking for this card? Only for a caller who may start work, once the
 *  words are settled (`judge` not false) and said, and while nothing is decided for them yet. */
export function wantsJudgment(body: R, card: AgentsCard | null): boolean {
  return Boolean(card && card.canStart && body.judge !== false && s(body.text).trim()
    && card.model.status !== "decided");
}

/** THE JUDGMENT (a write: the model call and the kept proposal, workflow_run:start): asked only
 *  after the read, for a caller the read said may start work (wantsJudgment). It answers the same
 *  card; the server never waits past the card's cap (`pending`: the card reads again shortly).
 *  Null when it could not be had: the read's card stands. */
export async function judgeStartCardAgents(projectId: string, body: R, picks: Record<string, string>,
                                           signal?: AbortSignal): Promise<AgentsCard | null> {
  if (isPxDemo()) return null;
  try {
    const res = await apiWrite(judgePath(projectId), {
      method: "POST", headers: { "Content-Type": "application/json" }, cache: "no-store", signal,
      body: JSON.stringify({ ...body, ...(Object.keys(picks).length ? { step_agents: picks } : {}) }),
    });
    if (!res.ok) return null;
    return parseCard(await res.json());
  } catch {
    return null;
  }
}

/** A status the read is asked again for, once, quietly: the control plane was busy or briefly
 *  unreachable (502/503/504, or no answer at all). Anything else is the answer. */
export const TRANSIENT_STATUSES: ReadonlySet<number> = new Set([502, 503, 504]);
/** How long the quiet retry waits. */
export const RETRY_AFTER_MS = 800;

const pause = (ms: number, signal?: AbortSignal) => new Promise<void>((done) => {
  const t = setTimeout(done, ms);
  signal?.addEventListener?.("abort", () => { clearTimeout(t); done(); }, { once: true });
});

/** The card for this start (the same body Start sends, plus the swaps). A background read: never
 *  a press, so typing never holds a press scope. Null when it could not be read (the card then
 *  says so, and Start works without it). A TRANSIENT failure (walk N-4: two reads answered 503
 *  while the brief was typed) is asked again once, quietly, before anything is said. */
export async function loadStartCardAgents(projectId: string, body: R, picks: Record<string, string>,
                                          signal?: AbortSignal): Promise<{ card: AgentsCard | null; error: string }> {
  if (isPxDemo()) return { card: parseCard(DEMO_CARD(picks)), error: "" };
  let last = "";
  for (let attempt = 0; attempt < 2; attempt++) {
    if (attempt) { await pause(RETRY_AFTER_MS, signal); if (signal?.aborted) return { card: null, error: "" }; }
    try {
      const res = await apiWrite(staffingPath(projectId), {
        method: "POST", headers: { "Content-Type": "application/json" }, cache: "no-store", signal,
        body: JSON.stringify({ ...body, ...(Object.keys(picks).length ? { step_agents: picks } : {}) }),
      });
      let parsed: unknown = null;
      try { parsed = await res.json(); } catch { /* empty */ }
      if (res.ok) return { card: parseCard(parsed), error: "" };
      last = s(o(o(parsed).detail).message) || s(o(parsed).message) || `The API answered ${res.status}.`;
      if (!TRANSIENT_STATUSES.has(res.status)) return { card: null, error: last };
    } catch (e) {
      if (e instanceof DOMException && e.name === "AbortError") return { card: null, error: "" };
      last = e instanceof Error ? e.message : "no answer";
    }
  }
  return { card: null, error: last };
}

/** ONE READ IN FLIGHT (walk N-4). The card re-reads as the words change; a browser abort stops
 *  only the browser, so the server kept running every superseded read and they piled up while a
 *  person typed. This runs `read` for the LATEST call only, after the one in flight has
 *  finished; a call overtaken by a newer one resolves `null` without being sent. */
export function oneReadAtATime<A extends unknown[], T>(read: (...args: A) => Promise<T>): (...args: A) => Promise<T | null> {
  let inFlight: Promise<unknown> | null = null;
  let latest = 0;
  return async (...args: A) => {
    const mine = ++latest;
    while (inFlight) {
      await inFlight.catch(() => undefined);
      if (mine !== latest) return null;
    }
    if (mine !== latest) return null;
    const p = read(...args);
    inFlight = p;
    try {
      const got = await p;
      return mine === latest ? got : null;
    } finally {
      if (inFlight === p) inFlight = null;
    }
  };
}

/** THE CARD'S STEP COUNT, ONE SOURCE (re-walk 3, Q-3): the chip said "6 steps" (the steps an
 *  agent runs) while the panel it opens said "10 steps" (every step). Both read this. */
export function stepsWords(card: AgentsCard): string {
  const k = card.counts.steps;
  return `${k} step${k === 1 ? "" : "s"}`;
}

/** The panel's count line: the steps (stepsWords), the agents, and the approvals that are yours. */
export function countsWords(card: AgentsCard): string {
  const c = card.counts;
  return `${stepsWords(card)} · ${c.agents} agent${c.agents === 1 ? "" : "s"}${c.you ? ` · ${c.you} you approve` : ""}`;
}

/** The collapsed line's words (G1): "Agents picked for 7 steps" — the panel's own count. */
export function chipWords(card: AgentsCard | null, loading: boolean): string {
  if (!card) return loading ? "Picking agents for this prompt…" : "Agents for each step";
  return `Agents picked for ${stepsWords(card)}`;
}

/** The panel's summary line (A2 note 4): was a model asked, and that nothing is granted. */
export function decidedWords(card: AgentsCard): string {
  const m = card.model;
  const how = card.pending ? "The decision model is still judging; Start never waits for it"
    : m.status === "decided" ? (m.cached ? "Decided by one model call, kept" : "Decided by one batched model call")
    : !m.connected ? "Decided by rule · no model connected"
    : m.status === "not_needed" ? "Decided by rule · no model call" : "Decided by rule · the model did not decide";
  return how;
}

/** The swaps to keep after a card answered: a refused one is dropped (its reason is shown). */
export function keptPicks(picks: Record<string, string>, card: AgentsCard): Record<string, string> {
  const refused = new Set(card.refused.map((r) => `${r.stepId}=${r.roleKey}`));
  return Object.fromEntries(Object.entries(picks).filter(([k, v]) => !refused.has(`${k}=${v}`)));
}

/** The picker's empty "can run" list: an empty search lists every agent, so with nothing typed
 *  the list is empty only when no other agent here can run the step (never "matches “”"). */
export function noMatchWords(query: string, label: string): string {
  const q = query.trim();
  return q ? `No agent here matches “${q}”.` : `No other agent here can run ${label}.`;
}

/** The step's agent named as the picker names it ("Forge · Software Engineer"): its role here,
 *  never its template, so the row and the picker say the same thing. */
export function roleNameOf(step: CardStep): string {
  if (!step.agent) return "";
  const c = step.candidates.find((x) => x.role_key === step.agent!.role_key);
  return c && c.roleName && c.roleName !== step.agent.name ? c.roleName : "";
}

/** Sample mode (px_demo=1): the wireframe's Feature delivery card. */
function DEMO_CARD(picks: Record<string, string>): R {
  const ag = (role_key: string, name: string) => ({ role_key, name, avatar: "" });
  const cand = (role_key: string, name: string, score: number, extra: R = {}) => ({ ...ag(role_key, name), role: name, score, skills: [], eligible: true, ...extra });
  const build = picks.build || "frontend_engineer";
  const names: Record<string, string> = { frontend_engineer: "Frontend Engineer", backend_engineer: "Backend Engineer", engineering_captain: "Engineering Captain" };
  return {
    enabled: true, available: true, can_start: true, can_add_agents: true, start_agents: picks.build ? { build, preview: build } : {}, refused: [],
    counts: { steps: 6, agents: 4, staffed: 4, you: 2, moved: 2, weak: 0 }, model: { connected: true, asked: true, status: "decided", cached: false, steps: 2 },
    steps: [
      { id: "research", label: "Research", agent: ag("pm", "Product Manager"), how: "default", tag: "default", why_short: "workflow default", why: "The workflow's default.", swappable: false, locked_why: "Named by the workflow." },
      { id: "prd", label: "PRD", you: true, approve: "the PRD", how: "gate", tag: "you", why_short: "a person answers", locked_why: "A gate: a person answers it." },
      { id: "build", label: "Build", agent: ag(build, names[build] ?? build), how: picks.build ? "picked" : "model", tag: picks.build ? "picked" : "prompt",
        why_short: picks.build ? "you picked it" : "React UI fits", why: "Fits this prompt better than the Engineering Captain.", default: "engineering_captain", swappable: true,
        signals: [{ kind: "brief_fit", label: "Fits the prompt", value: "0.41" }],
        candidates: [cand("frontend_engineer", "Frontend Engineer", 0.41, { boss_pick: true }), cand("backend_engineer", "Backend Engineer", 0.24),
                     cand("engineering_captain", "Engineering Captain", 0.22, { is_default: true }),
                     cand("adversarial_reviewer", "Adversarial Reviewer", 0.1, { eligible: false, blocked_by: "skill", blocked_why: "Does other work than Engineering Captain" })] },
      { id: "preview", label: "Preview", agent: ag(build, names[build] ?? build), how: "follows", tag: "follows", follows: "build", why_short: "follows Build", why: "Starts the app it built.", swappable: true, candidates: [] },
      { id: "review", label: "Review", agent: ag("adversarial_reviewer", "Adversarial Reviewer"), how: "default", tag: "default", why_short: "workflow default", why: "Whoever builds never reviews.", swappable: true, candidates: [] },
      { id: "deploy", label: "Deploy", you: true, approve: "the deploy", how: "gate", tag: "you", why_short: "a person answers", locked_why: "A gate: a person approves the deploy." },
    ],
  };
}
