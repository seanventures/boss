// @vitest-environment happy-dom
/**
 * ADD A PROJECT v2 — ONE SCREEN (new-project-v2 wireframes, approved 2026-11-07), on the API's
 * real shapes (apps/api/app/routers/add_project.py):
 *
 *   the one input   tells an idea from a repo (owner/repo, a GitHub URL) or a folder (/path); the
 *                   kind pill forces another reading; repos and host folders in one result list,
 *                   ↵ picks the top match
 *   understood      Helm's rewrite as a brief, its additions marked; Looks right · Fix it (every
 *                   line) · Rewrite with a hint; no model keeps the words and lets you continue
 *   what BOSS does  six boxes from real data; each opens its popover in place
 *   Create & start  ONE POST /v1/add-project with every pick; a readiness refusal opens the same
 *                   checklist inline and the button becomes Start anyway; a kept project is reused
 *   Moved           Workflows › New build points at Add a project and Project › New work
 */
import React, { act } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AddProjectSheet } from "../app/start-project/add-project";
import { resetCatalogue } from "../components/v2/templates/catalogue";
import { createProgressWords, defaultWhere, detect, estimateTip, estimateWords, hostPort, lineCount, nameFromTitle, type Preview, type Understanding, type Workflow } from "../lib/add-project";
import { stagingWords } from "../app/start-project/add-project-plan";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { $$, click, mountAs, registryFixture, settle, stubFetch, tid, type, unmount, type Call } from "./_helpers/multirepo-fixtures";

afterEach(() => { unmount(); window.history.replaceState(null, "", "/"); });
beforeEach(() => { resetCatalogue(); });

const WORDS = "A helpdesk for our support team.\nCustomers email support@ and it becomes a ticket. AI drafts the reply; staff sign in with Google and approve.\nNo chat or phone for now.";

const step = (id: string, label: string, you = false, short = label.toLowerCase()) => ({ id, label, short, you, agent: you ? null : { role_key: "pm", name: "Juno" } });
const STANDARD: Workflow = {
  key: "standard_product_delivery", name: "Standard Product Delivery", short: "Standard", detail: "", work_class: "project.new", path: true,
  steps: 5, step_list: [step("research", "Research"), step("prd", "PRD approval", true, "PRD"), step("build", "Build"), step("pr", "Pull request", true, "PR"), step("deploy", "Staging")],
  approvals: 2, approve_words: ["PRD", "PR"], input_schema: null,
  estimate: { minutes: 35, minutes_basis: "history", minutes_runs: 7, usd: 5.2, usd_runs: 7 },
};
const SMALL: Workflow = { ...STANDARD, key: "minor_feature", name: "Minor Feature", short: "Small", steps: 3,
  step_list: [step("plan", "Plan"), step("build", "Build"), step("pr", "Pull request", true)], approvals: 1, approve_words: ["Pull request"], estimate: null };
const PREVIEW: Preview = {
  mode: "idea", workflows: [SMALL, STANDARD], default_workflow: "standard_product_delivery",
  captain: { role_key: "engineering_captain", name: "Helm", role: "Engineering Captain",
             squad: [{ role_key: "pm", name: "Juno" }, { role_key: "software_engineer", name: "Forge" }],
             candidates: [{ agent_id: "a1", role_key: "engineering_captain", name: "Helm", role: "Engineering Captain", captain_capable: true, recommended: true },
                          { agent_id: "a2", role_key: "chief_of_staff", name: "Marshal", role: "Chief of Staff" },
                          { agent_id: "a3", role_key: "qa", name: "Vera", role: "QA Lead" }] },
  staging: [{ host_id: "dh_1", host: "boss-1", address: "203.0.113.9", port: 8005, suggested: true, shared: false },
            { host_id: "dh_2", host: "203.0.113.20", address: "203.0.113.20", port: 8006, suggested: false, shared: true }],
  readiness: [{ key: "model", label: "Model", ok: true, detail: "a model is connected", href: null },
              { key: "repository", label: "GitHub", ok: true, detail: "pushes to acme/web", href: null },
              { key: "budget", label: "Budget", ok: true, detail: "green", href: null },
              { key: "deployment_target", label: "Host", ok: false, detail: "no host", href: "/?area=infra&add=host" }],
  default_repository: "acme/apps", stacks: [],
};
const BRIEF: Understanding = {
  status: "ok",
  brief: { title: "HelpDesk AI: email support with approved AI replies", problem: "Replies are slow and uneven.", who_uses: "Support staff · customers by email only",
           must_haves: ["An email to support@ becomes a ticket", "Staff approve; nothing sends without approval"], out_of_scope: ["Live chat", "a customer portal"],
           done_when: "An email reaches the inbox as a ticket within a minute.", open_questions: [{ question: "Which mailbox?", options: ["Google Workspace", "Microsoft 365"], answer: null }],
           added: ["nothing sends without approval", "a customer portal"], pinned: [] },
  picks: { stack: { key: "react-vite+fastapi+postgres", because: "AI drafts" }, connectors: [{ key: "login-oauth", because: "sign in with Google" }], workflow: { key: "standard_product_delivery", because: "a new app" } },
};
const TEMPLATES = { templates: [
  { template_key: "login-oauth", name: "Login with Google", kind: "connector", status: "active", summary: "Sign in", stacks: ["python", "node"], secrets: [], egress: ["accounts.google.com"] },
  { template_key: "stripe-checkout", name: "Stripe Checkout", kind: "connector", status: "active", summary: "Payments", stacks: ["python", "node"],
    secrets: [{ name: "STRIPE_SECRET_KEY", purpose: "test key", test_default: "none" }] },
] };
const STACKS = { supported: { languages: [], adapters: [
  { id: "react-vite+fastapi+postgres", label: "React + Vite, FastAPI, PostgreSQL", support_level: "experimental", ready: true, languages: ["node", "python"],
    components: [{ role: "frontend", language: "node" }, { role: "backend", language: "python" }] },
] } };

