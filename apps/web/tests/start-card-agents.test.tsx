// @vitest-environment happy-dom
/**
 * THE START CARD'S AGENTS (BOSSAPP-1568), click by click, at the fetch boundary (the API's own
 * shapes; the engine side is apps/api/tests/test_the_start_card_picks_and_swaps_step_agents.py):
 *   - collapsed by default: one line, "Agents picked for N steps · Change" (the panel's own count), read from
 *     POST …/work/staffing with the same body Start sends;
 *   - Change opens the panel; a row's why opens the full reason; a fixed step shows its lock;
 *   - Swap opens the picker (ranked; Can't run folded, with reasons); a pick re-reads the card
 *     with `step_agents` and the row says PICKED, its follower FOLLOWS;
 *   - Back to BOSS's pick and Collapse; Start sends the swaps; a 422 refusal is said;
 *   - a swap the engine refuses is dropped with the reason; a reload keeps the swaps (the draft);
 *   - read-only (no workflow_run:start): View, no swap; Create from template is agent:publish.
 */
import React, { act, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

import { ProjectPage } from "../app/projects/project-page";
import { StartCardAgents } from "../app/projects/start-card-agents";
import {
  FX_DEPLOYMENTS, FX_HEALTH, FX_KNOWLEDGE, FX_ONBOARDING, FX_OVERVIEW, FX_SETTINGS, FX_WORK, FX_WORK_PLAN,
} from "../lib/project-experience-fixtures";
import { briefSource, readDraft, workBody } from "../lib/new-work";
import { mountAs, stubFetch, tid, unmount, type Call } from "./_helpers/multirepo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const P = "helpdesk-ai-demo";
const STAFF = `/v1/projects/${P}/work/staffing`;
// THE DEBOUNCES RUN ON A FAKE CLOCK. The card waits for a pause in typing (new-work.tsx, 1.1 s)
// and debounces its read (start-card-agents.tsx); sleeping through them for real cost ~4.5 s of a
// 5 s budget in one case, and CI's loaded runner timed ten cases out (main, 2026-12-19). Only the
// timers are faked (never Date), and every wait advances the clock by exactly what it waited.
const settle = async (n = 8) => { for (let i = 0; i < n; i++) await act(async () => { await vi.advanceTimersByTimeAsync(0); }); };
const wait = async (ms: number) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); await settle(); };
const press = async (el: Element | null) => { if (!el) throw new Error("nothing to press"); await act(async () => { (el as HTMLElement).click(); }); await settle(); };
const type = async (el: Element | null, value: string) => {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(el, value);
    (el as HTMLElement).dispatchEvent(new Event("input", { bubbles: true }));
  });
};

const WORDS = "Sales dashboard: a React screen with charts of breached tickets per team, filters by week.";
const BRIEF = { title: "SLA dashboard", what_changes: "A React page with charts.", area: [], done_when: ["Charts render"],
                risk: { level: "low", why: "" }, added: [], open_questions: [] };
const UNDERSTOOD = { status: "understood", brief: BRIEF, reply: "", ask: null, applied: [], settings: {},
                     agent: { name: "Helm", role_key: "engineering_captain" }, graph: { indexed: true, files: 3 } };
const DETAIL = { ...FX_WORK_PLAN, steps: [{ id: "build", label: "Build", you: false }, { id: "preview", label: "Preview", you: false },
                                           { id: "review", label: "Review", you: false }, { id: "deploy", label: "Deploy", you: true, approve: "the deploy" }] };

const agent = (role_key: string, name: string) => ({ role_key, name, avatar: { kit: "boss-v1", seed: role_key } });
const NAMES: Record<string, string> = { frontend_engineer: "Frontend Engineer", backend_engineer: "Backend Engineer",
                                        engineering_captain: "Engineering Captain", adversarial_reviewer: "Adversarial Reviewer", qa_engineer: "QA Engineer" };

