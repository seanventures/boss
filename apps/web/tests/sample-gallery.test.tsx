// @vitest-environment happy-dom
/**
 * TRY A SAMPLE — THE GALLERY AND ITS SETUP (BOSSAPP-1592; wireframes G–M). Every control, at the
 * fetch boundary, on the API's shapes (apps/api/app/routers/samples.py):
 *
 *   G  Add a project › Try a sample opens the gallery; the banking presets are its cards; a deep
 *      link opens a sample's confirm; with "BOSS samples" off it is the one-press Hello world
 *   H  the gallery: order, Hello world pre-selected (↵), creates chips, Open / ⋯ for one you have
 *   I  confirm: the rows, Stand-in or Connect yours, Set up sample → POST …/setup
 *   J  progress polled from GET …/setup until done; Keep working
 *   L1 a failed row's fixes → POST …/rows/{row}/retry (port, connect, skip, retry); Owner sets this
 *   K  done: Try with the bad / corrected / unsafe file → the start door with `sample_input`,
 *      Name one, Open project, Workflow, Gateway
 *   L3 exists: Open, Reset to start (asks once) → POST …/reset
 *   M  a banking sample: no repo or gateway; Done opens Knowledge › Documents
 *   and: refusals in words, a 404, and the same state after a reload (the server is the record).
 */
import React, { act } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SampleGallery, type HelloWorldStart } from "../app/start-project/sample-gallery";
import { StartProjectSheet } from "../app/start-project/start-sheet";
import { ProjectMenu } from "../app/project-menu";
import {
  expectSteps, fixesOf, galleryColumns, nameOneHref, progressOf, sampleHref,
  type Job, type JobRow, type SampleItem, type SampleList, type TryView,
} from "../lib/samples";
import { $$, click, mountAs, settle, stubFetch, tid, type, unmount, type Call } from "./_helpers/multirepo-fixtures";

afterEach(() => { unmount(); window.history.replaceState(null, "", "/"); });

const GW = "api-partner-onboarding";

function items(over: Partial<Record<string, Partial<SampleItem>>> = {}): SampleItem[] {
  const base: SampleItem[] = [
    { key: "hello-world", title: "Hello world", line: "Watch BOSS build a one-page app from plan to PR.", minutes: 8, icon: "code",
      kind: "app", order: 0, project_name: "Hello World", project_type: "app", open_tab: null,
      creates: [{ kind: "project", label: "Project", detail: "Hello World" }], rows: [], existing: null, setup: null },
    { key: GW, title: "API partner onboarding", line: "A partner sends a gateway config; BOSS checks, fixes and ships it.", minutes: 2,
      icon: "plugs-connected", kind: "gateway", order: 1, project_name: "Northgate Gateway", project_type: "app", open_tab: null,
      creates: [{ kind: "gateway", label: "Gateway", detail: "Stand-in staging + production on this host" }],
      rows: [
        { key: "project", label: "Project", detail: "Northgate Gateway (sample)" },
        { key: "repo", label: "Repo", detail: "Northgate gateway (Go) + gwlint" },
        { key: "workflow", label: "Workflow", detail: "API partner onboarding" },
        { key: "agents", label: "Agents", detail: "The workflow's agents" },
        { key: "gateway", label: "Gateway", detail: "Stand-in Northgate on this host" },
        { key: "targets", label: "Targets", detail: "Staging + production" },
        { key: "approvers", label: "Approvers", detail: "You on both seats" },
      ], existing: null, setup: null },
    { key: "data-quality", title: "Data quality RCA", line: "Root-cause a failed DQ check.", minutes: 3, icon: "database", kind: "data",
      order: 2, project_name: "Data quality", project_type: "knowledge_graph", open_tab: "documents", creates: [], existing: null, setup: null,
      rows: [{ key: "project", label: "Project", detail: "Data quality (sample)" }, { key: "knowledge", label: "Knowledge", detail: "DQ platform" },
             { key: "agents", label: "Agents", detail: "agents" }] },
    { key: "aml", title: "AML investigation", line: "Investigate an alert.", minutes: 3, icon: "detective", kind: "data",
      order: 3, project_name: "AML investigation", project_type: "knowledge_graph", open_tab: "documents", creates: [], existing: null, setup: null,
      rows: [{ key: "project", label: "Project", detail: "AML investigation (sample)" }, { key: "knowledge", label: "Knowledge", detail: "AML sample" },
             { key: "agents", label: "Agents", detail: "agents" }] },
  ];
  return base.map((i) => ({ ...i, ...(over[i.key] ?? {}) }));
}
const SOON = [{ key: "regulatory", title: "Regulatory compliance", icon: "scales", line: "Trace a regulation to the rules, code and data it touches." }];
const LIST = (over: Partial<Record<string, Partial<SampleItem>>> = {}, enabled = true): SampleList => ({ enabled, items: items(over), soon: SOON });
const HAVE = { project_id: "northgate-gateway", name: "Northgate Gateway", runs: 2, created_at: "2026-12-07T10:00:00Z" };

function job(states: Record<string, JobRow["state"]>, extra: Partial<Job> = {}, rowExtra: Record<string, Partial<JobRow>> = {}): Job {
  const rows = items()[1].rows.map((r) => ({ ...r, state: states[r.key] ?? "waiting", line: states[r.key] === "done" ? `${r.label} ok` : "",
                                             error: "", fixes: [], ...(rowExtra[r.key] ?? {}) }));
  const done = rows.filter((r) => ["done", "skipped", "owner"].includes(r.state)).length;
  return { id: "smp_1", sample_key: GW, project_id: "northgate-gateway", project_name: "Northgate Gateway",
           state: rows.some((r) => r.state === "running" || r.state === "waiting") ? "running" : rows.some((r) => r.state === "failed") ? "partial" : "done",
           done, total: rows.length, failed: rows.filter((r) => r.state === "failed").length, rows, live: true, ...extra };
}
const ALL_DONE = Object.fromEntries(items()[1].rows.map((r) => [r.key, "done" as const]));

function tryView(extra: Partial<TryView> = {}): TryView {
  return {
    sample_key: GW, project_id: "northgate-gateway", project_name: "Northgate Gateway", runs: 0, kind: "gateway", open_tab: null,
    ready: true, reason: "", workflow_key: "onboard_config_file",
    files: [
      { key: "partner-bad", label: "Start with the bad file", title: "Onboard the bad file", line: "The partner's first config", expect: ["Checks", "!You: what it may not", "Stops"], more: false },
      { key: "partner-corrected", label: "Start with the corrected file", title: "Onboard the corrected file", line: "Fixed by the partner", expect: ["Checks pass", "Merge", "!Production"], more: false },
      { key: "partner-unsafe", label: "Start with the unsafe file", title: "Onboard the unsafe file", line: "A finding only a person may close", expect: ["Checks"], more: true },
    ],
    approvals: { waiver: false, needed: 1, needs_second: true, others: ["Ana"], words: "Production needs 1 more approver who did not start the run.", href: "/identity/seats", seat: "cao" },
    ...extra,
  };
}

