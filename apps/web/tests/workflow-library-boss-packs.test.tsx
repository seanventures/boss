// @vitest-environment happy-dom
/**
 * BOSS workflows in the Library (sample setup wireframes A–F, BOSSAPP-1589/1590), mounted and
 * pressed against a fake console route — every press goes through lib/workflow-api.ts to the
 * same `/api/delivery-workflows` actions the console sends, and the test reads what was sent.
 *
 *   A  an empty project: the full grid, every BOSS pack, filters, locked cards say what they need;
 *   B  a project with its own: one "From BOSS" strip (not-added only), See all, Hide (kept);
 *   C  Add opens the confirm from the real preview (dry_run), one button installs;
 *   D  a locked pack loads its sample and adds (with_samples), or adds Waiting (connectors);
 *   E  the toast says what landed; Undo sends exactly what that Add created; Added → Start;
 *   F  a failed install after the sample loaded says so, and Retry resumes without the sample;
 *      a name clash is Keep both (default) or Replace mine; no workflow:install → Add locked;
 *   G11 the org switch off: nothing shows.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const gate = { allowed: true, reason: "", needsStepUp: false };
/** Permissions the person lacks (each useCan answers for its own). */
const denied = new Set<string>();
vi.mock("../components/identity/identity-provider", () => ({
  useCan: (permission: string) => denied.has(permission)
    ? { allowed: false, reason: `Needs ${permission}`, needsStepUp: false }
    : permission === "workflow:install" ? gate : { allowed: true, reason: "", needsStepUp: false },
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const { BossPacks, orderPacks, lockLine, addedLine } = await import("../app/workflows/library-boss-packs");

type Obj = Record<string, unknown>;

const pack = (over: Obj): Obj => ({
  source: "boss", publisher: "BOSS", version: "1.0", updated_at: null, installed: false,
  installed_version: null, update_available: null, waiting: [], published_here: false,
  needs: [], agents: [], tags: [], samples: [], rules: null, state: "ready", kind: "pack", fit_score: 0,
  ...over,
});

let PACKS: Obj[] = [];
const fresh = () => [
  pack({ id: "api-gateway-onboarding", name: "API partner onboarding", icon: "plugs-connected",
         summary: "A partner's gateway config: check, fix, review.", tags: ["gateway"], fit_score: 2,
         rules: { pack: "api_gateway_onboarding", name: "Northgate onboarding rules", count: 20, schema: true,
                  rulebook: "x", includes: ["rules", "schema", "validator", "autofixer"] },
         workflows: [{ key: "api_gateway_onboarding", name: "API gateway onboarding", description: "",
                       steps: ["Fix", "Merge"], step_count: 9 }] }),
  pack({ id: "sre-helpdesk", name: "SRE / Helpdesk", icon: "heartbeat", summary: "Answer an alert.",
         tags: ["sre"], workflows: [{ key: "incident_response", name: "Incident Response", description: "", steps: [] }] }),
  pack({ id: "banking-aml", name: "AML alert investigation", icon: "detective", summary: "Investigate an alert.",
         tags: ["banking"], state: "needs", kind: "standards",
         samples: [{ key: "aml", label: "AML sample", detail: "Alerts and three stand-in connectors." }],
         needs: [{ key: "ontology:banking-aml", label: "Knowledge kinds", ok: true, note: "added" },
                 { key: "mcp:kyc", label: "Connector kyc", ok: false, note: "not set up",
                   fix: { kind: "sample", keys: ["aml"] } }],
         workflows: [{ key: "aml_alert_investigation", name: "AML Alert Investigation", description: "", steps: [] }] }),
  pack({ id: "everyday-team-workflows", name: "Everyday team workflows", icon: "list-checks",
         summary: "Release notes and 12 more.", tags: ["everyday"], state: "added", installed: true,
         workflows: [{ key: "release_notes", name: "Release notes", description: "", steps: [] },
                     { key: "sales_signal", name: "Sales signal", description: "", steps: [] }] }),
];

const PREVIEW = (packId: string, over: Obj = {}) => ({
  pack_id: packId, name: packId === "banking-aml" ? "AML alert investigation" : "SRE / Helpdesk",
  version: "1.0", state: packId === "banking-aml" ? "needs" : "ready", dry_run: true,
  adds: { workflows: [{ key: packId === "banking-aml" ? "aml_alert_investigation" : "incident_response",
                        name: "The workflow", new: true, standard: false,
                        steps: [{ title: "Investigate", person: false }, { title: "Decide", person: true }] }],
          agents: [{ key: "sre", name: "SRE", new: false }, { key: "aml_analyst", name: "AML Analyst", new: true }],
          skills: [{ id: "model.generate_text", new: true, owner: ownerSkills }], rules: null,
          ontology_packs: [] },
  needs: [], samples: packId === "banking-aml" ? [{ key: "aml", label: "AML sample", detail: "Alerts." }] : [],
  clash: [], ...over,
});

let writes: Obj[] = [];
let samplesOn = true;
let clash = false;
let failInstallAfterSample = false;
let ownerSkills = false;
let clashReplaceable = true;

function fakeFetch(input: unknown, init?: RequestInit): Promise<Response> {
  const url = new URL(String(input), "http://console.test");
  const method = (init?.method ?? "GET").toUpperCase();
  if (method === "GET") {
    if (url.searchParams.get("view") === "marketplace") {
      return Promise.resolve(Response.json({ items: PACKS, projects: [{ id: "p1", name: "P1" }],
                                             boss_samples: samplesOn }));
    }
    return Promise.resolve(Response.json({}));
  }
  const body = init?.body ? JSON.parse(String(init.body)) as Obj : {};
  writes.push(body);
  if (body.action === "market_install" && body.dry_run) {
    return Promise.resolve(Response.json(PREVIEW(String(body.pack_id), clash ? {
      clash: [{ key: "incident_response", name: "Our incidents", definition_id: "d9",
                replaceable: clashReplaceable }] } : {})));
  }
  if (body.action === "market_install") {
    if (failInstallAfterSample && body.with_samples) {
      failInstallAfterSample = false;
      return Promise.resolve(Response.json({ error: "AML sample loaded · install failed: no publish lock",
                                             step: "install", samples_loaded: ["aml"] }, { status: 409 }));
    }
    const key = body.pack_id === "banking-aml" ? "aml_alert_investigation" : "incident_response";
    // The install changed the project: the next list says Added (state persists after reload).
    PACKS = PACKS.map((p) => p.id === body.pack_id ? { ...p, state: body.pack_id === "banking-aml"
      && !body.with_samples ? "waiting" : "added", installed: true } : p);
    return Promise.resolve(Response.json({
      pack_id: body.pack_id, name: "Added pack", version: "1.0",
      state: body.pack_id === "banking-aml" && !body.with_samples ? "waiting" : "added",
      installed: [{ key, definition_id: "d1",
                    waiting: body.pack_id === "banking-aml" && !body.with_samples ? "needs the kyc connector(s)" : null }],
      created: { definitions: ["d1"], ontology_packs: [], roles: ["aml_analyst"],
                 replaced: body.on_clash === "replace" ? [{ definition_id: "d9", key: "incident_response" }] : [] },
      add_id: "padd_1", owner_needs: ownerSkills ? ["model.generate_text"] : [],
      samples: body.with_samples ? [{ sample: "aml", label: "AML sample" }] : [],
    }));
  }
  if (body.action === "market_uninstall") {
    PACKS = PACKS.map((p) => p.id === body.pack_id ? { ...p, state: "ready", installed: false } : p);
    return Promise.resolve(Response.json({ pack_id: body.pack_id, removed: [] }));
  }
  return Promise.resolve(Response.json({ ok: true }));
}

const props = (over: Obj = {}) => ({
  projectId: "p1", hasOwn: false, examples: {}, onStart: vi.fn(), onOpen: vi.fn(),
  onLibraryChanged: vi.fn(), ...over,
});

let root: Root | null = null;
let host: HTMLElement | null = null;
let p = props();

beforeEach(() => {
  PACKS = fresh();
  writes = [];
  samplesOn = true;
  clash = false;
  failInstallAfterSample = false;
  ownerSkills = false;
  clashReplaceable = true;
  denied.clear();
  gate.allowed = true;
  gate.reason = "";
  window.localStorage.clear();
  window.sessionStorage.clear();   // See all / the filter are kept per tab (lib/kept-view-state)
  vi.stubGlobal("fetch", vi.fn(fakeFetch));
  p = props();
});

afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  root = null; host = null;
  vi.unstubAllGlobals();
});

async function settle() {
  for (let i = 0; i < 12; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}

async function mount(over: Obj = {}) {
  p = props(over);
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(<BossPacks {...(p as Parameters<typeof BossPacks>[0])} />));
  await settle();
}

async function remount() {
  act(() => root?.unmount());
  host?.remove();
  await mount(p);
}

const $ = (sel: string) => document.querySelector<HTMLElement>(sel);
const $$ = (sel: string) => [...document.querySelectorAll<HTMLElement>(sel)];
const click = async (el: HTMLElement | null) => {
  expect(el).not.toBeNull();
  await act(async () => { el!.click(); });
  await settle();
};
const installs = () => writes.filter((w) => w.action === "market_install" && !w.dry_run);

describe("A · an empty project: every BOSS pack fills the page", () => {
  it("draws the grid, best fit first, with filters and each card's state", async () => {
    await mount();
    expect($('[data-testid="wf-boss-packs"]')?.dataset.mode).toBe("grid");
    const ids = $$('[data-testid="wf-boss-grid"] > article').map((c) => c.dataset.testid);
    expect(ids[0]).toBe("wf-boss-card-api-gateway-onboarding");
    expect(ids).toHaveLength(4);
    expect($('[data-testid="wf-boss-facts-api-gateway-onboarding"]')?.textContent).toContain("20 rules");
    expect($('[data-testid="wf-boss-need-banking-aml"]')?.textContent).toBe(" Needs the AML sample");
    expect($('[data-testid="wf-boss-add-banking-aml"]')?.textContent).toContain("Load AML sample & add");
    expect($('[data-testid="wf-boss-added-everyday-team-workflows"]')).not.toBeNull();
    await click($('[data-testid="wf-boss-tag-banking"]'));
    expect($$('[data-testid="wf-boss-grid"] > article').map((c) => c.dataset.testid))
      .toEqual(["wf-boss-card-banking-aml"]);
  });

  it("shows nothing when the org's BOSS samples switch is off", async () => {
    samplesOn = false;
    const onEnabled = vi.fn();
    await mount({ onEnabled });
    expect($('[data-testid="wf-boss-packs"]')).toBeNull();
    // The Library is told, and opens its Standards (nothing else fills an empty page).
    expect(onEnabled).toHaveBeenCalledWith(false);
  });
});

describe("B · a project with its own: one strip", () => {
  it("lists only what is left to add, See all opens the grid, Hide stays hidden after reload", async () => {
    await mount({ hasOwn: true });
    expect($('[data-testid="wf-boss-strip-head"]')?.textContent).toContain("From BOSS · 3 to add");
    expect($('[data-testid="wf-boss-card-everyday-team-workflows"]')).toBeNull();
    await click($('[data-testid="wf-boss-see-all"]'));
    expect($('[data-testid="wf-boss-packs"]')?.dataset.mode).toBe("grid");
    await click($('[data-testid="wf-boss-less"]'));
    await click($('[data-testid="wf-boss-strip-menu"]'));
    await click($('[data-testid="wf-boss-hide"]'));
    expect($('[data-testid="wf-boss-show"]')).not.toBeNull();
    await remount();
    expect($('[data-testid="wf-boss-show"]')).not.toBeNull();
    await click($('[data-testid="wf-boss-show"]'));
    expect($('[data-testid="wf-boss-strip"]')).not.toBeNull();
  });
});

describe("UI re-walk 2 M-8 · See all survives the start form", () => {
  it("Start opens the form in place of the Library; closing it brings See all back open, on the same filter", async () => {
    await mount({ hasOwn: true });
    await click($('[data-testid="wf-boss-see-all"]'));
    expect($('[data-testid="wf-boss-packs"]')?.dataset.mode).toBe("grid");
    const tag = $$('[data-testid^="wf-boss-tag-"]').find((b) => b.dataset.testid !== "wf-boss-tag-all");
    if (tag) await click(tag);
    // The start form unmounts the Library; closing it mounts it again.
    await remount();
    expect($('[data-testid="wf-boss-packs"]')?.dataset.mode).toBe("grid");
    if (tag) expect($(`[data-testid="${tag.dataset.testid}"]`)?.getAttribute("aria-pressed")).toBe("true");
    // Less is kept too, and per project.
    await click($('[data-testid="wf-boss-less"]'));
    await remount();
    expect($('[data-testid="wf-boss-packs"]')?.dataset.mode).toBe("strip");
  });

  it("the card actions have their own row, never over the card's name", () => {
    const css = readFileSync(join(__dirname, "..", "app/workflows/library.css"), "utf8");
    const rule = css.match(/\.wf-card-actions\s*\{([^}]*)\}/)![1];
    expect(rule).not.toMatch(/position:\s*absolute/);
    expect(rule).not.toMatch(/\btop:/);
  });
});

