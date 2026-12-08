// @vitest-environment happy-dom
/**
 * Create agent from a template (BOSSAPP-1565), click by click: the offer loads with the
 * template's skills and matching MCP servers pre-ticked, one is unticked, another skill is
 * added, Review shows what will be made and that the shared agent is not changed, and Create
 * posts exactly the chosen grants. A retry the server answers `created: false` just opens it.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const { apiWrite, gates } = vi.hoisted(() => ({ apiWrite: vi.fn(), gates: { refused: "" as string, asked: [] as string[] } }));
vi.mock("../lib/api-write", () => ({ apiWrite }));
// The real gate's shape: refused, the control is aria-disabled, its tooltip is the reason, a press does nothing.
vi.mock("../components/gated", () => {
  const gate = (permission: string) => {
    gates.asked.push(permission);
    const allowed = !gates.refused;
    return { allowed, reason: gates.refused,
             props: allowed ? {} : { "aria-disabled": true, title: gates.refused },
             guard: (fn?: (e: any) => unknown) => (e: any) => { if (allowed) fn?.(e); } };
  };
  return {
    useGate: gate,
    GatedButton: ({ permission, projectId, onClick, title, ...props }: any) => {
      const g = gate(permission);
      return <button {...props} title={g.allowed ? title : g.reason} {...g.props} onClick={g.guard(onClick)} />;
    },
  };
});
vi.mock("../app/help-tip", () => ({ HelpTip: () => null }));

import { TemplateAgentForm, confirmLines, type TemplateOffer } from "../app/agents/template-agent-form";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const OFFER: TemplateOffer = {
  name: "API Tester", role_key: "api_tester", mission: "API validation", playbook_skill: "agency-testing-api-tester",
  skills: [{ skill_id: "coding_pipeline.write_tests", label: "Write tests", requested_as: "coding_pipeline.write_tests" },
           { skill_id: "coding_pipeline.security_check", label: "Security", requested_as: "coding_pipeline.security_check" }],
  missing_skills: ["model.generate_text"],
  mcp_servers: [{ mcp_server_id: "mcp_gh", server: "github", requested_as: "github" }],
  missing_integrations: ["postgres"],
  base_role: { role_key: "integration_validator", name: "Integration Validator", installed: true, named_on_steps: 3 },
  already_made: [],
};

let root: Root | null = null;
let host: HTMLElement | null = null;

beforeEach(() => {
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.startsWith("/v1/agent-templates/")) return new Response(JSON.stringify(OFFER), { status: 200 });
    if (url.startsWith("/v1/agents/grantable")) {
      return new Response(JSON.stringify({ skills: [{ skill_id: "repo.read", label: "Read repo", summary: "", source: "builtin",
                                                       behaviour_kind: "builtin", risk_tier: 0, enabled: true }],
                                           mcp_servers: [], agents: [] }), { status: 200 });
    }
    return new Response("{}", { status: 404 });
  }));
});
afterEach(() => {
  act(() => { root?.unmount(); });
  host?.remove(); root = null; host = null;
  vi.unstubAllGlobals(); apiWrite.mockReset();
  gates.refused = ""; gates.asked = [];
});

async function mount(onMade = vi.fn()) {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => {
    root!.render(<TemplateAgentForm projectId="p1" actor="ceo" templateId="agency_testing_api_tester"
                                    onMade={onMade} onCancel={() => undefined} />);
  });
  await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
  return onMade;
}

const $ = (id: string) => host!.querySelector(`[data-testid='${id}']`) as HTMLInputElement | null;
const click = async (el: Element | null) => { await act(async () => { (el as HTMLElement).click(); }); };

it("pre-ticks the template's grants, lets them change, confirms, and posts exactly the choice", async () => {
  const onMade = await mount();
  expect($("aq-tpl-name")!.value).toBe("API Tester");
  expect($("aq-tpl-skill-coding_pipeline.write_tests")!.checked).toBe(true);
  expect($("aq-tpl-skill-coding_pipeline.security_check")!.checked).toBe(true);
  expect($("aq-tpl-mcp-mcp_gh")!.checked).toBe(true);
  expect(host!.textContent).toContain("Not here: model.generate_text");
  expect(host!.textContent).toContain("Not connected: postgres");

  await click($("aq-tpl-skill-coding_pipeline.security_check"));
  expect($("aq-tpl-skill-coding_pipeline.security_check")!.checked).toBe(false);
  const add = $("aq-tpl-add-skill") as unknown as HTMLSelectElement;
  await act(async () => {
    add.value = "repo.read";
    add.dispatchEvent(new Event("change", { bubbles: true }));
  });
  expect($("aq-tpl-skill-repo.read")!.checked).toBe(true);

  await click($("aq-tpl-review"));
  const confirm = $("aq-tpl-confirm")!;
  expect(confirm.textContent).toContain("New agent API Tester, on its own role");
  expect(confirm.textContent).toContain("Holds the playbook, 2 skills and 1 MCP server");
  expect(confirm.textContent).toContain("Integration Validator is not changed (3 steps use it)");

  apiWrite.mockResolvedValue(new Response(JSON.stringify({ role_key: "api_tester", agent_id: "agt_1", name: "API Tester",
                                                           created: true }), { status: 201 }));
  await click($("aq-tpl-create"));
  expect(apiWrite).toHaveBeenCalledTimes(1);
  const [url, init] = apiWrite.mock.calls[0];
  expect(url).toBe("/v1/agent-templates/agency_testing_api_tester/agents");
  expect(JSON.parse(init.body)).toEqual({ project_id: "p1", actor: "ceo", name: "API Tester",
                                          skills: ["coding_pipeline.write_tests", "repo.read"], mcp_servers: ["mcp_gh"] });
  expect(onMade).toHaveBeenCalledWith({ role_key: "api_tester", agent_id: "agt_1", name: "API Tester", created: true });
});

it("says the server's refusal on the confirm step and keeps the choice", async () => {
  await mount();
  await click($("aq-tpl-review"));
  apiWrite.mockResolvedValue(new Response(JSON.stringify({ detail: "an agent 'api_tester' already exists" }), { status: 409 }));
  await click($("aq-tpl-create"));
  expect($("aq-tpl-failed")!.textContent).toContain("already exists");
  expect($("aq-tpl-confirm")).not.toBeNull();
});

it("words the confirm step for one of each and an unused shared agent", () => {
  const one = { ...OFFER, playbook_skill: null, base_role: { ...OFFER.base_role, named_on_steps: 0 } };
  expect(confirmLines(one, "  ", ["a"], ["b"])).toEqual([
    "New agent API Tester, on its own role", "Holds 1 skill and 1 MCP server", "Integration Validator is not changed (no step uses it)"]);
});

it("is gated on agent:publish: an operator sees why, and Review never opens the confirm step", async () => {
  gates.refused = "Needs \u201cPublish agents\u201d, ask an Admin";
  await mount();
  expect(new Set(gates.asked)).toEqual(new Set(["agent:publish"]));
  expect($("aq-tpl-refused")!.textContent).toBe("Needs \u201cPublish agents\u201d, ask an Admin");
  const review = $("aq-tpl-review")!;
  expect(review.getAttribute("aria-disabled")).toBe("true");
  expect(review.getAttribute("title")).toBe("Needs \u201cPublish agents\u201d, ask an Admin");
  await click(review);
  expect($("aq-tpl-confirm")).toBeNull();
  expect(apiWrite).not.toHaveBeenCalled();
});
