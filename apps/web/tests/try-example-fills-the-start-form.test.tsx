// @vitest-environment happy-dom
/**
 * TRY EXAMPLE FILLS THE START FORM (UI re-walk 2, L-6 / M-1).
 *
 * API partner onboarding's Try example opened its start form with Original file, Where the
 * fixed file goes and Title all empty: the composer read only `title` and `directive` off the
 * example, into the product brief, never into a form's own fields. An example is now keyed by
 * its start form's field names (workflow_catalogue.example_for) and `exampleInputs` fills the
 * form from it, field by field; a field naming a project record (the incident) is a pick.
 *
 * The schemas and examples are the catalogue's own, as published (tests/fixtures/catalogue-specs.json).
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { CatalogueEntry, Installed } from "../app/delivery-workflows-ui";
import { IdentityProvider } from "../components/identity/identity-provider";
import type { MePermissionsResponse, MeResponse } from "../lib/identity/contract";
import { ROLE_PERMISSIONS } from "../lib/identity/permissions.gen";
import {
  defaultInputs, exampleInputs, fileFormFields, missingRequired, startsFromABrief, startsFromAFile,
  workflowInputFields, type WorkflowExample,
} from "../lib/workflow-inputs";
import fixture from "./fixtures/catalogue-specs.json";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const { NewProjectComposer, composerFields } = await import("../app/workflows/new-project-composer");

type Row = { workflow_key: string; name: string; spec: { input_schema: unknown }; example: WorkflowExample | null };
const ROWS = (fixture as unknown as { catalogue: Row[] }).catalogue;
const row = (key: string) => ROWS.find((r) => r.workflow_key === key)!;

describe("every catalogue example fills every required field of its own start form", () => {
  it("as the composer draws that form", () => {
    const withExample = ROWS.filter((r) => r.example);
    expect(withExample.length).toBeGreaterThanOrEqual(20);
    for (const r of withExample) {
      const schema = r.spec.input_schema;
      const example = r.example!;
      const fromFile = startsFromAFile(schema);
      const brief = !fromFile && startsFromABrief(schema, true);
      const picked = new Set(Object.keys(example.picks ?? {}));
      const fields = (fromFile ? fileFormFields(schema) : composerFields(schema, brief))
        .filter((f) => !picked.has(f.name));
      const values = { ...defaultInputs(workflowInputFields(schema)), ...exampleInputs(schema, example) };
      expect(missingRequired(fields, values), r.workflow_key).toEqual([]);
      // A product brief's own boxes (Name, the brief) are drawn from the draft.
      if (brief) {
        expect(example.title, r.workflow_key).toBeTruthy();
        expect(example.directive, r.workflow_key).toBeTruthy();
      }
    }
  });
  it("maps by field name, joins a list, carries a file's text, ignores what the form lacks", () => {
    const schema = { required: ["start_from"], properties: { start_from: {}, target_path: {}, title: {} } };
    expect(exampleInputs(schema, { start_from: "a.yaml", start_from_content: "a: 1\n", target_path: "c/a.yaml",
                                   title: "A", stranger: "x", picks: { incident_id: "incident" } }))
      .toEqual({ start_from: "a.yaml", start_from_content: "a: 1\n", target_path: "c/a.yaml", title: "A" });
    expect(exampleInputs({ properties: { acceptance_criteria: {} } }, { acceptance_criteria: ["one", "two"] }))
      .toEqual({ acceptance_criteria: "one\ntwo" });
    expect(exampleInputs(schema, null)).toEqual({});
  });
});

// ── the real composer ────────────────────────────────────────────────────────────────────────

let posts: Array<Record<string, unknown> & { input?: Record<string, unknown> }> = [];
function stubApi(incidents: unknown[] = []) {
  posts = [];
  vi.stubGlobal("fetch", vi.fn(async (input: unknown, init?: RequestInit) => {
    const url = new URL(String(input), "http://console.test");
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    if (init?.method === "POST" && url.pathname === "/api/delivery-workflows") {
      posts.push(JSON.parse(String(init.body)));
      return json({ run: { id: "wfr_started" } });
    }
    if (url.pathname === "/v1/reliability/incidents") return json({ items: incidents });
    if (url.pathname === "/v1/factory/apps") return json({ apps: [] });
    if (url.pathname === "/api/project-agents") return json({ default_roles: ["pm"] });
    if (url.pathname === "/api/agent") return json({ items: [] });
    const view = url.searchParams.get("view");
    if (view === "repositories") return json({ repositories: [{ id: "r1", full_name: "acme/gw", default_branch: "main" }],
                                                suggested: "acme/gw", suggested_source: "registry_primary" });
    if (view === "readiness") return json({ ready: true, checked: [], missing: [] });
    return json({ error: "unexpected" }, 404);
  }));
}
const ME = {
  principal_id: "usr_x", kind: "user", display_name: "Olu", email: "o@acme.dev", org: { id: "org_1", name: "Acme" }, status: "active",
  access_roles: ["operator"], sign_in: { password: true, totp: false, passkeys: 0, recovery_codes_remaining: 0, sso_links: [] },
  mfa_required: false, mfa_at: null, session_id: "s", session_expires_at: null, csrf_token: "c", epoch: 1, network_bound: false,
  banners: [], avatar_seed: null,
} as MeResponse;
const PERMS: MePermissionsResponse = { epoch: 1, scope: "org", permissions: [...ROLE_PERMISSIONS.operator], step_up_fresh_until: null, catalogue_fingerprint: "x" };

let root: Root | null = null;
let host: HTMLElement | null = null;
afterEach(() => { act(() => root?.unmount()); host?.remove(); root = null; host = null; vi.unstubAllGlobals(); });
const $ = (sel: string) => host!.querySelector(sel) as HTMLElement | null;
const settle = () => act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); });

async function open(key: string) {
  const r = row(key);
  const schema = r.spec.input_schema;
  const workflows = [{ id: `wfd_${key}`, workflow_key: key, name: r.name, is_catalogue: true, forked_from_version_id: null,
    namespace: "product", input_schema: schema, step_count: 1,
    steps: [{ id: "build", label: "Build", kind: "capability", mine: false, approval: "auto", captain: "engineering_captain" }],
  }] as unknown as Installed[];
  const catalogue = [{ key, name: r.name, description: "", work_class: "any", step_count: 1,
    steps: [{ id: "build", capability: "build" }], gates: [], automatic_approvals: [], requires_project: ["repository"],
    estimated_minutes: 20, input_schema: schema, example: r.example }] as unknown as CatalogueEntry[];
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => {
    root!.render(
      <IdentityProvider me={ME} org={PERMS}>
        <NewProjectComposer projectId="p1" actor="ceo" workflows={workflows} catalogue={catalogue}
                            startWith={key} example={r.example} onStarted={() => {}} onCancel={() => {}} />
      </IdentityProvider>);
  });
  await settle();
}

describe("Try example on a file workflow (API partner onboarding's standard)", () => {
  it("opens with Original file, Where the fixed file goes and Title filled, and starts as is", async () => {
    stubApi();
    await open("onboard_config_file");
    const example = row("onboard_config_file").example!;
    expect($('[data-testid="dw-workflow-input-start_from-name"]')?.textContent).toBe(example.start_from);
    expect(($('[data-testid="dw-workflow-input-target_path"]') as HTMLInputElement).value).toBe(example.target_path);
    expect(($('[data-testid="dw-workflow-input-title"]') as HTMLInputElement).value).toBe(example.title);
    const start = $('[data-testid="dw-new-start"]') as HTMLButtonElement;
    expect(start.disabled).toBe(false);
    await act(async () => { start.click(); });
    await settle();
    const started = posts.find((p) => p.input)!;
    expect(started, "a start was posted").toBeTruthy();
    expect(started.input).toMatchObject({
      start_from: example.start_from, start_from_content: example.start_from_content,
      target_path: example.target_path, title: example.title,
    });
  });
});

describe("Try example on Incident response", () => {
  it("picks the project's newest open incident, never a made-up id", async () => {
    stubApi([
      { id: "inc_old", status: "open", last_seen: "2026-12-01T00:00:00Z" },
      { id: "inc_done", status: "resolved", last_seen: "2026-12-08T00:00:00Z" },
      { id: "inc_new", status: "diagnosing", last_seen: "2026-12-07T00:00:00Z" },
    ]);
    await open("incident_response");
    expect(($('[data-testid="dw-workflow-input-incident_id"]') as HTMLInputElement).value).toBe("inc_new");
  });
  it("leaves it blank and required when the project has none", async () => {
    stubApi([]);
    await open("incident_response");
    expect(($('[data-testid="dw-workflow-input-incident_id"]') as HTMLInputElement).value).toBe("");
  });
});