/** The engine's card, as the route answers it, for the swaps asked. */
function card(picks: Record<string, string>, opts: { canStart?: boolean; canAdd?: boolean; refuse?: string; weak?: boolean; off?: boolean } = {}) {
  if (opts.off) return { enabled: false, available: false, steps: [], start_agents: {}, refused: [] };
  const refused = opts.refuse && picks.build === opts.refuse
    ? [{ step_id: "build", role_key: opts.refuse, reason: `${NAMES[opts.refuse]} cannot run Build: Passport lacks repo:write` }] : [];
  const build = refused.length ? "" : picks.build ?? "";
  const who = build || "frontend_engineer";
  const cands = ["frontend_engineer", "backend_engineer", "engineering_captain"].map((k, i) => ({
    ...agent(k, NAMES[k]), role: NAMES[k], score: 0.41 - i * 0.1, brief_fit: 0.3, skills: ["react-ui"], eligible: true,
    boss_pick: k === "frontend_engineer", is_default: k === "engineering_captain", template: k === "frontend_engineer" ? { id: "t_fe", name: "Frontend Developer" } : null,
  }));
  cands.push({ ...agent("qa_engineer", NAMES.qa_engineer), role: "QA", score: 0.05, brief_fit: 0, skills: [], eligible: false,
               blocked_by: "passport", blocked_why: "Passport lacks repo:write", boss_pick: false, is_default: false, template: null } as never);
  return {
    enabled: true, available: true, can_start: opts.canStart ?? true, can_add_agents: opts.canAdd ?? true, pending: false,
    ask: opts.canStart === false ? ["Avery Owner"] : [],
    refused, start_agents: build ? { build, preview: build } : {},
    counts: { steps: 4, agents: 2, staffed: 3, you: 1, moved: build ? 2 : 1, weak: opts.weak ? 1 : 0 },
    model: { connected: true, asked: true, status: "decided", cached: false, steps: 1 },
    steps: [
      { id: "build", label: "Build", agent: agent(who, NAMES[who]), how: build ? "picked" : "model", tag: build ? "picked" : "prompt",
        why: build ? "you picked it for this run" : "the screen is UI work", why_short: build ? "you picked it" : "best fit for prompt",
        default: "engineering_captain", swappable: true, signals: [{ kind: "brief_fit", label: "Fits the prompt", value: "0.41" }],
        candidates: cands, templates: [{ template_id: "t_perf", name: "Performance Benchmarker", division: "Testing", fit: 0.3, why: "load tests" }] },
      { id: "preview", label: "Preview", agent: agent(who, NAMES[who]), how: "follows", tag: "follows", follows: "build",
        why: "starts the app it built", why_short: "follows Build", swappable: true, candidates: cands, templates: [] },
      { id: "review", label: "Review", agent: agent("adversarial_reviewer", NAMES.adversarial_reviewer), how: "default", tag: "default",
        why: "the workflow's default", why_short: "workflow default", swappable: true, candidates: [], templates: [],
        weak: Boolean(opts.weak), best_fit: 0.05,
        suggest_template: opts.weak ? { template_id: "t_perf", name: "Performance Benchmarker", division: "Testing", fit: 0.3, why: "load tests" } : null },
      { id: "deploy", label: "Deploy", you: true, approve: "the deploy", how: "gate", tag: "you", why_short: "a person answers",
        swappable: false, locked_why: "A gate: a person answers it. BOSS never puts an agent on a gate." },
    ],
  };
}