describe("C · Add: the confirm from the real preview, one button", () => {
  it("reads the dry run, shows workflow steps (person steps marked), agents NEW/HAVE, skills; Add installs", async () => {
    await mount();
    await click($('[data-testid="wf-boss-add-sre-helpdesk"]'));
    expect(writes[0]).toMatchObject({ action: "market_install", pack_id: "sre-helpdesk", dry_run: true });
    expect(installs()).toHaveLength(0);
    const adds = $('[data-testid="wf-boss-adds"]')!;
    expect(adds.textContent).toContain("Investigate");
    expect(adds.querySelector('[data-person="true"]')?.textContent).toBe("Decide");
    expect(adds.textContent).toContain("NEW 1 · HAVE 1");
    expect(adds.textContent).toContain("model.generate_text");
    await click($('[data-testid="wf-boss-add-go"]'));
    expect(installs()[0]).toEqual({ action: "market_install", project_id: "p1", pack_id: "sre-helpdesk" });
    expect($('[data-testid="wf-boss-dialog"]')).toBeNull();
    expect($('[data-testid="wf-boss-toast"]')?.textContent).toContain("Added Added pack · 1 workflow · 1 agent · 1 skill");
    // The list was read again: the card is Added now, and stays so on a fresh mount.
    expect($('[data-testid="wf-boss-added-sre-helpdesk"]')).not.toBeNull();
    expect(p.onLibraryChanged).toHaveBeenCalled();
    await remount();
    expect($('[data-testid="wf-boss-added-sre-helpdesk"]')).not.toBeNull();
    await click($('[data-testid="wf-boss-start-sre-helpdesk"]'));
    expect(p.onStart).toHaveBeenCalledWith("incident_response");
  });
});