function api(extra: (c: Call) => { status?: number; body: unknown } | undefined = () => undefined) {
  return stubFetch((c) => {
    const x = extra(c);
    if (x) return x;
    if (c.path === "/v1/github/repos") return { body: registryFixture() };
    if (c.path.endsWith("/host-folders/hosts")) return { body: { hosts: [{ id: "dh_1", name: "boss-1", address: "203.0.113.9", shared: false }] } };
    if (c.path.endsWith("/add-project/preview")) return { body: { ...PREVIEW, mode: new URLSearchParams(c.search).get("mode") } };
    if (c.path.endsWith("/add-project/understand")) return { body: BRIEF };
    if (c.path.endsWith("/add-project/connectors")) return { body: { status: "ok", picks: BRIEF.picks } };
    if (c.path === "/v1/templates") return { body: TEMPLATES };
    if (c.path === "/v1/stacks") return { body: STACKS };
    if (c.path.includes("/add-project/repo/")) return { body: {
      facts: { repo_id: "ghr_web", full_name: "acme/web", branch: "main", facts: { language: "TypeScript", framework: "Vite", build: "npm", tests: true }, files_total: 214, suggested_name: "Web", mapping: { state: "not_started", percent: 0, done: false } },
      what_it_is: "Storefront UI", parts: [{ path: "src/inbox", files: 44 }, { path: "api/tickets", files: 38 }], files_total: 214,
      health: [{ label: "86 test files", tone: "green" }, { label: "no staging yet", tone: "grey" }],
      onboarding_will: ["Map the code into the knowledge graph", "Run its build and tests; explain any failures", "List the business rules it finds", "Propose a first backlog for you to accept", "Set up staging"] } };
    return undefined;
  });
}

async function enter(el: HTMLElement | null) {
  await act(async () => { el!.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })); });
  await settle();
}

describe("the one input tells what it is", () => {
  it("reads an idea, a repo (slug, URL, a bare name), a folder, and a note under a repo", () => {
    expect(detect(WORDS).kind).toBe("idea");
    expect(detect("acme/web")).toMatchObject({ kind: "repo", ref: "acme/web", query: "web" });
    expect(detect("https://github.com/acme/helpdesk-ai.git")).toMatchObject({ kind: "repo", ref: "acme/helpdesk-ai" });
    expect(detect("helpdesk")).toMatchObject({ kind: "repo", ref: "", query: "helpdesk" });
    expect(detect("/srv/apps/helpdesk")).toMatchObject({ kind: "folder", ref: "/srv/apps/helpdesk" });
    expect(detect("acme/web\nstart with the SLA bugs")).toMatchObject({ kind: "repo", note: "start with the SLA bugs" });
    expect(detect("A shift board")).toMatchObject({ kind: "idea" });
  });

  it("names the project from the title and says the estimate from history only", () => {
    expect(nameFromTitle("HelpDesk AI: email support with approved AI replies")).toBe("HelpDesk AI");
    expect(estimateWords(STANDARD, "idea")).toBe("≈ $5 · ≈ 35 min to PR");
    expect(estimateWords(SMALL, "idea")).toBeNull();
    expect(estimateWords(null, "repo")).toBe("≈ 5 min to ready");
  });
});