function hello(over: Partial<HelloWorldStart> = {}): HelloWorldStart {
  return { run: vi.fn(), busy: false, refusal: null, accepted: [], accept: vi.fn(), error: null, ...over };
}

async function mountGallery(list: SampleList, opts: { initialKey?: string | null; go?: (h: string) => void; onClose?: () => void; hw?: HelloWorldStart } = {}) {
  return mountAs(<SampleGallery list={list} homeId="home" initialKey={opts.initialKey ?? null} go={opts.go ?? vi.fn()}
                                onClose={opts.onClose ?? vi.fn()} helloWorld={opts.hw ?? hello()} pollMs={5} />);
}

const wait = (ms = 40) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });
const posted = (calls: Call[], path: string) => calls.filter((c) => c.method === "POST" && c.path === path);
const params = (href: string) => new URLSearchParams(String(href).split("?")[1]);

describe("the rules", () => {
  it("columns, progress, fixes, expect steps and links", () => {
    expect([1600, 1280, 768, 400].map(galleryColumns)).toEqual([5, 3, 2, 1]);
    expect(progressOf(job({ project: "done", repo: "done", workflow: "done", agents: "owner", gateway: "failed" })).words).toBe("4 of 7 · 1 failed");
    const row = { key: "gateway", label: "Gateway", detail: "", state: "failed" as const, line: "", error: "18080 in use",
                  fixes: [{ choice: "skip" as const, label: "Finish without a gateway" }, { choice: "connect" as const, label: "Connect" }, { choice: "port" as const, label: "Use :18090", port: 18090 }] };
    expect(fixesOf(row).map((f) => f.choice)).toEqual(["port", "connect", "skip"]);
    expect(fixesOf({ ...row, fixes: [] }).map((f) => f.choice)).toEqual(["retry"]);
    expect(expectSteps(["Merge", "!Production"])).toEqual([{ label: "Merge", you: false }, { label: "Production", you: true }]);
    expect(nameOneHref({ href: "/identity/seats", seat: "cao" })).toBe("/identity/seats?seat=cao");
    expect(sampleHref(GW)).toBe("/?new_project=sample&sample=api-partner-onboarding");
  });
});

describe("H · the gallery", () => {
  it("lists every sample in order, Hello world pre-selected, with its creates chips and tooltips", async () => {
    stubFetch(() => undefined);
    await mountGallery(LIST());
    const cards = $$('[data-testid^="smp-card-"]');
    expect(cards.map((c) => c.getAttribute("data-testid"))).toEqual(["smp-card-hello-world", `smp-card-${GW}`, "smp-card-data-quality", "smp-card-aml", "smp-card-regulatory"]);
    expect(tid("smp-card-hello-world")!.getAttribute("aria-selected")).toBe("true");
    expect(tid(`smp-creates-${GW}-gateway`)!.getAttribute("title")).toBe("Stand-in staging + production on this host");
    expect(tid("smp-primary")!.textContent).toContain("Set up Hello world");
    // RE-WALK S-3: wireframe H's fifth card. This test once pinned the Regulatory card ABSENT;
    // the wireframe has it, greyed, "Coming soon" (the server's `soon`, never in `items`), so it
    // is drawn and offers nothing to set up or select.
    const soon = tid("smp-card-regulatory")!;
    expect(soon.getAttribute("aria-disabled")).toBe("true");
    expect(tid("smp-soon-regulatory")!.textContent).toContain("Coming soon");
    expect(soon.querySelector("svg")).not.toBeNull();
    expect(soon.querySelector("button")).toBeNull();
    await click(soon);
    expect(tid("smp-card-hello-world")!.getAttribute("aria-selected")).toBe("true");
  });

  it("re-walk S-3: a Hello world the org already has (the server's `existing`) says Open, not Set up", async () => {
    stubFetch(() => undefined);
    const go = vi.fn();
    await mountGallery(LIST({ "hello-world": { existing: { project_id: "hello-world", name: "Hello World", runs: 1, created_at: null } } }), { go });
    expect(tid("smp-setup-hello-world")).toBeNull();
    await click(tid("smp-open-hello-world"));
    expect(String(go.mock.calls[0][0])).toContain("hello-world");
  });

  it("Hello world's Set up, the primary and ↵ all start its one-press path", async () => {
    stubFetch(() => undefined);
    const hw = hello();
    await mountGallery(LIST(), { hw });
    await click(tid("smp-setup-hello-world"));
    await click(tid("smp-primary"));
    await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })); });
    expect(hw.run).toHaveBeenCalledTimes(3);
  });

  it("Hello world's refusal shows in the gallery", async () => {
    stubFetch(() => undefined);
    await mountGallery(LIST(), { hw: hello({ error: "Not created: you cancelled the check." }) });
    expect(tid("smp-error")!.textContent).toBe("Not created: you cancelled the check.");
  });

  it("a sample you have says Open (and ⋯ for the gateway); Open goes to its project", async () => {
    stubFetch(() => undefined);
    const go = vi.fn();
    await mountGallery(LIST({ [GW]: { existing: HAVE }, aml: { existing: { ...HAVE, project_id: "aml-investigation", name: "AML investigation" } } }), { go });
    expect(tid(`smp-setup-${GW}`)).toBeNull();
    expect(tid(`smp-more-${GW}`)).not.toBeNull();
    expect(tid("smp-more-aml")).toBeNull();
    await click(tid(`smp-open-${GW}`));
    expect(params(go.mock.calls[0][0]).get("project_id")).toBe("northgate-gateway");
    expect(params(go.mock.calls[0][0]).has("new_project")).toBe(false);
    await click(tid("smp-open-aml"));
    expect([params(go.mock.calls[1][0]).get("area"), params(go.mock.calls[1][0]).get("kg_tab")]).toEqual(["knowledge", "documents"]);
  });

  it("Esc closes", async () => {
    stubFetch(() => undefined);
    const onClose = vi.fn();
    await mountGallery(LIST(), { onClose });
    await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(onClose).toHaveBeenCalled();
  });
});