describe("D · a locked pack", () => {
  it("Load sample and add sends with_samples, and the toast says the sample loaded", async () => {
    await mount();
    await click($('[data-testid="wf-boss-add-banking-aml"]'));
    expect(($('[data-testid="wf-boss-choice-sample"]') as HTMLInputElement).checked).toBe(true);
    expect($('[data-testid="wf-boss-add-go"]')?.textContent).toContain("Load sample and add");
    await click($('[data-testid="wf-boss-add-go"]'));
    expect(installs()[0]).toMatchObject({ pack_id: "banking-aml", with_samples: ["aml"] });
    expect($('[data-testid="wf-boss-toast"]')?.textContent).toContain("AML sample loaded");
  });

  it("Use my connectors adds it as Waiting, and the card lists the connectors to go", async () => {
    await mount();
    await click($('[data-testid="wf-boss-add-banking-aml"]'));
    await click($('[data-testid="wf-boss-choice-connectors"]'));
    expect($('[data-testid="wf-boss-add-go"]')?.textContent).toContain("Add as Waiting");
    await click($('[data-testid="wf-boss-add-go"]'));
    expect(installs()[0].with_samples).toBeUndefined();
    expect($('[data-testid="wf-boss-waiting-banking-aml"]')).not.toBeNull();
    expect($('[data-testid="wf-boss-togo-banking-aml"]')?.textContent).toContain("1 connector to go · kyc");
  });
});