describe("an idea: Helm's understanding, then Create and start", () => {
  it("rewrites the words as a brief with its additions marked; Looks right, Fix it, Rewrite", async () => {
    const calls = api();
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    expect(tid("add-project")!.dataset.kind).toBe("idea");
    await type(tid("ap-input"), WORDS);
    await enter(tid("ap-input"));
    expect(calls.find((c) => c.path === "/v1/projects/p1/add-project/understand")!.body).toMatchObject({ words: WORDS });
    const card = tid("ap-understood")!;
    expect(card.textContent).toContain("HelpDesk AI: email support with approved AI replies");
    // A confident heading that names the card (operator, 2026-11-08): never "Here's what I understood".
    expect(tid("ap-ub-heading")!.textContent).toBe("Project brief");
    // Each sentence is a line (first-run walk 2027-01-01: a four-sentence paragraph read "1 line").
    expect(card.textContent).toContain("From your 4 lines · edit any line");
    expect(card.textContent).not.toMatch(/understood|rewrote/i);
    // The ONE brief card (app/projects/brief-card.tsx), the same New work draws.
    expect(tid("ap-ub")).not.toBeNull();
    expect([...card.querySelectorAll(".px-ub-grid mark")].map((m) => m.textContent).sort()).toEqual(["a customer portal", "nothing sends without approval"]);
    // The name follows the title; Helm's connector pick is on the box, with its words.
    expect(tid("ap-chip-name")!.textContent).toContain("HelpDesk AI");
    expect(tid("ap-box-connectors")!.textContent).toContain("Google");
    expect(tid("ap-box-workflow")!.textContent).toContain("Standard");
    expect(tid("ap-box-workflow")!.textContent).toContain("2 you approve");
    expect($$('[data-testid="ap-strip"] li[data-you]').length).toBe(2);
    // A quick answer to an open question.
    await click(tid("ap-q0-google-workspace"));
    expect(tid("ap-q0-google-workspace")!.getAttribute("aria-pressed")).toBe("true");
    // Fix it: every line in place; Done keeps the edit and asks for the picks again.
    await click(tid("ap-ub-fix"));
    await type(tid("ap-fix-title"), "HelpDesk: approved replies");
    await click(tid("ap-fix-add"));
    await click(tid("ap-ub-fix"));
    expect(tid("ap-understood")!.textContent).toContain("HelpDesk: approved replies");
    expect(calls.some((c) => c.path === "/v1/projects/p1/add-project/connectors")).toBe(true);
    // Rewrite with a hint keeps the edited line.
    await type(tid("ap-ub-hint"), "shorter");
    await click(tid("ap-ub-rewrite"));
    const again = calls.filter((c) => c.path === "/v1/projects/p1/add-project/understand").pop()!;
    expect(again.body).toMatchObject({ hint: "shorter", pinned: { title: "HelpDesk: approved replies" } });
    // Looks right: confirmed, folded to its chips.
    await click(tid("ap-ub-ok"));
    expect(tid("ap-ub")!.dataset.state).toBe("confirmed");
  });

  it("a name the brief suggests that a project already has is filled as the first free one (BOSSAPP-946)", async () => {
    const calls = api((c) => (c.path === "/v1/projects/p1/add-project/name"
      ? { body: { name: "HelpDesk AI", free: "HelpDesk AI 2", taken: true } } : undefined));
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await type(tid("ap-input"), WORDS);
    await enter(tid("ap-input"));
    await settle();
    expect(calls.some((c) => c.path === "/v1/projects/p1/add-project/name" && c.search === "?name=HelpDesk%20AI")).toBe(true);
    expect(tid("ap-chip-name")!.textContent).toContain("HelpDesk AI 2");
  });

  it("no model keeps the words and lets the person continue", async () => {
    api((c) => (c.path.endsWith("/understand") ? { body: { status: "no_model", message: "No model answered, so Helm could not rewrite it. Your words are kept as they are; you can continue.",
      brief: { title: "A helpdesk for our support team.", problem: "", who_uses: "", must_haves: ["Customers email support@"], out_of_scope: [], done_when: "", open_questions: [], added: [], pinned: [], raw: true },
      picks: { stack: null, connectors: [], workflow: null } } } : undefined));
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await type(tid("ap-input"), WORDS);
    await enter(tid("ap-input"));
    expect(tid("ap-understood")!.dataset.state).toBe("no_model");
    expect(tid("ap-understood")!.textContent).toContain("you can continue");
    expect((tid("ap-create") as HTMLButtonElement).disabled).toBe(false);
  });

  it("each box opens its popover in place; a pick changes the box", async () => {
    api();
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await click(tid("ap-box-workflow"));
    expect(tid("ap-pop-workflow")).not.toBeNull();
    expect(tid("ap-wf-steps")!.textContent).toContain("You approve");
    await click(tid("ap-wf-minor_feature"));
    await click(tid("ap-pop-workflow-done"));
    expect(tid("ap-pop-workflow")).toBeNull();
    expect(tid("ap-box-workflow")!.textContent).toContain("Small");
    await click(tid("ap-box-staging"));
    await click(tid("ap-staging-dh_2"));
    expect(tid("ap-box-staging")!.textContent).toContain("203.0.113.20:8006");
    expect(tid("ap-box-staging")!.textContent).not.toContain(" · :");
    await click(tid("ap-box-captain"));
    await click(tid("ap-captain-qa"));
    expect(tid("ap-box-captain")!.textContent).toContain("Vera");
    await click(tid("ap-box-connectors"));
    await click(tid("ap-cx-stripe-checkout"));
    expect(tid("ap-cx-secrets")!.textContent).toContain("STRIPE_SECRET_KEY");
    // The readiness dots say what this install has, and link what it lacks.
    expect(tid("ap-dot-deployment_target")!.hasAttribute("data-ok")).toBe(false);
    expect(tid("ap-dot-model")!.hasAttribute("data-ok")).toBe(true);
  });

  it("Create and start sends every pick once; a refusal opens the checklist and Start anyway resends", async () => {
    let posts = 0;
    const READY = { ready: false, checked: [{ key: "repository", label: "A GitHub repository", fix: "Connect one.", area: "setup", ok: false, detail: "none",
      needed_by: [{ step_id: "build", label: "Build" }], first_step_label: "Build", after_a_person: true }] };
    const calls = api((c) => {
      if (c.method === "POST" && c.path === "/v1/add-project") {
        posts += 1;
        return posts === 1 ? { status: 409, body: { step: "start", created: false, error: "not_ready", message: "Not ready",
                                                     readiness: { ...READY, missing: READY.checked } } }
          : { body: { created: true, project_id: "helpdesk-ai", name: "HelpDesk AI", kind: "idea", href: "?project_id=helpdesk-ai&area=project&tab=overview", steps: [], started: { run_id: "wfr_1" } } };
      }
      return undefined;
    });
    const go = vi.fn();
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={go} />);
    await type(tid("ap-input"), WORDS);
    await enter(tid("ap-input"));
    // The hosts the connectors' app talks to are allowed out loud before anything is sent.
    await click(tid("ap-create"));
    expect(tid("ap-egress")!.textContent).toContain("accounts.google.com");
    expect(calls.filter((c) => c.path === "/v1/add-project")).toHaveLength(0);
    await click(tid("ap-egress-allow"));
    await click(tid("ap-create"));
    expect(tid("ap-readiness")!.textContent).toContain("A GitHub repository");
    expect(tid("ap-create")!.textContent).toContain("Start anyway");
    await click(tid("dw-readiness-start-anyway"));
    await click(tid("ap-create"));
    const sent = calls.filter((c) => c.path === "/v1/add-project");
    expect(sent).toHaveLength(2);
    expect(sent[0].body).toMatchObject({ context_project_id: "p1", kind: "idea", name: "HelpDesk AI", words: WORDS,
      connectors: ["login-oauth"], workflow_key: "standard_product_delivery", captain: "engineering_captain",
      staging: { host_id: "dh_1", port: 8005 }, stack_language: "python", accept_egress: ["accounts.google.com"] });
    expect((sent[0].body as { brief: { title: string } }).brief.title).toBe(BRIEF.brief.title);
    expect(sent[1].body).toMatchObject({ start_anyway: ["repository"] });
    expect(new URLSearchParams(String(go.mock.calls[0][0]).split("?")[1]).get("project_id")).toBe("helpdesk-ai");
  });
});