describe("I · confirm and J · progress", () => {
  it("Set up opens the confirm with its seven rows; Back returns", async () => {
    stubFetch(() => undefined);
    await mountGallery(LIST());
    await click(tid(`smp-setup-${GW}`));
    expect(tid("smp-confirm")!.getAttribute("data-kind")).toBe("gateway");
    expect($$('[data-testid^="smp-confirm-"]').filter((e) => e.classList.contains("smp-add")).length).toBe(7);
    expect(tid("smp-gw-standin")!.getAttribute("aria-pressed")).toBe("true");
    expect(tid("smp-name-one-confirm")!.getAttribute("href")).toBe("/identity/seats?seat=cao");
    // The seats are the ORGANIZATION's (security review of #485): said on the chip.
    expect(tid("smp-chip-approver")!.textContent).toContain("org-wide");
    expect(tid("smp-chip-approver")!.getAttribute("title")).toContain("organization's CEO and CAO approver");
    await click(tid("smp-back"));
    expect(tid("smp-gallery")).not.toBeNull();
  });

  it("Set up sample posts the stand-in, polls the rows until done, then opens Done", async () => {
    let finish = false;
    const calls = stubFetch((c) => {
      if (c.method === "POST" && c.path === `/v1/samples/${GW}/setup`) return { body: job({ project: "running" }) };
      if (c.method === "GET" && c.path === `/v1/samples/${GW}/setup`) {
        return { body: !finish ? job({ project: "done", repo: "done", workflow: "done", agents: "done", gateway: "running" }) : job(ALL_DONE) };
      }
      if (c.method === "GET" && c.path === `/v1/samples/${GW}/try`) return { body: tryView() };
      return undefined;
    });
    await mountGallery(LIST(), { initialKey: GW });
    expect(tid("smp-confirm")).not.toBeNull();
    await click(tid("smp-setup-go"));
    const body = posted(calls, `/v1/samples/${GW}/setup`)[0].body as { setup_id: string; gateway: unknown };
    expect(body.setup_id).toMatch(/^smp_[0-9a-f]{16}$/);
    expect(body.gateway).toEqual({ mode: "standin" });
    expect(tid("smp-progress")).not.toBeNull();
    await wait(10);
    expect(tid("smp-count")!.textContent).toBe("4 of 7");
    expect(tid("smp-row-gateway")!.getAttribute("data-state")).toBe("running");
    finish = true;
    await wait(40);
    expect(tid("smp-done-title")!.textContent).toBe("Northgate Gateway is ready");
  });

  it("what only an Owner may turn on is listed on its row and on Done", async () => {
    const needs = ["skill: gateway-config-lint", "grant: deploy_config to Release manager"];
    const withNeeds = job(ALL_DONE, {}, { workflow: { state: "owner", line: "Onboard a config file ready · an Owner turns on 2 more", needs } });
    const going = job({ ...ALL_DONE, approvers: "running" }, {}, { workflow: { state: "owner", line: "an Owner turns on 2 more", needs } });
    let finish = false;
    stubFetch((c) => {
      if (c.method === "POST" && c.path === `/v1/samples/${GW}/setup`) return { body: going };
      if (c.method === "GET" && c.path === `/v1/samples/${GW}/setup`) return { body: finish ? withNeeds : going };
      if (c.method === "GET" && c.path === `/v1/samples/${GW}/try`) return { body: tryView() };
      return undefined;
    });
    await mountGallery(LIST(), { initialKey: GW });
    await click(tid("smp-setup-go"));
    await wait(10);
    expect(tid("smp-row-needs-workflow")!.textContent).toContain("skill: gateway-config-lint");
    finish = true;
    await wait(40);
    expect(tid("smp-done-owner-needs")!.textContent).toContain("grant: deploy_config to Release manager");
  });

  const OPTIONS = { folders: ["/srv/gateways"], hosts: [{ id: "host_1", name: "edge-1", address: "192.0.2.41" }] };
  const PLAN_OK = { ok: true, problems: [], base_url: "https://192.0.2.40", health_url: "https://192.0.2.40/readyz",
                    directory: "/srv/gateways/tenants", host_id: "host_1", host_address: "192.0.2.41",
                    reload: { url: "https://192.0.2.40/-/reload", ok: true, line: null } };
  const pick = async (el: HTMLElement | null, value: string) => {
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(el, value);
      el!.dispatchEvent(new Event("change", { bubbles: true }));
    });
  };

  it("Connect yours: folder and Fleet host from the install's choices, checked, then sent", async () => {
    const calls = stubFetch((c) => {
      if (c.path === `/v1/samples/${GW}/connect-options`) {
        return { body: c.search.includes("base_url") ? { ...OPTIONS, plan: PLAN_OK } : OPTIONS };
      }
      return c.method === "POST" ? { body: job({ project: "running" }) } : undefined;
    });
    await mountGallery(LIST(), { initialKey: GW });
    await click(tid("smp-gw-connect"));
    expect(tid("smp-setup-go")!.hasAttribute("disabled")).toBe(true);
    expect($$('[data-testid="smp-gw-form-host"] option').map((o) => o.textContent)).toEqual(["This machine", "edge-1 · 192.0.2.41"]);
    await type(tid("smp-gw-form-base"), "https://192.0.2.40");
    await type(tid("smp-gw-form-reload"), "/-/reload");
    await type(tid("smp-gw-form-health"), "/readyz");
    await type(tid("smp-gw-form-dir"), "/srv/gateways/tenants");
    await pick(tid("smp-gw-form-host"), "host_1");
    await click(tid("smp-gw-form-go"));
    const checked = calls.filter((c) => c.path === `/v1/samples/${GW}/connect-options` && c.search.includes("base_url")).at(-1)!;
    expect(new URLSearchParams(checked.search).get("host_id")).toBe("host_1");
    // Not the project open now: the sample's own project, and there is none before setup.
    expect(new URLSearchParams(checked.search).has("project_id")).toBe(false);
    expect(tid("smp-confirm-gateway")!.textContent).toContain("Your gateway at https://192.0.2.40");
    await click(tid("smp-setup-go"));
    expect(posted(calls, `/v1/samples/${GW}/setup`)[0].body).toMatchObject({
      gateway: { mode: "connect", base_url: "https://192.0.2.40", reload_path: "/-/reload", health_path: "/readyz",
                 directory: "/srv/gateways/tenants", host_id: "host_1" } });
  });

  it("Connect yours: a reload URL BOSS may not call says the exact .env line, and nothing is sent", async () => {
    const line = "BOSS_CONFIG_RELOAD_URLS=https://192.0.2.40/-/reload";
    const calls = stubFetch((c) => (c.path === `/v1/samples/${GW}/connect-options`
      ? { body: c.search.includes("base_url")
          ? { ...OPTIONS, plan: { ...PLAN_OK, ok: false, host_id: null, host_address: null,
                                  reload: { url: "https://192.0.2.40/-/reload", ok: false, line, words: "BOSS calls a reload URL only when the install allows it." } } }
          : OPTIONS }
      : undefined));
    await mountGallery(LIST(), { initialKey: GW });
    await click(tid("smp-gw-connect"));
    await type(tid("smp-gw-form-base"), "https://192.0.2.40");
    await type(tid("smp-gw-form-reload"), "/-/reload");
    await type(tid("smp-gw-form-dir"), "/srv/gateways/tenants");
    await click(tid("smp-gw-form-go"));
    expect(tid("smp-gw-form-line")!.textContent).toBe(line);
    expect(tid("smp-gw-form")).not.toBeNull();
    expect(posted(calls, `/v1/samples/${GW}/setup`)).toHaveLength(0);
  });

  // UI walk of #485 (S-2): an Admin's Connect yours answered 403 and the form did nothing.
  it("Connect yours refused (403): says who can, the form is disabled with that tooltip, nothing is sent", async () => {
    const who = "Only an Owner or Admin of the organization can connect a gateway (deployment_target:manage). Use the stand-in, or ask one of them.";
    const calls = stubFetch((c) => (c.path === `/v1/samples/${GW}/connect-options`
      ? { status: 403, body: { error: "forbidden", message: who, permission: "deployment_target:manage", who: "an Owner or Admin of the organization" } }
      : undefined));
    await mountGallery(LIST(), { initialKey: GW });
    await click(tid("smp-gw-connect"));
    expect(tid("smp-gw-form-denied")!.textContent).toContain(who);
    for (const k of ["base", "reload", "health", "dir", "host"]) expect(tid(`smp-gw-form-${k}`)!.hasAttribute("disabled")).toBe(true);
    const go = tid("smp-gw-form-go")!;
    expect(go.hasAttribute("disabled")).toBe(true);
    expect(go.getAttribute("title")).toBe(who);
    expect(go.getAttribute("data-kind")).toBe("primary");
    expect(tid("smp-gw-connect")!.getAttribute("title")).toBe(who);
    expect(tid("smp-setup-go")!.getAttribute("title")).toContain("choose Stand-in");
    // Back to the stand-in: the setup is open again.
    await click(tid("smp-gw-standin"));
    expect(tid("smp-setup-go")!.hasAttribute("disabled")).toBe(false);
    expect(posted(calls, `/v1/samples/${GW}/setup`)).toHaveLength(0);
  });

  // UI re-walk 2 N-9: the loopback refusal showed, but Set up sample stayed enabled and posted
  // the refused gateway into the step-up (the passkey sheet opened).
  it("a refused gateway holds Set up sample (tooltip says why, ⌘↵ too) until it is changed and passes", async () => {
    const why = "Your gateway's health URL is http://127.0.0.1:8080/readyz, a loopback address (127.0.0.1).";
    let refuse = true;
    const calls = stubFetch((c) => {
      if (c.path === `/v1/samples/${GW}/connect-options`) {
        if (!c.search.includes("base_url")) return { body: OPTIONS };
        return { body: { ...OPTIONS, plan: refuse ? { ...PLAN_OK, ok: false, problems: [why] } : PLAN_OK } };
      }
      return c.method === "POST" ? { body: job({ project: "running" }) } : undefined;
    });
    await mountGallery(LIST(), { initialKey: GW });
    await click(tid("smp-gw-connect"));
    await type(tid("smp-gw-form-base"), "http://127.0.0.1:8080");
    await type(tid("smp-gw-form-dir"), "/srv/gateways/tenants");
    // Filled in but not checked: held.
    expect(tid("smp-setup-go")!.hasAttribute("disabled")).toBe(true);
    expect(tid("smp-setup-go")!.getAttribute("title")).toContain("Use this gateway");
    await click(tid("smp-gw-form-go"));
    expect(tid("smp-gw-form-plan")!.textContent).toContain("loopback");
    const go = tid("smp-setup-go")!;
    expect(go.hasAttribute("disabled")).toBe(true);
    expect(go.getAttribute("title")).toBe(`BOSS refused this gateway: ${why}`);
    expect(tid("smp-confirm-gateway-held")!.textContent).toBe("Refused");
    await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", metaKey: true, bubbles: true })); });
    expect(posted(calls, `/v1/samples/${GW}/setup`)).toHaveLength(0);
    // Changed to a reachable address and checked: open again.
    refuse = false;
    await type(tid("smp-gw-form-base"), "https://192.0.2.40");
    await click(tid("smp-gw-form-go"));
    expect(tid("smp-setup-go")!.hasAttribute("disabled")).toBe(false);
    expect(tid("smp-confirm-gateway-held")).toBeNull();
    await click(tid("smp-setup-go"));
    expect(posted(calls, `/v1/samples/${GW}/setup`)[0].body).toMatchObject({ gateway: { mode: "connect", base_url: "https://192.0.2.40" } });
  });

  it("Use this gateway says what is missing until the form can be checked; a failed check says why in the form", async () => {
    stubFetch((c) => (c.path === `/v1/samples/${GW}/connect-options`
      ? (c.search.includes("base_url") ? { status: 500, body: { error: "boom", message: "The check failed." } } : { body: OPTIONS })
      : undefined));
    await mountGallery(LIST(), { initialKey: GW });
    await click(tid("smp-gw-connect"));
    expect(tid("smp-gw-form-go")!.getAttribute("title")).toBe("Fill in a Base URL (http:// or https://) and a Tenant folder (starting with /)");
    expect(tid("smp-gw-form-missing")).not.toBeNull();
    await type(tid("smp-gw-form-base"), "http://127.0.0.1:8080");
    expect(tid("smp-gw-form-go")!.getAttribute("title")).toBe("Fill in a Tenant folder (starting with /)");
    await type(tid("smp-gw-form-dir"), "/srv/gateways/tenants");
    expect(tid("smp-gw-form-missing")).toBeNull();
    expect(tid("smp-gw-form-go")!.hasAttribute("disabled")).toBe(false);
    await click(tid("smp-gw-form-go"));
    expect(tid("smp-gw-form-error")!.textContent).toContain("The check failed.");
  });

  it("Approver › Leave as is keeps the org's seats: the row says so and the setup posts approvers keep", async () => {
    const calls = stubFetch((c) => (c.method === "POST" ? { body: job({ project: "running" }) } : c.method === "GET" ? { body: job({ project: "running" }) } : undefined));
    await mountGallery(LIST(), { initialKey: GW });
    expect(tid("smp-approver-me")!.getAttribute("aria-pressed")).toBe("true");
    await click(tid("smp-approver-keep"));
    expect(tid("smp-approver-keep")!.getAttribute("aria-pressed")).toBe("true");
    expect(tid("smp-confirm-approvers")!.textContent).toContain("Seats left as they are");
    await click(tid("smp-setup-go"));
    expect(posted(calls, `/v1/samples/${GW}/setup`)[0].body).toMatchObject({ approvers: "keep", gateway: { mode: "standin" } });
  });

  it("the confirm says a step-up comes first", async () => {
    stubFetch(() => undefined);
    await mountGallery(LIST(), { initialKey: GW });
    expect(tid("smp-confirm-stepup")!.textContent).toContain("confirm it's you");
    expect(tid("smp-setup-go")!.getAttribute("title")).toContain("confirm it's you first");
  });

  it("a 404 while polling stops polling and returns to the confirm with why", async () => {
    let gone = false;
    const calls = stubFetch((c) => {
      if (c.method === "POST" && c.path === `/v1/samples/${GW}/setup`) return { body: job({ project: "running" }) };
      if (c.method === "GET" && c.path === `/v1/samples/${GW}/setup`) return gone ? undefined : { body: job({ project: "running" }) };
      return undefined;
    });
    await mountGallery(LIST(), { initialKey: GW });
    await click(tid("smp-setup-go"));
    expect(tid("smp-progress")).not.toBeNull();
    gone = true;
    await wait(40);
    const polls = () => calls.filter((c) => c.method === "GET" && c.path === `/v1/samples/${GW}/setup`).length;
    const after404 = polls();
    await wait(40);
    expect(polls()).toBe(after404);
    expect(tid("smp-confirm")).not.toBeNull();
    expect(tid("smp-error")!.textContent).toContain("not on the server any more");
  });

  it("a refused setup says why and stays on the confirm", async () => {
    stubFetch((c) => (c.method === "POST" ? { status: 403, body: { error: "forbidden", message: "You may not create projects (project:create)." } } : undefined));
    await mountGallery(LIST(), { initialKey: GW });
    await click(tid("smp-setup-go"));
    expect(tid("smp-error")!.textContent).toBe("You may not create projects (project:create).");
    expect(tid("smp-confirm")).not.toBeNull();
  });

  it("Keep working closes; the setup goes on on the server", async () => {
    stubFetch((c) => (c.method === "POST" ? { body: job({ project: "running" }) } : c.method === "GET" ? { body: job({ project: "running" }) } : undefined));
    const onClose = vi.fn();
    await mountGallery(LIST(), { initialKey: GW, onClose });
    await click(tid("smp-setup-go"));
    await click(tid("smp-keep-working"));
    expect(onClose).toHaveBeenCalled();
  });
});

