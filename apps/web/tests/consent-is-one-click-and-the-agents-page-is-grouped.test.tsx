// @vitest-environment happy-dom
/**
 * ONE-CLICK CONSENT, AND AN AGENTS PAGE A PERSON CAN USE (G11; operator, 2026-12-23:
 * `/account/agents` "is unusable", one flat list of every agent of every project).
 *
 *   - The agent picker groups by project, then role; search filters by name, role and project;
 *     agents of archived projects and of projects quiet for 30 days wait behind "Show older";
 *     only the projects the person is a member of are listed.
 *   - The consent sheet offers "Allow for this build" first, then "Allow for 30 days".
 *   - Every consent request's `consent_url` is surfaced: the sheet copies it, the Agents page
 *     leads with "Agents this build needs", and a link for someone else says so.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";

import { IdentityProvider } from "../components/identity/identity-provider";
import { NowProvider } from "../components/identity/kit";
import { ConsentSheet, GrantAccessLink } from "../components/identity/consent-sheet";
import { AgentPicker, AgentsForMe } from "../app/account/agents/agents-for-me";
import { allowLabel, consentFromBody, consentUrlOf } from "../lib/identity/consent";
import { groupAgents, isOlder, type AgentChoice } from "../lib/identity/agent-groups";
import type { MePermissionsResponse, MeResponse } from "../lib/identity/contract";
import { ROLE_PERMISSIONS } from "../lib/identity/permissions.gen";
import * as F from "../lib/identity/stub/fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }), useSearchParams: () => new URLSearchParams(), usePathname: () => "/" }));

const NOW = Date.parse("2026-12-28T12:00:00Z");
const DAY = 86_400_000;
let root: Root | null = null;
let host: HTMLElement | null = null;
afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  document.querySelectorAll(".idn-sheet-wrap").forEach((n) => n.remove());
  root = null;
  vi.unstubAllGlobals();
});

const ME: MeResponse = {
  principal_id: "usr_a", kind: "user", display_name: "A", email: "a@example.dev", org: F.ORG, status: "active", access_roles: ["owner"],
  sign_in: { password: true, totp: true, passkeys: 1, recovery_codes_remaining: 8, sso_links: [] }, mfa_required: true, mfa_at: null,
  session_id: "ses_a", session_expires_at: null, csrf_token: "c", epoch: 1, network_bound: false, banners: [], avatar_seed: null,
};
const PERMS: MePermissionsResponse = { epoch: 1, scope: "org", permissions: [...ROLE_PERMISSIONS.owner], step_up_fresh_until: null, catalogue_fingerprint: "x" };

/** 60 agents across 12 projects: 3 archived, 2 quiet for 45 days, 7 active. Five roles each. */
const ROLES = ["builder", "reviewer", "qa", "security_reviewer", "architect"];
function fixture(): { agents: AgentChoice[]; projects: { id: string; name: string; archived: boolean; last_activity_at: string }[] } {
  const projects = Array.from({ length: 12 }, (_, i) => ({
    id: `prj_${i}`, name: `Project ${String(i).padStart(2, "0")}`,
    archived: i < 3,
    last_activity_at: new Date(NOW - (i >= 3 && i < 5 ? 45 : 2) * DAY).toISOString(),
  }));
  const agents = projects.flatMap((p) => ROLES.map((r, j) => ({
    id: `agt_${p.id}_${r}`, name: `${["Atlas", "Vera", "Juno", "Rook", "Forge"][j]} ${p.id.slice(4)}`, role_key: r, projects: [p],
  })));
  return { agents, projects };
}