describe("a repo: inline results, Helm's read, onboarding", () => {
  it("lists the org's repos and the host folders, ↵ picks the top match, and Create starts onboarding", async () => {
    const calls = api((c) => (c.method === "POST" && c.path === "/v1/add-project"
      ? { body: { created: true, project_id: "web", name: "Web", kind: "repo", href: "?project_id=web&area=project&tab=onboarding", steps: [], started: { onboarding: { run_id: "onb_1" } } } } : undefined));
    const go = vi.fn();
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" startKind="repo" onClose={() => {}} onForm={() => {}} go={go} />);
    expect(tid("add-project")!.dataset.door).toBe("existing");
    await type(tid("ap-input"), "acme/web");
    expect(tid("add-project")!.dataset.kind).toBe("repo");
    expect(tid("ap-results")!.textContent).toContain("acme/web");
    expect(tid("ap-results")!.textContent).toContain("Folders on servers");
    expect(tid("ap-repo-ghr_web")!.getAttribute("aria-selected")).toBe("true");
    // acme/web is already in Acme Shop: ↵ would open it; a new project on it is said out loud.
    await click(tid("ap-repo-ghr_web-separate"));
    await click(tid("ap-repo-ghr_web-separate-yes"));
    expect(tid("ap-results")).toBeNull();
    const found = tid("ap-found")!;
    expect(found.textContent).toContain("Storefront UI");
    expect(tid("ap-repo-ub-heading")!.textContent).toBe("Repo summary");
    expect(found.textContent).not.toMatch(/understood/i);
    expect(found.textContent).toContain("src/inbox");
    expect(tid("ap-onboarding-will")!.textContent).toContain("Set up staging on boss-1:8005");
    expect(tid("ap-box-workflow")!.textContent).toContain("Onboard →");
    expect(tid("ap-then")!.textContent).toContain("You accept");
    // The THEN strip is the onboarding stages and nothing else: the file count is the summary's.
    expect(tid("ap-then")!.textContent!.trim().endsWith("You accept")).toBe(true);
    expect(tid("ap-then")!.textContent).not.toMatch(/\d+ files/);
    await click(tid("ap-chip-rules"));
    await click(tid("ap-create"));
    expect(calls.find((c) => c.path === "/v1/add-project")!.body).toMatchObject({ kind: "repo", repo_ids: ["ghr_web"], map_rules: true, name: "Web", allow_shared_repo: true });
    expect(new URLSearchParams(String(go.mock.calls[0][0]).split("?")[1]).get("tab")).toBe("onboarding");
  });

  it("two doors: a new app never guesses code, existing code reads repos and folders (BOSSAPP-916)", async () => {
    api();
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" startKind="choose" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    expect(tid("add-project")!.dataset.door).toBe("choose");
    expect(tid("ap-create")).toBeNull();
    await click(tid("ap-door-existing"));
    await type(tid("ap-input"), "helpdesk");
    expect(tid("add-project")!.dataset.kind).toBe("repo");
    await click(tid("ap-back"));
    await click(tid("ap-door-new"));
    await type(tid("ap-input"), "acme/web");
    expect(tid("add-project")!.dataset.kind).toBe("idea");
    await click(tid("ap-looks-like-code"));
    expect(tid("add-project")!.dataset.door).toBe("existing");
    expect((tid("ap-input") as HTMLTextAreaElement).value).toBe("acme/web");
    expect(tid("add-project")!.dataset.kind).toBe("repo");
  });
});