describe("L1 · a failed row's fixes", () => {
  const BUSY = job({ project: "done", repo: "done", workflow: "done", agents: "done", gateway: "failed", targets: "waiting", approvers: "owner" },
                   { state: "partial" },
                   { gateway: { error: "18080 in use by another process", fixes: [
                     { choice: "port", label: "Use :18090", port: 18090, environment: "staging" },
                     { choice: "connect", label: "Connect your gateway" }, { choice: "skip", label: "Finish without a gateway" }] },
                     approvers: { line: "Needs approval_rule:manage · an Owner sets this" } });
  const running = (calls: () => void) => (c: Call) => {
    if (c.method === "GET" && c.path === `/v1/samples/${GW}/setup`) return { body: BUSY };
    if (c.method === "POST" && c.path.endsWith("/retry")) { calls(); return { body: { ...BUSY, state: "running" as const } }; }
    return undefined;
  };
  const listRunning = LIST({ [GW]: { existing: HAVE, setup: { state: "partial", done: 5, total: 7, job_id: "smp_1" } } });

  it("shows the reason, the owner row, and each fix posts its choice", async () => {
    const calls = stubFetch(running(() => undefined));
    await mountGallery(listRunning, { initialKey: GW });
    expect(tid("smp-row-line-gateway")!.textContent).toBe("18080 in use by another process");
    expect(tid("smp-row-approvers")!.textContent).toContain("Owner sets this");
    expect($$('[data-testid="smp-fixes-gateway"] button').map((b) => b.getAttribute("data-testid")))
      .toEqual(["smp-fix-gateway-port", "smp-fix-gateway-connect", "smp-fix-gateway-skip"]);
    await click(tid("smp-fix-gateway-port"));
    expect(posted(calls, `/v1/samples/${GW}/setup/rows/gateway/retry`).at(-1)!.body).toEqual({ choice: "port", port: 18090 });
  });

  it("Finish without a gateway", async () => {
    const calls = stubFetch(running(() => undefined));
    await mountGallery(listRunning, { initialKey: GW });
    await click(tid("smp-fix-gateway-skip"));
    expect(posted(calls, `/v1/samples/${GW}/setup/rows/gateway/retry`).at(-1)!.body).toEqual({ choice: "skip" });
  });

  it("Connect your gateway opens the form in place, checks it and posts it", async () => {
    const calls = stubFetch((c) => (c.path === `/v1/samples/${GW}/connect-options`
      ? { body: { folders: ["/srv/gateways"], hosts: [], plan: { ok: true, problems: [], base_url: "https://192.0.2.41", health_url: "",
                  directory: "/srv/gateways/t", host_id: null, host_address: null, reload: { url: null, ok: true, line: null } } } }
      : running(() => undefined)(c)));
    await mountGallery(listRunning, { initialKey: GW });
    await click(tid("smp-fix-gateway-connect"));
    await type(tid("smp-fix-form-base"), "https://192.0.2.41");
    await type(tid("smp-fix-form-dir"), "/srv/gateways/t");
    await click(tid("smp-fix-form-go"));
    expect(posted(calls, `/v1/samples/${GW}/setup/rows/gateway/retry`).at(-1)!.body)
      .toEqual({ choice: "connect", gateway: { mode: "connect", base_url: "https://192.0.2.41", directory: "/srv/gateways/t" } });
    // The sample project being set up is the one asked about.
    const asked = calls.filter((c) => c.path === `/v1/samples/${GW}/connect-options`);
    expect(asked.length).toBeGreaterThan(0);
    expect(asked.every((c) => new URLSearchParams(c.search).get("project_id") === "northgate-gateway")).toBe(true);
  });

  it("a row with no named fix offers Retry", async () => {
    const failedRepo = job({ project: "done", repo: "failed" }, { state: "partial" }, { repo: { error: "Repo import failed: disk full" } });
    const calls = stubFetch((c) => (c.method === "GET" ? { body: failedRepo } : c.method === "POST" ? { body: failedRepo } : undefined));
    await mountGallery(listRunning, { initialKey: GW });
    await click(tid("smp-fix-repo-retry"));
    expect(posted(calls, `/v1/samples/${GW}/setup/rows/repo/retry`).at(-1)!.body).toEqual({ choice: "retry" });
  });

  it("a refused fix says why", async () => {
    stubFetch((c) => (c.method === "GET" ? { body: BUSY } : c.method === "POST" ? { status: 409, body: { error: "setup_running", message: "The setup is still running." } } : undefined));
    await mountGallery(listRunning, { initialKey: GW });
    await click(tid("smp-fix-gateway-skip"));
    expect(tid("smp-error")!.textContent).toBe("The setup is still running.");
  });

  it("Continue to Try it from a partial setup", async () => {
    stubFetch((c) => (c.method === "GET" && c.path.endsWith("/setup") ? { body: BUSY } : c.path.endsWith("/try") ? { body: tryView({ ready: false, reason: "Try it waits until a gateway exists." }) } : undefined));
    await mountGallery(listRunning, { initialKey: GW });
    await click(tid("smp-to-done"));
    expect(tid("smp-try-go-partner-bad")!.hasAttribute("disabled")).toBe(true);
    expect(tid("smp-try-go-partner-bad")!.getAttribute("title")).toBe("Try it waits until a gateway exists.");
    expect(tid("smp-try-why")!.textContent).toContain("Try it waits until a gateway exists.");
  });
});