describe("E · Undo", () => {
  it("sends exactly what that Add created, and the card is back to Add", async () => {
    await mount();
    await click($('[data-testid="wf-boss-add-sre-helpdesk"]'));
    await click($('[data-testid="wf-boss-add-go"]'));
    await click($('[data-testid="wf-boss-toast-undo"]'));
    const undo = writes.find((w) => w.action === "market_uninstall")!;
    // Only the id the server recorded the Add under: never a list of ids to remove.
    expect(undo).toEqual({ action: "market_uninstall", project_id: "p1", pack_id: "sre-helpdesk",
                           add_id: "padd_1" });
    expect($('[data-testid="wf-boss-toast"]')).toBeNull();
    expect($('[data-testid="wf-boss-add-sre-helpdesk"]')).not.toBeNull();
  });

  it("Remove from project on an Added pack uninstalls it after asking", async () => {
    await mount();
    await click($('[data-testid="wf-boss-menu-everyday-team-workflows"]'));
    await click($('[data-testid="wf-boss-remove-everyday-team-workflows"]'));
    expect(writes.filter((w) => w.action === "market_uninstall")).toHaveLength(0);
    await click($('[data-testid="wf-boss-remove-go-everyday-team-workflows"]'));
    expect(writes.find((w) => w.action === "market_uninstall"))
      .toEqual({ action: "market_uninstall", project_id: "p1", pack_id: "everyday-team-workflows" });
  });
});

describe("F · errors and limits", () => {
  it("a failed install after the sample loaded keeps the dialog, says so, and Retry resumes without the sample", async () => {
    failInstallAfterSample = true;
    await mount();
    await click($('[data-testid="wf-boss-add-banking-aml"]'));
    await click($('[data-testid="wf-boss-add-go"]'));
    expect($('[data-testid="wf-boss-add-error"]')?.textContent).toContain("install failed");
    expect($('[data-testid="wf-boss-add-go"]')?.textContent).toContain("Retry install");
    await click($('[data-testid="wf-boss-add-go"]'));
    expect(installs()).toHaveLength(2);
    expect(installs()[1].with_samples).toBeUndefined();
    expect($('[data-testid="wf-boss-toast"]')?.textContent).toContain("AML sample loaded");
  });

  it("a name clash defaults to Keep both and can Replace mine", async () => {
    clash = true;
    await mount();
    await click($('[data-testid="wf-boss-add-sre-helpdesk"]'));
    expect(($('[data-testid="wf-boss-clash-keep"]') as HTMLInputElement).checked).toBe(true);
    await click($('[data-testid="wf-boss-clash-replace"]'));
    await click($('[data-testid="wf-boss-add-go"]'));
    expect(installs()[0].on_clash).toBe("replace");
  });

  it("Replace mine is locked without workflow:delete, and says so", async () => {
    clash = true;
    denied.add("workflow:delete");
    await mount();
    await click($('[data-testid="wf-boss-add-sre-helpdesk"]'));
    expect(($('[data-testid="wf-boss-clash-replace"]') as HTMLInputElement).disabled).toBe(true);
    await click($('[data-testid="wf-boss-add-go"]'));
    expect(installs()[0].on_clash).toBe("keep_both");
  });

  it("without knowledge:manage the sample is locked and Use my connectors is the default", async () => {
    denied.add("knowledge:manage");
    await mount();
    await click($('[data-testid="wf-boss-add-banking-aml"]'));
    expect(($('[data-testid="wf-boss-choice-sample"]') as HTMLInputElement).disabled).toBe(true);
    expect(($('[data-testid="wf-boss-choice-connectors"]') as HTMLInputElement).checked).toBe(true);
    await click($('[data-testid="wf-boss-add-go"]'));
    expect(installs()[0].with_samples).toBeUndefined();
  });

  it("a skill only an Owner may turn on is marked, and the toast says what waits for an Owner", async () => {
    ownerSkills = true;
    await mount();
    await click($('[data-testid="wf-boss-add-sre-helpdesk"]'));
    expect($('[data-owner="true"]')?.textContent).toContain("needs an Owner");
    expect($('[data-testid="wf-boss-owner-note"]')).not.toBeNull();
    await click($('[data-testid="wf-boss-add-go"]'));
    expect($('[data-testid="wf-boss-toast"]')?.textContent).toContain("1 skill wait for an Owner");
    expect($('[data-testid="wf-boss-toast-undo"]')?.title).toContain("skills turned on, steps and sample data stay");
  });

  it("without workflow:install the cards show and Add is locked with who can add", async () => {
    gate.allowed = false;
    gate.reason = "Needs workflow:install · owners and admins can add";
    await mount();
    const add = $('[data-testid="wf-boss-add-sre-helpdesk"]') as HTMLButtonElement;
    expect(add.disabled).toBe(true);
    expect(add.title).toContain("owners and admins");
    expect($('[data-testid="wf-boss-viewonly"]')).not.toBeNull();
  });
});

