// @vitest-environment happy-dom
/**
 * Identity › Agents shows one card per agent identity (BOSSAPP-1538): 1,100 identical per-project
 * copies ("Acceptance Agent · Acceptor · Seed Owner · 0 grants, last run never") were unreadable.
 * The page reads the API's page (search, filters and more pages go back to the API), a card
 * says how many projects the identity works in, a role with several identities folds into one
 * group, and no two top-level cards share a role and a name.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { IdentityProvider } from "../components/identity/identity-provider";
import { NowProvider } from "../components/identity/kit";
import { AgentsScreen, agentsQuery, groupByRole, pageOf, worksIn } from "../app/identity/agents/agents-screen";
import { Overview } from "../app/identity/overview";
import type { MePermissionsResponse, MeResponse } from "../lib/identity/contract";
import { resetStub, stubHandle } from "../lib/identity/stub/server";
import * as F from "../lib/identity/stub/fixtures";
import type { AgentsPage, Passport } from "../lib/identity/types";
import { req, signIn } from "./_helpers/identity-stub-session";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }), useSearchParams: () => new URLSearchParams(), usePathname: () => "/" }));

const NOW = Date.now();
let root: Root | null = null;
let host: HTMLElement | null = null;
let fetched: string[] = [];

function as(email: string) {
  const s = signIn(email);
  const get = <T,>(path: string) => stubHandle(req("GET", path, { cookies: s.cookies })).body as T;
  return { s, me: get<MeResponse>("/v1/identity/me"), org: get<MePermissionsResponse>("/v1/identity/me/permissions"), get };
}

function agent(id: string, role: string, name: string, rest: Partial<Passport> = {}): Passport {
  const base = F.passports(NOW)[0];
  return { ...base, id, role_key: role, name, lineage: [], projects: { count: 29, first: [{ id: "p1", name: "Billing" }] }, project: null, ...rest };
}

/** The API's answer for a page: the role with two identities, and one with one. */
function apiPage(agents: Passport[], over: Partial<AgentsPage> = {}): AgentsPage {
  return { ...pageOf(agents), by_role: [
    { role_key: "software_engineer", name: "Software Engineer", agents: 2, projects: 30, active: 2 },
    { role_key: "qa", name: "QA Lead", agents: 1, projects: 29, active: 1 },
  ], projects: [{ id: "p1", name: "Billing" }, { id: "p2", name: "Search" }], ...over };
}

const SE = agent("agt_se", "software_engineer", "Software Engineer");
const SE_CUSTOM = agent("agt_se_billing", "software_engineer", "Software Engineer (Billing)",
  { projects: { count: 1, first: [{ id: "p1", name: "Billing" }] }, project: { id: "p1", name: "Billing" } });
const QA = agent("agt_qa", "qa", "QA Lead", { last_run_at: null });

beforeEach(() => { resetStub(NOW); fetched = []; });
afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  root = null;
  vi.unstubAllGlobals();
});

async function settle(n = 8) {
  for (let i = 0; i < n; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}

async function mount(node: React.ReactElement, answer: (url: URL) => unknown) {
  const who = as("param@example.com");
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://x");
    fetched.push(url.pathname + url.search);
    return new Response(JSON.stringify(answer(url)), { status: 200, headers: { "content-type": "application/json" } });
  }));
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(<IdentityProvider me={who.me} org={who.org}><NowProvider now={NOW}>{node}</NowProvider></IdentityProvider>));
  await settle();
  return host;
}