describe("L1 · a gateway finished without, fixed later", () => {
  const SKIPPED = job({ project: "done", repo: "done", workflow: "done", agents: "done", gateway: "skipped", targets: "skipped", approvers: "done" },
                      { state: "done", live: false },
                      { gateway: { line: "Finished without a gateway · Try it waits until a gateway exists", fixes: [
                        { choice: "standin", label: "Start the stand-in" }, { choice: "connect", label: "Connect your gateway" }] } });
  const serve = (c: Call) => {
    if (c.method === "GET" && c.path === `/v1/samples/${GW}/setup`) return { body: SKIPPED };
    if (c.method === "GET" && c.path === `/v1/samples/${GW}/try`) return { body: tryView({ ready: false, reason: "Try it waits until a gateway exists." }) };
    if (c.method === "POST" && c.path.endsWith("/retry")) return { body: job(ALL_DONE) };
    return undefined;
  };

  it("Done's Set up the gateway opens the rows; Start the stand-in posts its choice", async () => {
    const calls = stubFetch(serve);
    await mountGallery(LIST({ [GW]: { existing: HAVE } }), { initialKey: GW });
    await click(tid("smp-exists-try"));
    expect(tid("smp-try-why")!.textContent).toContain("Try it waits until a gateway exists.");
    await click(tid("smp-try-fix"));
    expect(tid("smp-row-gateway")!.textContent).toContain("Skipped");
    expect($$('[data-testid="smp-fixes-gateway"] button').map((b) => b.getAttribute("data-testid")))
      .toEqual(["smp-fix-gateway-standin", "smp-fix-gateway-connect"]);
    await click(tid("smp-fix-gateway-standin"));
    expect(posted(calls, `/v1/samples/${GW}/setup/rows/gateway/retry`).at(-1)!.body).toEqual({ choice: "standin" });
  });

  it("an already-set-up sample's See setup reads the server's rows", async () => {
    const calls = stubFetch(serve);
    await mountGallery(LIST({ [GW]: { existing: HAVE } }), { initialKey: GW });
    await click(tid("smp-exists-setup"));
    expect(calls.some((c) => c.method === "GET" && c.path === `/v1/samples/${GW}/setup`)).toBe(true);
    expect(tid("smp-row-gateway")).not.toBeNull();
  });

  it("a done row offers no fix; a waiting row with none offers none", () => {
    const base = { key: "targets", label: "Targets", detail: "", line: "", error: "" };
    expect(fixesOf({ ...base, state: "done", fixes: [{ choice: "retry", label: "Retry" }] })).toEqual([]);
    expect(fixesOf({ ...base, state: "waiting", fixes: [] })).toEqual([]);
    expect(fixesOf({ ...base, state: "skipped", fixes: [{ choice: "connect", label: "C" }, { choice: "standin", label: "S" }] }).map((f) => f.choice))
      .toEqual(["standin", "connect"]);
  });
});