describe("waiting on an Owner", () => {
  it("offers Finish adding, which opens the confirm", async () => {
    PACKS = PACKS.map((x) => x.id === "sre-helpdesk" ? { ...x, state: "waiting", installed: true,
      waiting: ["Needs an Owner to turn on: email.send_real_guarded"] } : x);
    await mount();
    await click($('[data-testid="wf-boss-finish-sre-helpdesk"]'));
    expect($('[data-testid="wf-boss-dialog"]')).not.toBeNull();
  });
});

describe("waiting on an Owner, without Owner rights", () => {
  it("Finish adding is locked and says who can finish it", async () => {
    denied.add("skill:manage");
    PACKS = PACKS.map((x) => x.id === "sre-helpdesk" ? { ...x, state: "waiting", installed: true,
      waiting: ["Needs an Owner to turn on: email.send_real_guarded"] } : x);
    await mount();
    const finish = $('[data-testid="wf-boss-finish-sre-helpdesk"]') as HTMLButtonElement;
    expect(finish.disabled).toBe(true);
    expect(finish.title).toContain("an Owner or Admin can finish this");
  });
});

describe("a clash with a standard", () => {
  it("is Keep both only", async () => {
    clash = true;
    clashReplaceable = false;
    await mount();
    await click($('[data-testid="wf-boss-add-sre-helpdesk"]'));
    expect(($('[data-testid="wf-boss-clash-replace"]') as HTMLInputElement).disabled).toBe(true);
  });
});

describe("words", () => {
  it("orders by fit, then ready before locked; says the lock and the toast in few words", () => {
    const ordered = orderPacks(fresh() as never).map((x) => x.id);
    expect(ordered.slice(0, 2)).toEqual(["api-gateway-onboarding", "sre-helpdesk"]);
    expect(lockLine(fresh()[2] as never)).toBe("Needs the AML sample");
    expect(addedLine({ pack_id: "x", name: "AML", version: "1", state: "added", keys: ["a"],
                       created: { definitions: [], ontology_packs: [], roles: [] },
                       samples: ["AML sample"], waiting: [], add_id: "x", owner_needs: [] }, null))
      .toBe("Added AML · 1 workflow · AML sample loaded");
  });
});