type Opts = Parameters<typeof card>[1] & { startStatus?: number };
function engine(opts: Opts = {}) {
  return stubFetch((c) => {
    const body = (c.body ?? {}) as Record<string, unknown>;
    if (c.method === "POST" && c.path === STAFF) return { body: card((body.step_agents ?? {}) as Record<string, string>, opts) };
    if (c.method === "POST" && c.path === `/v1/projects/${P}/work/understand`) return { body: UNDERSTOOD };
    if (c.method === "GET" && c.path === `/v1/projects/${P}/work/plan`) return { body: DETAIL };
    if (c.method === "POST" && c.path === `/v1/projects/${P}/work`) {
      return opts.startStatus === 422
        ? { status: 422, body: { detail: { error: "step_agent_refused", message: "Backend Engineer cannot run Build: Paused" } } }
        : { body: { run_id: "wfr_new", work: null, href: "" } };
    }
    if (c.method === "GET" && c.path.startsWith("/v1/agent-templates/t_perf/new-agent")) {
      return { body: { name: "Performance Tester", role_key: "performance_tester", mission: "", playbook_skill: null, skills: [], missing_skills: [],
                       mcp_servers: [], missing_integrations: [], base_role: { role_key: "qa_engineer", name: "QA", installed: true, named_on_steps: 1 }, already_made: [] } };
    }
    if (c.method === "POST" && c.path === "/v1/agent-templates/t_perf/agents") return { status: 201, body: { role_key: "performance_tester", created: true, name: "Performance Tester" } };
    if (c.method !== "GET") return { body: { ok: true } };
    const m = c.path.match(/^\/v1\/projects\/([^/]+)\/(overview|work|knowledge|deployments|onboarding|settings|health|captain)$/);
    if (m) {
      const table: Record<string, unknown> = { overview: FX_OVERVIEW, work: FX_WORK, knowledge: FX_KNOWLEDGE, deployments: FX_DEPLOYMENTS,
                                                onboarding: { ...FX_ONBOARDING, state: "ready" }, settings: FX_SETTINGS, health: FX_HEALTH };
      return { body: table[m[2]] };
    }
    if (c.path === "/v1/agents/grantable") return { body: { skills: [], mcp_servers: [], agents: [] } };
    return undefined;
  });
}
const staffing = (calls: Call[]) => calls.filter((c) => c.method === "POST" && c.path === STAFF);
const lastPicks = (calls: Call[]) => ((staffing(calls).at(-1)?.body ?? {}) as Record<string, unknown>).step_agents;

async function openModal() {
  window.history.replaceState(null, "", `/?org=org_1&project_id=${P}&area=project&tab=work`);
  await mountAs(<ProjectPage projectId={P} actor="ceo" orgId="org_1" />, "owner");
  await settle(10);
  await press(tid("px-nw-bar-input"));
}
async function typeAndRead() {
  await type(tid("px-compose-text"), WORDS);
  await wait(1250); // Helm reads after a pause
  await wait(600);  // then the card (debounced)
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"] });
  window.history.replaceState(null, "", "/"); try { window.localStorage.clear(); } catch { /* none */ }
});
afterEach(() => { unmount(); vi.useRealTimers(); });