describe("K · Done: Try it", () => {
  const exists = LIST({ [GW]: { existing: HAVE } });
  const start = (c: Call) => {
    if (c.path === `/v1/samples/${GW}/try`) return { body: tryView() };
    if (c.method === "POST" && c.path === "/api/delivery-workflows") return { body: { run: { id: "wfr_42" } } };
    return undefined;
  };
  async function toDone(go = vi.fn()) {
    await mountGallery(exists, { initialKey: GW, go });
    expect(tid("smp-exists")).not.toBeNull();
    await click(tid("smp-to-try"));
    return go;
  }

  for (const [file, how] of [["partner-bad", "button"], ["partner-corrected", "button"], ["partner-unsafe", "More"]] as const) {
    it(`${file} starts Onboard a config file with that file and opens the run`, async () => {
      const calls = stubFetch(start);
      const go = await toDone();
      if (how === "More") await click(tid("smp-more"));
      await click(tid(`smp-try-go-${file}`));
      expect(posted(calls, "/api/delivery-workflows")[0].body).toMatchObject({
        action: "start", project_id: "northgate-gateway", workflow_key: "onboard_config_file", sample_input: file });
      const href = params(go.mock.calls[0][0]);
      expect([href.get("area"), href.get("wfr"), href.get("project_id")]).toEqual(["delivery_workflows", "wfr_42", "northgate-gateway"]);
    });
  }

  it("shows what each file will reach, the second-approver line and its Name one", async () => {
    stubFetch(start);
    await toDone();
    expect($$('[data-testid="smp-expect-partner-corrected"] .smp-step').map((s) => [s.textContent, s.hasAttribute("data-you")]))
      .toEqual([["Checks pass", false], ["Merge", false], ["Production", true]]);
    expect(tid("smp-second-approver")!.textContent).toContain("Production needs a second approver.");
    expect(tid("smp-name-one")!.getAttribute("href")).toBe("/identity/seats?seat=cao");
  });

  it("no second-approver line when one is named (or one person approves every tier)", async () => {
    stubFetch((c) => (c.path.endsWith("/try") ? { body: tryView({ approvals: { waiver: true, needed: 0, needs_second: false, others: [], words: "", href: "/identity/seats", seat: "cao" } }) } : undefined));
    await toDone();
    expect(tid("smp-second-approver")).toBeNull();
  });

  it("Open project, Workflow and Gateway go to the project, its Workflows and Infra", async () => {
    stubFetch(start);
    const go = await toDone();
    await click(tid("smp-open-project"));
    expect(params(go.mock.calls[0][0]).get("project_id")).toBe("northgate-gateway");
    expect(params(tid("smp-open-workflow")!.getAttribute("href")!).get("area")).toBe("delivery_workflows");
    expect(params(tid("smp-open-gateway")!.getAttribute("href")!).get("area")).toBe("infra");
  });

  it("a refused start says why and opens nothing", async () => {
    stubFetch((c) => (c.path.endsWith("/try") ? { body: tryView() }
      : c.path === "/api/delivery-workflows" ? { status: 409, body: { error: "The partner's files belong to the API partner onboarding sample project." } } : undefined));
    const go = await toDone();
    await click(tid("smp-try-go-partner-bad"));
    expect(tid("smp-error")!.textContent).toBe("The partner's files belong to the API partner onboarding sample project.");
    expect(go).not.toHaveBeenCalled();
  });

  it("a sample that is not set up any more says so (404)", async () => {
    stubFetch((c) => (c.path.endsWith("/try") ? { status: 404, body: { error: "not_set_up", message: "API partner onboarding is not set up in this organization." } } : undefined));
    await toDone();
    expect(tid("smp-error")!.textContent).toBe("API partner onboarding is not set up in this organization.");
  });
});