describe("UI walk (merge wave) · Library gaps", () => {
  /** The Library as the console renders it: inside an area section (.panel-stack). */
  async function mountInPanel(over: Obj = {}) {
    p = props(over);
    const panel = document.createElement("section");
    panel.className = "panel-stack";
    host = panel;
    document.body.appendChild(panel);
    root = createRoot(panel);
    await act(async () => root!.render(<BossPacks {...(p as Parameters<typeof BossPacks>[0])} />));
    await settle();
  }

  it("L-1: the Add confirm and the Added toast mount on the body, outside the area panel", async () => {
    await mountInPanel();
    await click($('[data-testid="wf-boss-add-sre-helpdesk"]'));
    const dialog = $('[data-testid="wf-boss-dialog"]')!;
    expect(dialog.closest(".panel-stack")).toBeNull();
    expect(dialog.closest(".wf-modal-backdrop")?.parentElement).toBe(document.body);
    await click($('[data-testid="wf-boss-add-go"]'));
    const toast = $('[data-testid="wf-boss-toast"]')!;
    expect(toast.closest(".panel-stack")).toBeNull();
    expect(toast.parentElement?.className).toBe("wf-boss-toast-host");
    expect(toast.parentElement?.parentElement).toBe(document.body);
    // Undo still works from the body.
    await click($('[data-testid="wf-boss-toast-undo"]'));
    expect(writes.some((w) => w.action === "market_uninstall")).toBe(true);
  });

  it("L-6: the Added card's ⋯ menu floats under its button, with icons, and Remove works", async () => {
    await mountInPanel();
    await click($('[data-testid="wf-boss-menu-everyday-team-workflows"]'));
    const pop = $('[data-testid="wf-boss-pop-everyday-team-workflows"]')!;
    expect(pop.closest(".panel-stack")).toBeNull();
    expect(pop.className).toContain("wf-pop-float");
    expect(pop.getAttribute("role")).toBe("menu");
    const items = [...pop.querySelectorAll('[role="menuitem"]')];
    expect(items.length).toBe(2);
    for (const item of items) {
      expect(item.className).toContain("wf-btn");
      expect(item.querySelector("svg")).not.toBeNull();
    }
    await click($('[data-testid="wf-boss-remove-everyday-team-workflows"]'));
    expect($('[data-testid="wf-boss-pop-everyday-team-workflows"]')).toBeNull();
    await click($('[data-testid="wf-boss-remove-go-everyday-team-workflows"]'));
    expect(writes.filter((w) => w.action === "market_uninstall")).toHaveLength(1);
  });

  it("L-2: a pack whose server needs are unmet is locked, even if its state says ready, and its action opens Knowledge Graph", async () => {
    PACKS = [...fresh(), pack({
      id: "rulebook-extraction", name: "Rulebook extraction", icon: "file-text", kind: "standards",
      summary: "Turn a rulebook into rules.", state: "ready",
      needs: [{ key: "ontology:banking-dq", label: "Knowledge kinds", ok: true, note: null },
              { key: "knowledge:rulebook", label: "A rulebook in Knowledge Graph", ok: false,
                note: "not in Knowledge Graph", detail: "Load the sample rulebook in Knowledge Graph › Documents.",
                fix: { kind: "knowledge", area: "knowledge", tab: "documents", label: "Load sample", focus: "dq-rulebook" } }],
      workflows: [{ key: "rulebook_extraction", name: "Extract Rules", description: "", steps: [] }] })];
    await mount();
    const card = $('[data-testid="wf-boss-card-rulebook-extraction"]')!;
    expect(card.dataset.state).toBe("needs");
    expect($('[data-testid="wf-boss-need-rulebook-extraction"]')?.textContent).toContain("Needs a rulebook in Knowledge Graph");
    // No plain Add: the one action is the server's fix, a link to Knowledge Graph › Documents.
    expect($('[data-testid="wf-boss-add-rulebook-extraction"]')).toBeNull();
    const go = $('[data-testid="wf-boss-kg-rulebook-extraction"]') as HTMLAnchorElement;
    expect(go.textContent).toContain("Load sample");
    expect(go.querySelector("svg")).not.toBeNull();
    expect(go.title).toContain("Knowledge Graph");
    const href = new URL(go.getAttribute("href")!, "http://console.test");
    expect(href.searchParams.get("area")).toBe("knowledge");
    expect(href.searchParams.get("kg_tab")).toBe("documents");
    // RE-WALK N-2: it lands ON the rulebook's Load button (kg_focus), not at the page's top.
    expect(href.searchParams.get("kg_focus")).toBe("dq-rulebook");
    // Once the graph holds it, the server says ok and the card is a plain Add again.
    PACKS = PACKS.map((x) => x.id === "rulebook-extraction"
      ? { ...x, needs: [{ key: "knowledge:rulebook", label: "A rulebook in Knowledge Graph", ok: true, note: null }] } : x);
    await remount();
    expect($('[data-testid="wf-boss-card-rulebook-extraction"]')?.dataset.state).toBe("ready");
    expect($('[data-testid="wf-boss-add-rulebook-extraction"]')).not.toBeNull();
  });

  it("review #488: a connector-only need never locks a ready card on the client, and the lock line names the connector", async () => {
    PACKS = [...fresh(), pack({
      id: "conn-ready", name: "Connector pack", summary: "Calls kyc.", state: "ready",
      needs: [{ key: "mcp:kyc", label: "Connector kyc", ok: false, note: "not set up",
                fix: { kind: "connector", name: "kyc" } }],
      workflows: [{ key: "conn_wf", name: "Conn", description: "", steps: [] }] }),
    pack({
      id: "conn-locked", name: "Connector locked", summary: "Calls kyc.", state: "needs",
      needs: [{ key: "mcp:kyc", label: "Connector kyc", ok: false, note: "not set up",
                fix: { kind: "connector", name: "kyc" } }],
      workflows: [{ key: "conn_wf2", name: "Conn 2", description: "", steps: [] }] })];
    await mount();
    expect($('[data-testid="wf-boss-card-conn-ready"]')?.dataset.state).toBe("ready");
    const add = $('[data-testid="wf-boss-add-conn-ready"]')!;
    expect(add.textContent).toBe(" Add");
    expect(add.textContent).not.toContain("sample");
    expect($('[data-testid="wf-boss-need-conn-locked"]')?.textContent).toBe(" Needs kyc");
    expect(lockLine(PACKS.find((x) => x.id === "conn-locked") as never)).toBe("Needs kyc");
  });

  it("review #488: the Knowledge Graph action is an in-console AreaLink that keeps the project", async () => {
    window.history.replaceState(null, "", "/?org=o1&project_id=p9&area=delivery_workflows");
    PACKS = [...fresh(), pack({
      id: "banking-regulatory", name: "Regulatory compliance", kind: "standards", state: "needs",
      summary: "Trace a regulation.",
      needs: [{ key: "knowledge:regulation", label: "A regulation in Knowledge Graph", ok: false,
                note: "not in Knowledge Graph", detail: "Add a regulation in Knowledge Graph › Documents.",
                fix: { kind: "knowledge", area: "knowledge", tab: "documents", label: "Add a regulation" } }],
      workflows: [{ key: "banking_regulatory_compliance", name: "Reg", description: "", steps: [] }] })];
    await mount();
    const go = $('[data-testid="wf-boss-kg-banking-regulatory"]') as HTMLAnchorElement;
    const href = new URLSearchParams(go.getAttribute("href")!.split("?")[1]);
    expect(Object.fromEntries(href)).toEqual({ area: "knowledge", project_id: "p9", kg_tab: "documents" });
    // ConsoleShell's capture-phase link handler reveals it in place; the link never races it
    // with a bare boss:navigate (which would drop kg_tab).
    const navs: unknown[] = [];
    const onNav = (e: Event) => navs.push((e as CustomEvent).detail);
    const shell = (e: MouseEvent) => e.preventDefault();
    window.addEventListener("boss:navigate", onNav);
    document.addEventListener("click", shell, true);
    try {
      await act(async () => { go.click(); });
    } finally {
      document.removeEventListener("click", shell, true);
      window.removeEventListener("boss:navigate", onNav);
      window.history.replaceState(null, "", "/");
    }
    expect(navs).toEqual([]);
  });

  it("review #488: a portalled ⋯ menu is reachable by keyboard and gives focus back", async () => {
    await mountInPanel();
    const trigger = $('[data-testid="wf-boss-menu-everyday-team-workflows"]')!;
    trigger.focus();
    await click(trigger);
    const pop = $('[data-testid="wf-boss-pop-everyday-team-workflows"]')!;
    const items = [...pop.querySelectorAll<HTMLElement>('[role="menuitem"]')];
    expect(document.activeElement).toBe(items[0]);
    await act(async () => { pop.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true })); });
    expect(document.activeElement).toBe(items[1]);
    await act(async () => { pop.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true })); });
    expect(document.activeElement).toBe(items[0]);
    await act(async () => { pop.dispatchEvent(new KeyboardEvent("keydown", { key: "End", bubbles: true })); });
    expect(document.activeElement).toBe(items[1]);
    await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    await settle();
    expect($('[data-testid="wf-boss-pop-everyday-team-workflows"]')).toBeNull();
    expect(document.activeElement).toBe(trigger);
    // Closed from its own item (Open): focus is back on the trigger, not lost on the body.
    await click(trigger);
    await click($('[data-testid="wf-boss-pop-everyday-team-workflows"]')!.querySelector<HTMLElement>('[role="menuitem"]'));
    expect(document.activeElement).toBe(trigger);
  });

  it("L-5: the confirm says the project, the updates and the agents as chips with tooltips", async () => {
    await mount();
    await click($('[data-testid="wf-boss-add-sre-helpdesk"]'));
    expect($('[data-testid="wf-boss-chip-project"]')?.textContent).toContain("p1");
    expect($('[data-testid="wf-boss-chip-updates"]')?.title).toContain("BOSS");
    expect($('[data-testid="wf-boss-chip-agents"]')?.textContent).toContain("1 new, 1 here");
    expect($('[data-testid="wf-boss-chip-agents"]')?.title).toContain("AML Analyst (new)");
  });

  it("L-6: an Added template pack offers Try example with its standard's example brief", async () => {
    const example = { title: "Partner tenant onboarding", directive: "Onboard it" };
    PACKS = fresh().map((x) => x.id === "api-gateway-onboarding" ? {
      ...x, state: "added", installed: true,
      workflows: [{ key: "api_gateway_onboarding", name: "API gateway onboarding", description: "",
                    steps: [], brief_key: "onboard_config_file" }] } : x);
    await mount({ examples: { onboard_config_file: example } });
    await click($('[data-testid="wf-boss-example-api-gateway-onboarding"]'));
    expect(p.onStart).toHaveBeenCalledWith("api_gateway_onboarding", example);
  });
});