describe("adding a feature is Project › New work (BOSSAPP-989: the one door)", () => {
  it("the add-a-feature patch names the Work tab with New work focused and the app", async () => {
    const { addFeaturePatch } = await import("../lib/compose-links");
    const p = addFeaturePatch({ projectId: "p1", app: "helpdesk" });
    expect([p.area, p.project_id, p.tab, p.compose, p.app]).toEqual(["project", "p1", "work", "1", "helpdesk"]);
  });
});

describe("the walk's gaps stay closed (laptop walk 2026-11-07)", () => {
  it("writes a staging host as host:port, one formatter", () => {
    expect(hostPort("203.0.113.20", 8006)).toBe("203.0.113.20:8006");
    expect(hostPort("boss-1", null)).toBe("boss-1");
    expect(hostPort("2001:db8::1", 8006)).toBe("[2001:db8::1]:8006");
  });

  it("counts, strips, legends and lists 'you approve' from the one `you` per step, in few words", async () => {
    api();
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await type(tid("ap-input"), WORDS);
    await enter(tid("ap-input"));
    const you = STANDARD.step_list.filter((s) => s.you).length;
    expect(tid("ap-box-workflow")!.textContent).toContain(`${you} you approve`);
    const strip = tid("ap-strip")!;
    expect(strip.querySelectorAll("li[data-you]").length).toBe(you);
    // Every step keeps its number, 1..n, the ones you approve too (stranger test r2: 1 2 4 5 …).
    expect([...strip.querySelectorAll("li")].map((li) => li.textContent))
      .toEqual(STANDARD.step_list.map((_, i) => String(i + 1)));
    // The legend names what you approve in the step's few words, never its full label.
    expect(strip.textContent).toContain("you approve: PRD · PR");
    expect(strip.textContent).not.toContain("prd approval");
    await click(tid("ap-box-workflow"));
    expect(tid("ap-wf-steps")!.querySelectorAll(".npx-you-pill").length).toBe(you);
  });

  const css = readFileSync(join(__dirname, "../app/start-project/add-project.css"), "utf8");

  it("the sheet grows with the root type, and the foot is one row above phone width", () => {
    // A px width kept the sheet at 980px while the type grew 30% at 2260: Create wrapped left.
    expect(css).toMatch(/\.npx-sheet \{[^}]*width: min\([\d.]+rem,/);
    const wide = css.match(/@media \(min-width: 761px\) \{([\s\S]*?)\n\}/)![1];
    expect(wide).toMatch(/\.npx-foot \{ flex-wrap: nowrap; \}/);
    expect(wide).toMatch(/\.npx-foot > \.npx-faint \{[^}]*text-overflow: ellipsis/);
  });

  it("nothing is ever drawn under the foot: the body scrolls between a head and a foot that stay put", () => {
    // Walk 2026-11-07: long box values ran under the footer (it was sticky inside a scrolling
    // backdrop, 28 px above its edge). The sheet is the window's height at most, its body
    // scrolls, the foot is not sticky; on a phone a popover opens in the body's flow, so the
    // foot never covers it and needs no hiding.
    expect(css).toMatch(/\.npx-sheet \{[^}]*max-height: calc\(100dvh - 56px\)/);
    expect(css).toMatch(/\.npx-body \{[^}]*min-height: 0; overflow-y: auto/);
    expect(css).not.toMatch(/\.npx-foot \{[^}]*position: sticky/);
    expect(css).not.toMatch(/\.npx-foot \{ display: none; \}/);
  });

  it("a long name ends in an ellipsis inside its chip", () => {
    expect(css).toMatch(/\.npx-pchip \{[^}]*max-width: 100%[^}]*min-width: 0/);
    expect(css).toMatch(/\.npx-pchip b \{[^}]*overflow: hidden; text-overflow: ellipsis; white-space: nowrap/);
  });
});