describe("L3 · already set up", () => {
  it("⋯ opens it; Reset asks once, then posts and says what it put back; Open opens it", async () => {
    const calls = stubFetch((c) => (c.method === "POST" && c.path === `/v1/samples/${GW}/reset`
      ? { body: { ok: true, project_id: "northgate-gateway", repo: "Imported", removed: ["staging/lumen-pay.yaml"], gateways: ["staging"], kept: ["runs"] } }
      : undefined));
    const go = vi.fn();
    await mountGallery(LIST({ [GW]: { existing: HAVE } }), { go });
    await click(tid(`smp-more-${GW}`));
    expect(tid("smp-exists")!.textContent).toContain("You already have this sample");
    expect(tid("smp-exists")!.textContent).toContain("Northgate Gateway · 2 runs");
    await click(tid("smp-reset"));
    expect(posted(calls, `/v1/samples/${GW}/reset`)).toHaveLength(0);
    expect(tid("smp-reset-ask")).not.toBeNull();
    await click(tid("smp-reset"));
    expect(posted(calls, `/v1/samples/${GW}/reset`)).toHaveLength(1);
    expect(tid("smp-note")!.textContent).toContain("1 deployed file removed");
    await click(tid("smp-open"));
    expect(params(go.mock.calls[0][0]).get("project_id")).toBe("northgate-gateway");
  });

  it("a refused reset says why", async () => {
    stubFetch((c) => (c.method === "POST" ? { status: 403, body: { error: "forbidden", message: "Reset needs repository:manage." } } : undefined));
    await mountGallery(LIST({ [GW]: { existing: HAVE } }), { initialKey: GW });
    await click(tid("smp-reset"));
    await click(tid("smp-reset"));
    expect(tid("smp-error")!.textContent).toBe("Reset needs repository:manage.");
  });
});

describe("M · a banking sample", () => {
  it("has no repo or gateway rows, posts no gateway, and Done opens Knowledge › Documents", async () => {
    const amlJob = { ...job({}), sample_key: "aml", project_id: "aml-investigation", project_name: "AML investigation", state: "done" as const,
                     rows: items()[3].rows.map((r) => ({ ...r, state: "done" as const, line: "ok", error: "", fixes: [] })) };
    const calls = stubFetch((c) => {
      if (c.method === "POST" && c.path === "/v1/samples/aml/setup") return { body: amlJob };
      if (c.path === "/v1/samples/aml/try") return { body: { ...tryView(), sample_key: "aml", kind: "data", project_id: "aml-investigation", project_name: "AML investigation", files: [] } };
      return undefined;
    });
    const go = vi.fn();
    await mountGallery(LIST(), { go });
    await click(tid("smp-setup-aml"));
    expect(tid("smp-confirm")!.getAttribute("data-kind")).toBe("data");
    expect(tid("smp-confirm-gateway")).toBeNull();
    expect(tid("smp-confirm-repo")).toBeNull();
    expect(tid("smp-gw-standin")).toBeNull();
    await click(tid("smp-setup-go"));
    expect(posted(calls, "/v1/samples/aml/setup")[0].body).not.toHaveProperty("gateway");
    await wait(20);
    expect(tid("smp-done-title")!.textContent).toBe("AML investigation is ready");
    await click(tid("smp-open-project"));
    const href = params(go.mock.calls[0][0]);
    expect([href.get("project_id"), href.get("area"), href.get("kg_tab")]).toEqual(["aml-investigation", "knowledge", "documents"]);
  });
});

describe("after a reload: the server is the record", () => {
  it("a setup still running opens on its rows, the same after a remount", async () => {
    const mid = job({ project: "done", repo: "done", workflow: "done", agents: "done", gateway: "running" });
    stubFetch((c) => (c.method === "GET" && c.path === `/v1/samples/${GW}/setup` ? { body: mid } : undefined));
    const list = LIST({ [GW]: { existing: HAVE, setup: { state: "running", done: 4, total: 7, job_id: "smp_1" } } });
    await mountGallery(list);
    expect(tid(`smp-progress-${GW}`)!.textContent).toContain("Setting up 4/7");
    await click(tid(`smp-progress-${GW}`));
    expect(tid("smp-count")!.textContent).toBe("4 of 7");
    unmount();
    stubFetch((c) => (c.method === "GET" && c.path === `/v1/samples/${GW}/setup` ? { body: mid } : undefined));
    await mountGallery(list, { initialKey: GW });
    expect(tid("smp-count")!.textContent).toBe("4 of 7");
    expect(tid("smp-row-gateway")!.getAttribute("data-state")).toBe("running");
  });

  it("a sample set up before opens as set up, and its Try it reads the server", async () => {
    stubFetch((c) => (c.path.endsWith("/try") ? { body: tryView() } : undefined));
    await mountGallery(LIST({ [GW]: { existing: HAVE, setup: { state: "done", done: 7, total: 7, job_id: null } } }), { initialKey: GW });
    expect(tid("smp-exists")).not.toBeNull();
    await click(tid("smp-to-try"));
    expect(tid("smp-done-title")!.textContent).toBe("Northgate Gateway is ready");
  });
});