describe("re-walk 3 Q-11 · after Add the card stays where it was", () => {
  const order = () => $$('[data-testid="wf-boss-grid"] > article').map((c) => c.dataset.testid);

  it("keeps its slot, also when the list re-mounts (re-walk 4 Q-11); a fresh visit sorts afresh", async () => {
    const { DRAWN_PLACES } = await import("../app/workflows/library-boss-packs");
    DRAWN_PLACES.clear();
    await mount();
    const before = order();
    expect(before[1]).toBe("wf-boss-card-sre-helpdesk");
    await click($('[data-testid="wf-boss-add-sre-helpdesk"]'));
    await click($('[data-testid="wf-boss-add-go"]'));
    expect($('[data-testid="wf-boss-added-sre-helpdesk"]')).not.toBeNull();
    expect(order()).toEqual(before);
    // The start form closed and the list re-mounted: the card is where the person left it.
    await remount();
    expect(order().indexOf("wf-boss-card-sre-helpdesk")).toBe(1);
    // A new visit (a fresh document: no drawn places) sorts afresh.
    DRAWN_PLACES.clear();
    await remount();
    expect(order().indexOf("wf-boss-card-sre-helpdesk")).toBeGreaterThan(1);
  });

  it("keepPlaces: packs on screen keep their places, a new one goes after them", async () => {
    const { keepPlaces } = await import("../app/workflows/library-boss-packs");
    const packs = fresh().map((x) => x as never as Parameters<typeof keepPlaces>[1][number]);
    const ids = keepPlaces(["sre-helpdesk", "api-gateway-onboarding"], packs).map((x) => x.id);
    expect(ids.slice(0, 2)).toEqual(["sre-helpdesk", "api-gateway-onboarding"]);
    expect(ids).toHaveLength(4);
  });

  it("the name wraps to two lines and the Added chip never shrinks into it", () => {
    const css = readFileSync(join(__dirname, "../app/workflows/library.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const name = css.match(/\.wf-boss-name \{([^}]*)\}/)![1];
    expect(name).not.toMatch(/white-space: nowrap/);
    expect(name).not.toMatch(/text-overflow: ellipsis/);
    expect(name).toMatch(/-webkit-line-clamp: 2/);
    expect(css).toMatch(/\.wf-boss-card-top > \.wf-tag \{ flex: none; white-space: nowrap; \}/);
  });
});

describe("wireframe parity 2026-12-08 · the Library's door into sample setup (A5 / C5 / C4)", () => {
  const withSample = () => fresh().map((x) => x.id === "api-gateway-onboarding" ? { ...x, sample_project: "api-partner-onboarding" }
    : x.id === "banking-aml" ? { ...x, sample_project: "aml" } : { ...x, sample_project: null });

  it("A5: a pack with a sample project offers Set up the sample project, which opens THAT sample", async () => {
    PACKS = withSample();
    const onSetupSample = vi.fn();
    await mount({ onSetupSample });
    expect($('[data-testid="wf-boss-sample-sre-helpdesk"]')).toBeNull();   // no sample: no door
    const door = $('[data-testid="wf-boss-sample-api-gateway-onboarding"]')!;
    expect(door.getAttribute("data-permission")).toBe("project:create");
    expect(door.querySelector("svg")).not.toBeNull();
    expect(door.title).toContain("sample data");
    await click(door);
    expect(onSetupSample).toHaveBeenCalledWith("api-partner-onboarding");
    await click($('[data-testid="wf-boss-sample-banking-aml"]'));
    expect(onSetupSample).toHaveBeenLastCalledWith("aml");
  });

  it("A5: without project:create the door is held and opens nothing", async () => {
    PACKS = withSample();
    denied.add("project:create");
    const onSetupSample = vi.fn();
    await mount({ onSetupSample });
    const door = $('[data-testid="wf-boss-sample-api-gateway-onboarding"]')!;
    expect(door.getAttribute("aria-disabled")).toBe("true");
    expect(door.title).toContain("project:create");
    await click(door);
    expect(onSetupSample).not.toHaveBeenCalled();
  });

  it("C5: the Add confirm's ghost link sets up the sample instead; C4: the Project chip names the project", async () => {
    PACKS = withSample();
    const real = fakeFetch;
    vi.stubGlobal("fetch", vi.fn(async (input: unknown, init?: RequestInit) => {
      const r = await real(input, init);
      const body = init?.body ? JSON.parse(String(init.body)) as Obj : {};
      return body.dry_run ? Response.json({ ...(await r.json()), project: { id: "p1", name: "Northgate Gateway" } }) : r;
    }));
    const onSetupSample = vi.fn();
    await mount({ onSetupSample });
    await click($('[data-testid="wf-boss-add-api-gateway-onboarding"]'));
    expect($('[data-testid="wf-boss-chip-project"]')?.textContent).toContain("Northgate Gateway");
    expect($('[data-testid="wf-boss-chip-project"]')?.textContent).not.toContain("p1");
    await click($('[data-testid="wf-boss-add-sample"]'));
    expect(onSetupSample).toHaveBeenCalledWith("api-partner-onboarding");
    expect($('[data-testid="wf-boss-dialog"]')).toBeNull();
    expect(installs()).toHaveLength(0);
  });

  it("the Library passes the door, and opening it asks for that sample's confirm in the address", async () => {
    const src = readFileSync(join(__dirname, "../app/workflows/library.tsx"), "utf8");
    expect(src).toMatch(/onSetupSample=\{openSampleSetup\}/);
    const { openSampleSetup } = await import("../lib/samples");
    window.history.replaceState(null, "", "/?org=org_1&project_id=p1&area=delivery_workflows&tab=library");
    let heard = 0;
    const on = () => { heard += 1; };
    window.addEventListener("popstate", on);
    openSampleSetup("api-partner-onboarding");
    window.removeEventListener("popstate", on);
    const q = new URLSearchParams(window.location.search);
    expect(q.get("new_project")).toBe("sample");
    expect(q.get("sample")).toBe("api-partner-onboarding");
    expect(q.get("project_id")).toBe("p1");
    expect(heard).toBe(1);
  });
});