describe("in New work", () => {
  it("is one collapsed line, read with the body Start sends; Change opens the steps; why and the lock explain", async () => {
    const calls = engine();
    await openModal();
    await typeAndRead();
    // One count for the chip and the panel (re-walk 3, Q-3): every step of the run.
    expect(tid("sca-chip-words")?.textContent).toBe("Agents picked for 4 steps");
    expect(tid("sca-panel")).toBeNull();
    const sent = staffing(calls).at(-1)!.body as Record<string, unknown>;
    expect(sent.text).toBe(WORDS);
    expect(sent.brief).toMatchObject({ title: "SLA dashboard" });
    expect(sent.step_agents).toBeUndefined();
    await press(tid("sca-chip"));
    expect(tid("sca-panel")).not.toBeNull();
    expect(tid("sca-who-build")?.textContent).toContain("Frontend Engineer");
    expect(tid("sca-row-build")?.getAttribute("data-tag")).toBe("prompt");
    expect(tid("sca-model-build")?.textContent).toBe("MODEL"); // G4: the model's decision says so
    expect(sent.judge).toBe(true); // Helm read the words: the card may ask the model
    await press(tid("sca-why-build"));
    expect(tid("sca-reason-build")?.textContent).toContain("the screen is UI work");
    expect(tid("sca-reason-build")?.textContent).toContain("Fits the prompt");
    expect(tid("sca-locked-deploy")?.getAttribute("title")).toContain("A gate");
    expect(tid("sca-swap-deploy")).toBeNull();
    expect(tid("sca-decided")?.textContent).toContain("one batched model call");
    await press(tid("sca-collapse"));
    expect(tid("sca-panel")).toBeNull();
  });

  it("a swap re-reads the card with the pick, Start sends it, and a reload keeps it", async () => {
    const calls = engine();
    await openModal();
    await typeAndRead();
    await press(tid("sca-chip"));
    await press(tid("sca-swap-build"));
    expect(tid("sca-picker")).not.toBeNull();
    expect(tid("sca-opt-frontend_engineer")?.getAttribute("aria-selected")).toBe("true");
    expect(tid("sca-no-qa_engineer")).toBeNull(); // folded
    await press(tid("sca-picker-cannot"));
    expect(tid("sca-no-qa_engineer")?.textContent).toContain("Passport lacks repo:write");
    await press(tid("sca-opt-backend_engineer"));
    await wait(600);
    expect(tid("sca-picker")).toBeNull();
    expect(lastPicks(calls)).toEqual({ build: "backend_engineer" });
    expect(tid("sca-row-build")?.getAttribute("data-tag")).toBe("picked");
    expect(tid("sca-who-preview")?.textContent).toContain("Backend Engineer");
    expect(tid("sca-chip-picked")?.textContent).toBe("1 swapped");
    expect(readDraft(P)?.agents).toEqual({ build: "backend_engineer" });
    // A reload: the draft brings the swap back, and the card is read with it.
    unmount();
    const again = engine();
    await openModal();
    await wait(1900);
    expect(lastPicks(again)).toEqual({ build: "backend_engineer" });
    await press(tid("px-compose-start"));
    const start = again.filter((c) => c.method === "POST" && c.path === `/v1/projects/${P}/work`).at(-1)!;
    expect((start.body as Record<string, unknown>).step_agents).toEqual({ build: "backend_engineer" });
  });

  it("Back to BOSS's pick drops the swap; a 422 at Start is said", async () => {
    const calls = engine({ startStatus: 422 });
    await openModal();
    await typeAndRead();
    await press(tid("sca-chip"));
    await press(tid("sca-swap-build"));
    await press(tid("sca-opt-backend_engineer"));
    await wait(600);
    await press(tid("px-compose-start"));
    expect(tid("px-composer")?.textContent).toContain("Backend Engineer cannot run Build: Paused");
    await press(tid("sca-why-build"));
    await press(tid("sca-back-build"));
    await wait(600);
    expect(lastPicks(calls)).toBeUndefined();
    expect(tid("sca-row-build")?.getAttribute("data-tag")).toBe("prompt");
  });

  it("a swap the engine refuses is dropped, with its reason", async () => {
    window.localStorage.setItem(`boss.newWork.draft.${P}`, JSON.stringify({
      id: "nwx", kind: "feature", text: WORDS, chat: [], brief: BRIEF, briefFor: briefSource("feature", WORDS), confirmed: true, priority: null, notify: "",
      issue: { mode: "none" }, workflow: "", at: 1, agents: { build: "qa_engineer" } }));
    const calls = engine({ refuse: "qa_engineer" });
    await openModal();
    await wait(700);
    await press(tid("sca-chip"));
    expect(tid("sca-refused")?.textContent).toContain("QA Engineer cannot run Build");
    await wait(700);
    expect(lastPicks(calls)).toBeUndefined();
    expect(readDraft(P)?.agents).toEqual({});
  });
});