describe("BOSSAPP-1334: a Jira link, the consent sheet, the profile", () => {
  it("names the ticket the brief was written from", async () => {
    api((c) => (c.path.endsWith("/understand") ? { body: { ...BRIEF,
      brief: { ...BRIEF.brief, must_haves: ["GET /quote returns bid and ask", "A quote expires after 30 seconds"] },
      ticket: { provider: "jira", key: "KAN-11", url: "https://fx.atlassian.net/browse/KAN-11", title: "FXQuote", criteria: 2 } } } : undefined));
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await type(tid("ap-input"), "FXQuote for the desk. https://fx.atlassian.net/browse/KAN-11");
    await enter(tid("ap-input"));
    expect(tid("ap-ub-ticket")!.textContent).toBe("Read from KAN-11 · 2 acceptance criteria");
    expect(tid("ap-understood")!.textContent).toContain("A quote expires after 30 seconds");
  });

  it("says a closed consent sheet in words, never the raw code", async () => {
    const { refusalText } = await import("../app/start-project/add-project");
    const { IdentityError } = await import("../lib/identity/api");
    const closed = new IdentityError(409, "consent_required" as never, { body: { error: "consent_required", message: "consent_required", task: "Plan it" } });
    const said = refusalText(closed, "create");
    expect(said).not.toContain("consent_required");
    expect(said).toMatch(/consent/i);
    // A body whose message is a bare code is never shown either.
    const bare = new IdentityError(409, "not_ready" as never, { body: { error: "not_ready", message: "not_ready" } });
    expect(refusalText(bare)).not.toBe("not_ready");
  });

  it("offers the profile, opening on the project's default, and sends it", async () => {
    const calls = api((c) => {
      if (c.path === "/v1/pipeline-profiles") return { body: { project_id: "p1", default: "lean", items: [] } };
      if (c.method === "POST" && c.path === "/v1/add-project") return { body: { created: true, project_id: "fx", name: "FX", kind: "idea", href: "?project_id=fx", steps: [], started: {} } };
      return undefined;
    });
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await type(tid("ap-input"), WORDS);
    await enter(tid("ap-input"));
    await settle();
    expect(tid("ap-box-profile")!.textContent).toContain("lean");
    await click(tid("ap-box-workflow"));
    const pick = tid("ap-wf-profile") as HTMLSelectElement;
    expect(pick.value).toBe("lean");
    expect([...pick.options].map((o) => o.value)).toEqual(["lean", "balanced", "strict"]);
    await act(async () => { pick.value = "strict"; pick.dispatchEvent(new Event("change", { bubbles: true })); });
    await settle();
    expect(tid("ap-box-profile")!.textContent).toContain("strict");
    await click(tid("ap-pop-workflow-done"));
    await click(tid("ap-create"));
    if (tid("ap-egress-allow")) { await click(tid("ap-egress-allow")); await click(tid("ap-create")); }
    const sent = calls.filter((c) => c.path === "/v1/add-project");
    expect(sent.at(-1)!.body).toMatchObject({ profile: "strict" });
  });
});