function type(el: Element | null, value: string) {
  const input = el as HTMLInputElement;
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

describe("one card per agent identity", () => {
  it("groups the identities of one role and keeps single roles as one card", () => {
    const groups = groupByRole([SE, QA, SE_CUSTOM], apiPage([]).by_role);
    expect(groups.map((g) => [g.role_key, g.total, g.agents.length])).toEqual([["software_engineer", 2, 2], ["qa", 1, 1]]);
  });

  it("says where an identity works", () => {
    expect(worksIn(SE)).toBe("Works in 29 projects");
    expect(worksIn(SE_CUSTOM)).toBe("Works in Billing");
    expect(worksIn({ ...SE, projects: { count: 0, first: [] } })).toBe("No project");
  });

  it("asks the API for a page with the filters, never the whole org", () => {
    expect(agentsQuery({ q: " eng ", filter: "never_used", project: "p1" })).toBe("/v1/identity/agents?q=eng&status=never_used&project=p1");
    expect(agentsQuery({ q: "", filter: "all", project: "", role: "qa", limit: 200 })).toBe("/v1/identity/agents?role=qa&limit=200");
  });

  it("draws no two top-level cards with the same role and name, and opens a role's identities", async () => {
    const el = await mount(<AgentsScreen page={apiPage([SE, SE_CUSTOM, QA])} delegations={[]} />, () => apiPage([SE, SE_CUSTOM]));
    const grid = el.querySelector("[data-testid='passports']")!;
    const top = [...grid.children].map((c) => c.getAttribute("data-testid"));
    expect(top).toEqual(["role-group-software_engineer", "passport-qa"]);
    expect(el.querySelector("[data-testid='passport-qa'] [data-testid='works-in']")?.textContent).toContain("Works in 29 projects");
    await act(async () => { (el.querySelector("[data-testid='role-group-software_engineer-toggle']") as HTMLElement).click(); });
    await settle();
    const inner = [...el.querySelectorAll("[data-testid='role-group-software_engineer-agents'] .idn-agent-card")];
    const names = inner.map((c) => c.querySelector("b")?.textContent);
    expect(names).toEqual(["Software Engineer", "Software Engineer (Billing)"]);
    expect(new Set(names).size).toBe(names.length);
  });

  it("search and the Never used filter read the API's page again", async () => {
    const el = await mount(<AgentsScreen page={apiPage([SE, QA])} delegations={[]} />,
      (url) => apiPage(url.searchParams.get("status") === "never_used" ? [QA] : [SE], { total: 1 }));
    await act(async () => { (el.querySelector("[data-testid='filter-never_used']") as HTMLElement).click(); });
    await act(async () => { await new Promise((r) => setTimeout(r, 300)); });
    await settle();
    expect(fetched.at(-1)).toBe("/v1/identity/agents?status=never_used");
    expect([...el.querySelectorAll("[data-testid='passports'] > .idn-agent-card")].map((c) => c.getAttribute("data-testid"))).toEqual(["passport-qa"]);
    type(el.querySelector("[data-testid='agents-search']"), "soft");
    await act(async () => { await new Promise((r) => setTimeout(r, 300)); });
    await settle();
    expect(fetched.at(-1)).toBe("/v1/identity/agents?q=soft&status=never_used");
  });

  it("pages with the cursor and says how many are left", async () => {
    const first = { ...apiPage([QA]), total: 2, next_cursor: "c1" };
    const el = await mount(<AgentsScreen page={first} delegations={[]} />, () => ({ ...apiPage([SE]), next_cursor: null }));
    expect(el.querySelector("[data-testid='agents-more']")?.textContent).toContain("1 left");
    await act(async () => { (el.querySelector("[data-testid='agents-more']") as HTMLElement).click(); });
    await settle();
    expect(fetched.at(-1)).toBe("/v1/identity/agents?cursor=c1");
    expect(el.querySelector("[data-testid='agents-more']")).toBeNull();
  });

  it("the Overview counts the org's agents from the page's totals, not the twelve it shows", async () => {
    const twelve = Array.from({ length: 12 }, (_, i) => agent(`agt_${i}`, `role_${i}`, `Role ${i}`));
    const el = await mount(<Overview posture={null} people={[]} roles={[]} groups={[]} serviceAccounts={[]} agents={twelve}
      agentCounts={{ all: 54, suspended: 3 }} events={[]} />, () => ({}));
    expect(el.textContent).toContain("3 suspended");
    expect(el.textContent).toContain("42 more are not");
  });
});