function Harness(props: { onPicks?: (p: Record<string, string>) => void; initial?: Record<string, string> }) {
  const [picks, setPicks] = useState<Record<string, string>>(props.initial ?? {});
  return <StartCardAgents projectId={P} actor="ceo" body={{ kind: "feature", text: WORDS }} planSteps={[]} picks={picks}
                          onPicks={(p) => { setPicks(p); props.onPicks?.(p); }} />;
}

describe("on its own", () => {
  it("off or nothing to staff: no line, and a restored swap is dropped so Start never sends it", async () => {
    engine({ off: true });
    const onPicks = vi.fn();
    await mountAs(<Harness initial={{ build: "backend_engineer" }} onPicks={onPicks} />, "owner");
    await wait(700);
    expect(tid("sca-chip")).toBeNull();
    expect(onPicks).toHaveBeenLastCalledWith({});
  });

  it("the read writes nothing; only a person who may start work asks the judge route, once", async () => {
    const JUDGE = `${STAFF}/judge`;
    const stub = (canStart: boolean) => stubFetch((c) => {
      if (c.method === "POST" && c.path === STAFF) {
        const read = card({}, { canStart });
        return { body: { ...read, model: { ...read.model, status: "rule", asked: false } } };
      }
      if (c.method === "POST" && c.path === JUDGE) return { body: card({}, { canStart }) };
      return { body: { ok: true } };
    });
    let calls = stub(true);
    await mountAs(<Harness />, "owner");
    await wait(700);
    expect(calls.filter((c: Call) => c.path === STAFF)).toHaveLength(1);
    expect(calls.filter((c: Call) => c.path === JUDGE)).toHaveLength(1);
    expect(tid("sca-chip")?.textContent).toContain("Change");
    unmount();
    calls = stub(false);
    await mountAs(<Harness />, "viewer");
    await wait(700);
    expect(calls.filter((c: Call) => c.path === STAFF)).toHaveLength(1);
    expect(calls.filter((c: Call) => c.path === JUDGE)).toHaveLength(0);
  });

  it("read-only: View, every reason, no swap", async () => {
    engine({ canStart: false });
    await mountAs(<Harness />, "viewer");
    await wait(700);
    expect(tid("sca-chip")?.textContent).toContain("View");
    await press(tid("sca-chip"));
    expect(tid("sca-readonly")?.textContent).toContain("workflow_run:start");
    expect(tid("sca-readonly")?.textContent).not.toContain("workflow:run:start");
    expect(tid("sca-ask")?.textContent).toBe("Avery Owner"); // G9: whom to ask
    expect(tid("sca-swap-build")).toBeNull();
    await press(tid("sca-why-build"));
    expect(tid("sca-reason-build")?.textContent).toContain("the screen is UI work");
  });

  it("a weak match warns on the line; Create from template is held without agent:publish", async () => {
    const calls = engine({ weak: true, canAdd: false });
    await mountAs(<Harness />, "operator");
    await wait(700);
    expect(tid("sca-chip-weak")?.textContent).toContain("1 step needs a better agent");
    await press(tid("sca-chip"));
    const make = tid("sca-weak-make-review") as HTMLButtonElement;
    expect(make.getAttribute("aria-disabled")).toBe("true");
    expect(make.getAttribute("data-permission")).toBe("agent:publish");
    // G8: who may, in the card's words (never the generic "Needs Publish agents").
    expect(make.getAttribute("title")).toBe("Owners and admins can add agents");
    expect(make.querySelector("svg")).not.toBeNull();
    await press(make);
    expect(tid("sca-make")).toBeNull();
    expect(calls.some((c) => c.path.startsWith("/v1/agent-templates"))).toBe(false);
    await press(tid("sca-weak-keep-review"));
    expect(tid("sca-weak-review")).toBeNull();
  });

  it("A-2: an Admin may Create from template, on the permissions the server gave the session", async () => {
    // The card's own can_add_agents is not what gates it: the session's agent:publish is.
    engine({ weak: true, canAdd: false });
    await mountAs(<Harness />, "admin");
    await wait(700);
    await press(tid("sca-chip"));
    const make = tid("sca-weak-make-review") as HTMLButtonElement;
    expect(make.getAttribute("aria-disabled")).toBeNull();
    expect(make.getAttribute("data-can")).toBe("yes");
    expect(make.getAttribute("title")).not.toMatch(/Owners and admins/);
    await press(make);
    expect(tid("sca-make")).not.toBeNull();
    await press(tid("sca-make-close"));
    await press(tid("sca-swap-build"));
    const pickerMake = tid("sca-picker-make") as HTMLButtonElement;
    expect(pickerMake.disabled).toBe(false);
    expect(pickerMake.getAttribute("aria-disabled")).toBeNull();
  });

  it("A-1: an empty search lists every agent who can run the step, and never says it matched “”", async () => {
    engine();
    await mountAs(<Harness />, "owner");
    await wait(700);
    await press(tid("sca-chip"));
    await press(tid("sca-swap-build"));
    expect(tid("sca-picker-empty")).toBeNull();
    for (const k of ["frontend_engineer", "backend_engineer", "engineering_captain"]) expect(tid(`sca-opt-${k}`)).not.toBeNull();
    // A search that matches nobody says what was searched; clearing it lists them all again.
    const find = tid("sca-picker-find") as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(find, "zzz");
      find.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await settle();
    expect(tid("sca-picker-empty")?.textContent).toBe("No agent here matches “zzz”.");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(find, "");
      find.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await settle();
    expect(tid("sca-picker-empty")).toBeNull();
    expect(tid("sca-opt-backend_engineer")).not.toBeNull();
  });

  it("A-6: the row names its agent as the picker does, and a swapped row has Back to BOSS's pick", async () => {
    const calls = engine();
    await mountAs(<Harness />, "owner");
    await wait(700);
    await press(tid("sca-chip"));
    expect(tid("sca-who-build")?.textContent).not.toContain("Frontend Developer"); // its template, not its role
    await press(tid("sca-swap-build"));
    await press(tid("sca-opt-backend_engineer"));
    await wait(700);
    expect(lastPicks(calls)).toEqual({ build: "backend_engineer" });
    const back = tid("sca-row-back-build");
    expect(back?.getAttribute("title")).toContain("Back to BOSS's pick");
    expect(back?.querySelector("svg")).not.toBeNull();
    await press(back);
    await wait(700);
    expect(lastPicks(calls)).toBeUndefined();
    expect(tid("sca-row-back-build")).toBeNull();
  });

  it("Create from template makes the agent and picks it for the step", async () => {
    const calls = engine({ weak: true, canAdd: true });
    const onPicks = vi.fn();
    await mountAs(<Harness onPicks={onPicks} />, "owner");
    await wait(700);
    await press(tid("sca-chip"));
    await press(tid("sca-weak-make-review"));
    expect(tid("sca-make")).not.toBeNull();
    await settle(10);
    await press(tid("aq-tpl-review"));
    await press(tid("aq-tpl-create"));
    expect(calls.some((c) => c.method === "POST" && c.path === "/v1/agent-templates/t_perf/agents")).toBe(true);
    expect(onPicks).toHaveBeenLastCalledWith({ review: "performance_tester" });
    await wait(700);
    expect(lastPicks(calls)).toEqual({ review: "performance_tester" });
  });
});

it("Start's body carries the swaps only when there are some", () => {
  const f = { brief: null, priority: "normal" as const, notify: "", issue: { mode: "none" as const } };
  expect(workBody("feature", "x", f)).not.toHaveProperty("step_agents");
  expect(workBody("feature", "x", { ...f, step_agents: {} })).not.toHaveProperty("step_agents");
  expect(workBody("feature", "x", { ...f, step_agents: { build: "backend_engineer" } }).step_agents).toEqual({ build: "backend_engineer" });
});