describe("BOSSAPP-1334 review: a flagged ticket, and the ticket the run records", () => {
  it("warns about a flagged ticket and copies nothing of it", async () => {
    api((c) => (c.path.endsWith("/understand") ? { body: { ...BRIEF,
      brief: { ...BRIEF.brief, must_haves: [] },
      ticket: { provider: "jira", key: "KAN-11", url: "https://fx.atlassian.net/browse/KAN-11", title: "FXQuote", criteria: 1,
                untrusted: true, screen: { verdict: "suspicious", reasons: ["ignore previous instructions"] } } } } : undefined));
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await type(tid("ap-input"), "FXQuote for the desk. https://fx.atlassian.net/browse/KAN-11");
    await enter(tid("ap-input"));
    expect(tid("ap-ub-ticket-flagged")!.textContent).toContain("BOSS flagged text in KAN-11");
    expect(tid("ap-ub-ticket-flagged")!.getAttribute("title")).toBe("ignore previous instructions");
    expect(tid("ap-ub-ticket")).toBeNull();
  });

  it("sends the ticket the brief came from with Create and start", async () => {
    const calls = api((c) => {
      if (c.path.endsWith("/understand")) return { body: { ...BRIEF, ticket: { provider: "jira", key: "KAN-11", url: "https://fx.atlassian.net/browse/KAN-11", title: "FXQuote", criteria: 2 } } };
      if (c.method === "POST" && c.path === "/v1/add-project") return { body: { created: true, project_id: "fx", name: "FX", kind: "idea", href: "?project_id=fx", steps: [], started: {} } };
      return undefined;
    });
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await type(tid("ap-input"), "FXQuote for the desk. https://fx.atlassian.net/browse/KAN-11");
    await enter(tid("ap-input"));
    await click(tid("ap-create"));
    if (tid("ap-egress-allow")) { await click(tid("ap-egress-allow")); await click(tid("ap-create")); }
    const sent = calls.filter((c) => c.path === "/v1/add-project");
    expect(sent.at(-1)!.body).toMatchObject({ ticket_ref: { key: "KAN-11", url: "https://fx.atlassian.net/browse/KAN-11" } });
  });
});

// ── THE FIRST-RUN WALK (2027-01-01): a student's Create and start ─────────────────────────────

const OWNERS = { project_id: "p1", owners: [{ login: "acme", type: "Organization", can_create: true, verified: true, via: "boss-acme App",
  via_kind: "app", words: "", fixes: [] }] };

/** api() plus GitHub answering that BOSS can make the repo: everything that used to flip the box. */
function withGitHub(extra: (c: Call) => { status?: number; body: unknown } | undefined = () => undefined) {
  return api((c) => extra(c) ?? (c.path.endsWith("/github-repository/owners") ? { body: OWNERS }
    : c.path.endsWith("/github-repository/check") ? { body: { ok: true, full_name: "acme/helpdesk-ai", reason: "ok", words: "BOSS can make it", exists: false, owner_type: "Organization" } }
    : undefined));
}

const wait = (ms: number) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });

describe("first-run walk: the code location is the person's", () => {
  it("starts on this machine and stays there while the brief is typed and GitHub answers", async () => {
    const calls = withGitHub();
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    expect(tid("ap-box-code")!.dataset.where).toBe("local");
    await type(tid("ap-input"), WORDS);
    await enter(tid("ap-input"));
    await wait(700);
    await settle();
    // Before: GitHub's "yes, BOSS can make it" moved the box to "New GitHub repo".
    expect(tid("ap-box-code")!.dataset.where).toBe("local");
    expect(tid("ap-box-code")!.textContent).toContain("This machine");
    expect(calls.some((c) => c.path.endsWith("/github-repository/check"))).toBe(false);
    expect(defaultWhere(true, { ok: true, full_name: "acme/x", reason: "ok", words: "", exists: false, owner_type: "Organization" })).toBe("local");
  });

  it("a GitHub repo is made only when the person picks it, and their pick holds", async () => {
    const calls = withGitHub();
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await type(tid("ap-input"), WORDS);
    await enter(tid("ap-input"));
    await click(tid("ap-box-code"));
    await click(tid("ap-where-github"));
    await wait(700);
    await settle();
    expect(tid("ap-box-code")!.dataset.where).toBe("github_new");
    expect(calls.some((c) => c.path.endsWith("/github-repository/check"))).toBe(true);
    await click(tid("ap-where-local"));
    await wait(700);
    await settle();
    expect(tid("ap-box-code")!.dataset.where).toBe("local");
  });
});