describe("G · the entry points", () => {
  const menu = () => <ProjectMenu projects={[{ id: "p1", name: "Acme Shop" }]} activeId="p1" homeId="p1" />;

  it("Add a project › Try a sample opens the gallery; More ways › Presets lists the banking samples as gallery cards", async () => {
    window.history.replaceState(null, "", "/?org=org_1&new_project=idea");
    const listed = stubFetch((c) => (c.path === "/v1/samples" ? { body: LIST() } : undefined));
    await mountAs(menu());
    // The org's "BOSS samples" switch is read through the project open now.
    expect(listed.find((c) => c.path === "/v1/samples")!.search).toBe("?project_id=p1");
    await click(tid("ap-more-ways"));
    await click(tid("ap-way-presets"));
    expect(tid("ap-preset-sample-aml")).not.toBeNull();
    expect(tid(`ap-preset-sample-${GW}`)).not.toBeNull();
    expect(tid("ap-preset-aml")).toBeNull();
    // A sample on the way is never offered to set up; a name is never cut (re-walk N-11): the
    // whole name is the tooltip's first words, and the menu wraps it (add-project.css).
    expect(tid("ap-preset-sample-regulatory")).toBeNull();
    expect(tid(`ap-preset-sample-${GW}`)!.getAttribute("title")).toMatch(/^API partner onboarding · /);
    await click(tid("ap-preset-sample-aml"));
    expect(tid("smp-confirm")!.getAttribute("data-kind")).toBe("data");
    await click(tid("smp-to-gallery"));
    await click(tid("smp-back-add"));
    expect(tid("add-project")).not.toBeNull();
    await click(tid("ap-sample"));
    expect(tid("smp-gallery")).not.toBeNull();
  });

  it("parity 2026-12-08: with samples on, the Regulatory knowledge-graph preset stays (no sample covers it); AML and DQ are cards", async () => {
    const { presetsBesideGallery, KG_PRESETS, allPresets } = await import("../lib/start-project");
    const keys = new Set(LIST().items.map((i) => i.key));
    expect(presetsBesideGallery(KG_PRESETS, keys).map((p) => p.key)).toEqual(["regulatory"]);
    expect(presetsBesideGallery(KG_PRESETS, null).map((p) => p.key)).toEqual(["aml", "regulatory", "dq"]);
    expect(presetsBesideGallery(allPresets(), keys).filter((p) => p.kind === "app").length).toBe(allPresets().filter((p) => p.kind === "app").length);
    window.history.replaceState(null, "", "/?org=org_1&new_project=idea");
    const calls = stubFetch((c) => (c.path === "/v1/samples" ? { body: LIST() }
      : c.method === "POST" ? { body: { id: "regulatory-change", name: "Regulatory change", slug: "regulatory-change" } } : undefined));
    await mountAs(menu());
    await click(tid("ap-more-ways"));
    await click(tid("ap-way-presets"));
    expect(tid("ap-preset-aml")).toBeNull();
    expect(tid("ap-preset-dq")).toBeNull();
    const reg = tid("ap-preset-regulatory")!;
    expect(reg.getAttribute("data-permission")).toBe("project:create");
    await click(reg);
    const made = calls.filter((c) => c.method === "POST");
    expect(JSON.stringify(made.map((c) => c.body))).toContain("Regulatory change");
    expect(JSON.stringify(made.map((c) => c.body))).toContain("knowledge_graph");
  });

  it("parity 2026-12-08: the gallery's Regulatory card (coming soon) starts the preset, held without project:create", async () => {
    window.history.replaceState(null, "", "/?org=org_1&new_project=sample");
    const calls = stubFetch((c) => (c.path === "/v1/samples" ? { body: LIST() }
      : c.method === "POST" ? { body: { id: "regulatory-change", name: "Regulatory change", slug: "regulatory-change" } } : undefined));
    await mountAs(menu());
    await settle();
    const btn = tid("smp-soon-preset-regulatory")!;
    expect(tid("smp-soon-regulatory")!.textContent).toContain("Coming soon");
    expect(btn.querySelector("svg")).not.toBeNull();
    expect(btn.title).toContain("knowledge-graph project");
    await click(btn);
    expect(JSON.stringify(calls.filter((c) => c.method === "POST").map((c) => c.body))).toContain("Regulatory change");
    unmount();
    window.history.replaceState(null, "", "/?org=org_1&new_project=sample");
    const none = stubFetch((c) => (c.path === "/v1/samples" ? { body: LIST() } : undefined));
    await mountAs(menu(), "viewer");
    await settle();
    expect(tid("smp-soon-preset-regulatory")!.getAttribute("aria-disabled")).toBe("true");
    await click(tid("smp-soon-preset-regulatory"));
    expect(none.filter((c) => c.method === "POST")).toEqual([]);
  });

  it("parity 2026-12-08: a Library card's door (openSampleSetup) opens THAT sample's confirm wherever you are", async () => {
    const { openSampleSetup } = await import("../lib/samples");
    window.history.replaceState(null, "", "/?org=org_1&project_id=p1&area=delivery_workflows&tab=library");
    stubFetch((c) => (c.path === "/v1/samples" ? { body: LIST() } : undefined));
    await mountAs(menu());
    expect(tid("smp-confirm")).toBeNull();
    await act(async () => { openSampleSetup(GW); });
    await settle();
    expect(tid("smp-confirm")).not.toBeNull();
    expect(tid("smp-confirm")!.getAttribute("data-kind")).toBe("gateway");
  });

  it("/?new_project=sample opens the gallery with Hello world pre-selected", async () => {
    window.history.replaceState(null, "", "/?org=org_1&new_project=sample");
    stubFetch((c) => (c.path === "/v1/samples" ? { body: LIST() } : undefined));
    await mountAs(menu());
    await settle();
    expect(tid("smp-card-hello-world")!.getAttribute("aria-selected")).toBe("true");
  });

  it("a deep link names a sample: its confirm opens directly", async () => {
    window.history.replaceState(null, "", `/?org=org_1${sampleHref(GW).slice(1).replace(/^\?/, "&")}`);
    stubFetch((c) => (c.path === "/v1/samples" ? { body: LIST() } : undefined));
    await mountAs(menu());
    await settle();
    expect(tid("smp-confirm")!.getAttribute("data-kind")).toBe("gateway");
    await click(tid("smp-close"));
    expect(new URL(window.location.href).searchParams.has("sample")).toBe(false);
  });

  it("with BOSS samples off, Try a sample is the one-press Hello world and the banking presets stay", async () => {
    window.history.replaceState(null, "", "/?org=org_1&new_project=sample");
    const calls = stubFetch((c) => {
      if (c.path === "/v1/samples") return { body: LIST({}, false) };
      if (c.method === "POST" && c.path === "/v1/projects") return { status: 201, body: { id: "hello-world", name: "Hello World" } };
      if (c.method === "POST" && c.path === "/v1/templates/hello-world/apply") return { status: 201, body: { workflow_run_id: "wfr_1" } };
      return undefined;
    });
    await mountAs(menu());
    expect(tid("smp-gallery")).toBeNull();
    expect(tid("ap-sample")!.hasAttribute("data-lit")).toBe(true);
    await click(tid("ap-sample"));
    expect(posted(calls, "/v1/projects")[0].body).toEqual({ name: "Hello World", sample_key: "hello-world" });
  });

  it("the Start sheet: Try a sample says what it holds and opens the gallery; its header link too", async () => {
    stubFetch((c) => (c.path === "/v1/samples" ? { body: LIST() } : undefined));
    const onStep = vi.fn();
    await mountAs(<StartProjectSheet step="choose" onStep={onStep} onClose={() => {}} projectId="p1" homeId="p1" />);
    expect(tid("start-sample")!.querySelector(".spj-line")!.textContent).toBe("An app, an API gateway, or banking data. BOSS sets it up; you try it.");
    expect(tid("start-sample")!.querySelector(".spj-cta")!.textContent).toBe("Pick a sample");
    expect(tid("preset-aml")).toBeNull();
    expect(tid("preset-sample-aml")).not.toBeNull();
    await click(tid("start-sample"));
    expect(tid("smp-gallery")).not.toBeNull();
    expect(onStep).not.toHaveBeenCalled();
    await click(tid("smp-back-add"));
    await click(tid("start-tab-sample"));
    expect(tid("smp-gallery")).not.toBeNull();
  });
});

describe("re-walk N-11 · Presets never cut a sample's name", () => {
  it("the presets menu stacks name over detail and lets both wrap", async () => {
    const { readFileSync } = await import("node:fs");
    const { join } = await import("node:path");
    const css = readFileSync(join(__dirname, "..", "app", "start-project", "add-project.css"), "utf8");
    expect(css).toMatch(/\.npx-presets \.npx-opt \{[^}]*flex-direction: column/);
    expect(css).toMatch(/\.npx-presets \.npx-opt b, \.npx-presets \.npx-opt small \{[^}]*white-space: normal/);
  });
});