async function settle(n = 6) { for (let i = 0; i < n; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 0)); }); }
async function mount(node: React.ReactElement) {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(
    <IdentityProvider me={ME} org={PERMS} project={{ ...PERMS, scope: "project:prj_5" }} projectId="prj_5"><NowProvider now={NOW}>{node}</NowProvider></IdentityProvider>));
  await settle();
}
const q = <T extends Element = HTMLElement>(sel: string) => document.querySelector(sel) as T | null;
const qa = (sel: string) => [...document.querySelectorAll<HTMLElement>(sel)];
async function click(el: Element | null) { expect(el).not.toBeNull(); await act(async () => { (el as HTMLElement).click(); }); await settle(); }
async function type(el: HTMLInputElement | null, value: string) {
  expect(el).not.toBeNull();
  await act(async () => {
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
    set.call(el, value);
    el!.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await settle();
}

describe("the agents, grouped (pure)", () => {
  it("groups 60 agents by project then role and hides archived and quiet projects", () => {
    const { agents } = fixture();
    const g = groupAgents(agents, { now: NOW });
    expect(g.groups.map((x) => x.project.id)).toEqual(["prj_5", "prj_6", "prj_7", "prj_8", "prj_9", "prj_10", "prj_11"]);
    expect(g.groups[0].roles.map((r) => r.role)).toEqual(["Architect", "Builder", "Qa", "Reviewer", "Security reviewer"]);
    expect(g.shown).toBe(35);
    expect(g.hidden).toBe(25);
    expect(groupAgents(agents, { now: NOW, showOlder: true }).groups).toHaveLength(12);
  });

  it("searches by name, role and project", () => {
    const { agents } = fixture();
    expect(groupAgents(agents, { now: NOW, query: "vera 7" }).shown).toBe(1);
    expect(groupAgents(agents, { now: NOW, query: "security" }).shown).toBe(7);
    expect(groupAgents(agents, { now: NOW, query: "project 09" }).groups.map((x) => x.project.id)).toEqual(["prj_9"]);
  });

  it("lists only the projects the person is a member of", () => {
    const { agents } = fixture();
    const g = groupAgents(agents, { now: NOW, memberOf: new Set(["prj_5", "prj_6"]) });
    expect(g.groups.map((x) => x.project.id)).toEqual(["prj_5", "prj_6"]);
    expect(g.shown).toBe(10);
  });

  it("calls a project older when it is archived or quiet for 30 days", () => {
    expect(isOlder({ id: "p", name: "p", archived: true }, NOW)).toBe(true);
    expect(isOlder({ id: "p", name: "p", last_activity_at: new Date(NOW - 31 * DAY).toISOString() }, NOW)).toBe(true);
    expect(isOlder({ id: "p", name: "p", last_activity_at: new Date(NOW - 29 * DAY).toISOString() }, NOW)).toBe(false);
  });
});

describe("the agent picker on /account/agents", () => {
  it("shows groups, filters by search and reveals older projects on the toggle", async () => {
    const { agents } = fixture();
    const picked: string[] = [];
    await mount(<AgentPicker agents={agents} picked={picked} onToggle={(id) => picked.push(id)} now={NOW} />);
    expect(qa("[data-testid^='agent-group-']")).toHaveLength(7);
    expect(q("[data-testid='agent-group-prj_0']")).toBeNull();                       // archived: hidden
    expect(q("[data-testid='agent-show-older']")!.textContent).toContain("Show older (25)");
    await type(q<HTMLInputElement>("[data-testid='agent-search']"), "juno 11");
    expect(qa("button.idn-agent-pick").map((b) => b.textContent?.trim())).toEqual(["Juno 11"]);
    await click(q("button.idn-agent-pick"));
    expect(picked).toEqual(["agt_prj_11_qa"]);
    await type(q<HTMLInputElement>("[data-testid='agent-search']"), "");
    await click(q("[data-testid='agent-show-older']"));
    expect(qa("[data-testid^='agent-group-']")).toHaveLength(12);
    expect(q("[data-testid='agent-show-older']")!.textContent).toContain("Hide older");
  });

  it("has phosphor icons on its controls", async () => {
    await mount(<AgentPicker agents={fixture().agents} picked={[]} onToggle={() => undefined} now={NOW} />);
    expect(q("[data-testid='agent-show-older'] svg")).not.toBeNull();
    expect(q("[data-testid='agent-picker'] .idn-search svg")).not.toBeNull();
  });
});

const ASK_BODY = {
  error: "consent_required", task: "Shop catalogue", task_run_id: "pending:abc",
  agents: [{ id: "agt_se", name: "Software Engineer", role_key: "builder" }, { id: "agt_rv", name: "Reviewer", role_key: "reviewer" }],
  permissions: ["code_task:read", "github:sync"], projects: ["prj_5"],
  github: { repo: "acme/shop", repos: ["acme/shop"], permissions: { contents: "write", pull_requests: "write" }, summary: "code write" },
  durations: [{ kind: "task", label: "For this build only", days: null }, { kind: "standing", label: "For 30 days", days: 30 }],
  max_days: 90, consent_id: "pcn_abc", grant_href: "/account/agents?consent=pcn_abc",
  consent_url: "https://boss.example/account/agents?consent=pcn_abc",
};

describe("one-click consent", () => {
  it("reads consent_url, and refuses a link that is not a console path or http(s)", () => {
    expect(consentFromBody(ASK_BODY)!.consent_url).toBe("https://boss.example/account/agents?consent=pcn_abc");
    expect(consentUrlOf({ grant_href: "/account/agents?consent=pcn_x" })).toBe("/account/agents?consent=pcn_x");
    expect(consentUrlOf({ consent_url: "javascript:alert(1)" })).toBeNull();
    expect(consentUrlOf({ consent_url: "//evil.example/x" })).toBeNull();
  });

  it("says 'Allow for this build' first, then 'Allow for 30 days'", async () => {
    await mount(<ConsentSheet request={consentFromBody(ASK_BODY)!} onClose={() => undefined} />);
    const buttons = qa("[data-testid='consent-durations'] button").map((b) => b.textContent?.trim());
    expect(buttons.slice(0, 2)).toEqual(["Allow for this build", "Allow for 30 days"]);
    expect(q("[data-testid='consent-task']")!.getAttribute("title")).toBe("For this build only");
    expect(q("[data-testid='consent-copy-link']")).not.toBeNull();
    // Only the request's agents and repository: nothing else is offered.
    expect(q("[data-testid='consent-sheet']")!.textContent).toContain("Software Engineer and Reviewer");
    expect(q("[data-testid='consent-github']")!.textContent).toContain("acme/shop");
    expect(allowLabel({ kind: "task", label: "x", days: null }, "workflow_run")).toBe("Allow for this run");
  });

  it("'Grant access' links to the request's page and draws nothing without one", async () => {
    await mount(<div><GrantAccessLink href="/account/agents?consent=pcn_abc" /><GrantAccessLink href={null} testId="none" /></div>);
    const a = q<HTMLAnchorElement>("[data-testid='grant-access']")!;
    expect(a.getAttribute("href")).toBe("/account/agents?consent=pcn_abc");
    expect(a.textContent).toContain("Grant access");
    expect(a.querySelector("svg")).not.toBeNull();
    expect(q("[data-testid='none']")).toBeNull();
  });

  it("the Agents page leads with 'Agents this build needs', only that request's agents", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ delegations: [] }), { status: 200 })));
    await mount(<AgentsForMe delegations={[]} agents={fixture().agents} connections={[]} untilRevokedAllowed={false}
      openNew={false} consentAsk={consentFromBody(ASK_BODY)} consentLink="open" />);
    const preset = q("[data-testid='consent-preset']")!;
    expect(preset.textContent).toContain("Agents this build needs");
    expect(qa("[data-testid='preset-agent']").map((x) => x.textContent?.trim())).toEqual(["Software Engineer", "Reviewer"]);
    expect(qa("[data-testid='preset-repo']").map((x) => x.textContent?.trim())).toEqual(["acme/shop"]);
    expect(q("[data-testid='preset-open']")!.textContent).toContain("Allow for this build");
  });

  it("a link raised for someone else says so and shows nothing of it", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ delegations: [] }), { status: 200 })));
    await mount(<AgentsForMe delegations={[]} agents={[]} connections={[]} untilRevokedAllowed={false}
      openNew={false} consentAsk={null} consentLink="someone_else" />);
    expect(q("[data-testid='consent-link-outcome']")!.textContent).toBe("This request is for someone else. Nothing was granted.");
    expect(q("[data-testid='consent-preset']")).toBeNull();
  });
});