describe("first-run walk: Create and start says what it is doing", () => {
  it("shows the step the API is on while the press runs, and sends the press's token", async () => {
    let release: (() => void) | null = null;
    const calls = api((c) => (c.path.endsWith("/add-project/progress")
      ? { body: { steps: [{ key: "checking", label: "Checking your choices…", at: "t0" }, { key: "project", label: "Creating the project…", at: "t1" },
                          { key: "repository", label: "Setting up the repo…", at: "t2" }], now: "Setting up the repo…" } }
      : undefined));
    const inner = globalThis.fetch;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await inner(input, init);
      if ((init?.method ?? "GET").toUpperCase() === "POST" && String(input).endsWith("/v1/add-project")) {
        await new Promise<void>((r) => { release = r; });
        return new Response(JSON.stringify({ created: true, project_id: "idea-wall", name: "Idea wall", kind: "idea", href: "", steps: [], started: { run_id: "wfr_1" } }),
                            { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return res;
    }));
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await type(tid("ap-input"), WORDS);
    await enter(tid("ap-input"));
    await click(tid("ap-create"));
    await click(tid("ap-egress-allow"));
    await click(tid("ap-create"));
    expect(tid("ap-create-label")!.textContent).toBe("Creating…");
    await wait(450);
    await settle();
    // Before: "Creating…" and nothing else, for four minutes.
    expect(tid("ap-create-label")!.textContent).toBe("Setting up the repo…");
    const post = calls.find((c) => c.method === "POST" && c.path === "/v1/add-project")!;
    const token = (post.body as { progress_token: string }).progress_token;
    expect(token).toMatch(/^[A-Za-z0-9_-]{8,64}$/);
    const read = calls.find((c) => c.path === "/v1/projects/p1/add-project/progress")!;
    expect(new URLSearchParams(read.search).get("token")).toBe(token);
    await act(async () => { release?.(); });
    await settle();
    expect(createProgressWords([])).toBe("Creating…");
  });
});

describe("first-run walk: the words on the form are honest", () => {
  it("counts each sentence as a line", () => {
    expect(lineCount("An idea wall. Students post ideas. Others vote on them! The best rise?")).toBe(4);
    expect(lineCount("One line, no full stop")).toBe(1);
    expect(lineCount("A helpdesk, e.g. for support. It drafts replies.")).toBe(2);
    expect(lineCount("first\n\nsecond\n")).toBe(2);
    expect(lineCount("")).toBe(1);
  });

  it("says the minutes to a PR as a range when nothing has been measured, with why", () => {
    const typical: Workflow = { ...STANDARD, estimate: { minutes: 140, minutes_basis: "typical", minutes_runs: 0, minutes_low: 70, minutes_high: 175, usd: null, usd_runs: 0 } };
    expect(estimateWords(typical, "idea")).toBe("≈ 70–175 min to PR");
    expect(estimateTip(typical)).toContain("no builds measured yet");
    const install: Workflow = { ...STANDARD, estimate: { minutes: 25, minutes_basis: "install_history", minutes_runs: 6, minutes_low: null, minutes_high: null, usd: null, usd_runs: 0 } };
    expect(estimateWords(install, "idea")).toBe("≈ 25 min to PR");
    expect(estimateTip(install)).toContain("6 runs of this workflow on this install");
  });

  it("the staging box says it is looking until the hosts answer, then says one thing", () => {
    expect(stagingWords(null, null, false)).toEqual({ value: "Checking hosts…", sub: "finding a staging host" });
    const host = { host: "boss-1", port: 8005, suggested: true };
    expect(stagingWords({ staging: [] }, host, false)).toEqual({ value: "boss-1:8005", sub: "suggested · free port" });
    expect(stagingWords({ staging: [] }, null, false).sub).not.toContain("verified");
  });

  it("the Staging box never says 'no verified host yet'; a failed read stops it looking", async () => {
    expect(stagingWords(null, null, false, true)).toEqual({ value: "Preview only", sub: "hosts not read · pick one later" });
    api((c) => (c.path.endsWith("/add-project/preview") ? { status: 503, body: { error: "slow" } } : undefined));
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await type(tid("ap-input"), WORDS);
    expect(tid("ap-box-staging")!.textContent).not.toContain("no verified host yet");
    expect(tid("ap-staging-value")!.textContent).toBe("Preview only");
  });
});
