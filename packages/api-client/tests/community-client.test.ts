import { describe, expect, it, vi } from "vitest";
import { createBossApiClient } from "../src/community";

describe("Community client", () => {
  it("imports and calls Community routes without the private extension", async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ items: [] }), {
      headers: { "content-type": "application/json" },
    }));
    const client = createBossApiClient({ baseUrl: "https://boss.test", fetchImpl });
    expect(client).toHaveProperty("listProjects");
    expect(client).toHaveProperty("getEdition");
    expect(client).toHaveProperty("getCloudCatalog");
    expect(client).toHaveProperty("listEnterpriseIdentityProviders");
    // +1: updateMcpServer — a registered MCP server can be edited in place (URL, tiers,
    // review) instead of deleted and re-registered, which unbound every step using it.
    expect(client).toHaveProperty("updateMcpServer");
    // 376 on main (one more than this line said), +5: workflow webhook triggers (#512) — list,
    // create, rotate, enable/disable, deliveries. +3: startWorkflowTestRun, getWorkflowTestRuns,
    // rerunWorkflowFromStep (#512). 385 on rel/rc10.10-kg, +12: the Graph area's view, rules,
    // live and project-archive routes (KNOWLEDGE_GRAPH_PRODUCT_SPEC.md §3, BOSSAPP-768 P0).
    // 399 on main (two more than this line said), +7: a project's repository at any ref —
    // refs, tree, file, commits, blame, compare and search (BOSSAPP-1576).
    expect(Object.keys(client)).toHaveLength(410);
    await client.listProjects();
    await client.getCloudCatalog("p1");
    expect(fetchImpl).toHaveBeenCalledWith("https://boss.test/v1/cloud/catalog?project_id=p1", expect.objectContaining({ method: "GET" }));
    expect(fetchImpl).toHaveBeenCalledWith("https://boss.test/v1/projects", expect.objectContaining({ method: "GET" }));
  });

  it("reads a project's repository at any ref", async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ items: [] }), {
      headers: { "content-type": "application/json" },
    }));
    const client = createBossApiClient({ baseUrl: "https://boss.test", fetchImpl });
    await client.getRepoRefs("p1");
    await client.getRepoTree("p1", { ref: "main", path: "src" });
    await client.getRepoFile("p1", "src/a b.py", { repo: "acme/web", ref: "v1" });
    await client.getRepoCommits("p1", { path: "src/a.py", skip: 30 });
    await client.getRepoBlame("p1", "src/a.py", { ref: "feature/x" });
    await client.compareRepoRefs("p1", "main", "feature/x");
    await client.searchRepo("p1", "TODO", { glob: "*.py" });
    expect(fetchImpl.mock.calls.map((call) => String(call[0]))).toEqual([
      "https://boss.test/v1/projects/p1/repo/refs",
      "https://boss.test/v1/projects/p1/repo/tree?ref=main&path=src",
      "https://boss.test/v1/projects/p1/repo/file?repo=acme%2Fweb&ref=v1&path=src%2Fa+b.py",
      "https://boss.test/v1/projects/p1/repo/commits?path=src%2Fa.py&skip=30",
      "https://boss.test/v1/projects/p1/repo/blame?ref=feature%2Fx&path=src%2Fa.py",
      "https://boss.test/v1/projects/p1/repo/compare?base=main&head=feature%2Fx",
      "https://boss.test/v1/projects/p1/repo/search?glob=*.py&q=TODO",
    ]);
  });

  it("starts a test run with pins and re-runs a run from a step", async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ id: "wfr_1" }), {
      headers: { "content-type": "application/json" },
    }));
    const client = createBossApiClient({ baseUrl: "https://boss.test", fetchImpl });
    await client.startWorkflowTestRun({
      project_id: "p1", workflow_key: "wf", pins: { a: { answer: 42 } }, allow_live: ["c"],
    });
    await client.getWorkflowTestRuns("p1");
    await client.rerunWorkflowFromStep("wfr_0", { project_id: "p1", from_step: "c" });
    const calls = fetchImpl.mock.calls.map((call) => [String(call[0]),
      (call[1] as RequestInit | undefined)?.method,
      (call[1] as RequestInit | undefined)?.body ? JSON.parse(String((call[1] as RequestInit).body)) : null]);
    expect(calls).toEqual([
      ["https://boss.test/v1/delivery-workflows/test-runs", "POST",
        { project_id: "p1", workflow_key: "wf", pins: { a: { answer: 42 } }, allow_live: ["c"] }],
      ["https://boss.test/v1/delivery-workflows/test-runs?project_id=p1&limit=25", "GET", null],
      ["https://boss.test/v1/delivery-workflows/runs/wfr_0/rerun", "POST",
        { project_id: "p1", from_step: "c" }],
    ]);
  });

  it("calls the hardware place contract without a raw secret field", async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({
      places: [],
      default_place_id: "place_local",
      id: "place_local",
      enroll_command: "scripts/install/node_agent.sh --enroll --token example",
    }), {
      headers: { "content-type": "application/json" },
    }));
    const client = createBossApiClient({ baseUrl: "https://boss.test", fetchImpl });
    await client.listHardwarePlaces("p1");
    await client.resolveHardwarePlace("p1");
    await client.registerLocalHardwarePlace({
      project_id: "p1",
      actor: "operator",
      hostname: "boss",
      arch: "arm64",
      os: "linux",
    });
    await client.enrollHardwareAgent({ project_id: "p1", actor: "operator", name: "vm-1" });
    await client.registerHardwareProvider({
      project_id: "p1",
      actor: "operator",
      name: "prod",
      provider: "aws",
      secret_ref: "env:BOSS_AWS_SECRET",
    });
    const bodies = fetchImpl.mock.calls.map((call) => {
      const init = call[1] as RequestInit | undefined;
      return init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : null;
    });
    const provider = bodies.find((body) => body && "secret_ref" in body);
    expect(provider).toEqual({
      project_id: "p1",
      actor: "operator",
      name: "prod",
      provider: "aws",
      secret_ref: "env:BOSS_AWS_SECRET",
    });
    expect(provider).not.toHaveProperty("secret");
    expect(provider).not.toHaveProperty("token");
    expect(provider).not.toHaveProperty("password");
    expect(provider).not.toHaveProperty("provider_key");
    expect(fetchImpl).toHaveBeenCalledWith(
      // Writing GETs are read through their POST twin (identity_guard.writing_get).
      "https://boss.test/v1/hardware/places/load?project_id=p1",
      expect.objectContaining({ method: "POST" }),
    );
    expect(fetchImpl).toHaveBeenCalledWith(
      "https://boss.test/v1/hardware/resolve/load?project_id=p1",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("manages workflow webhook triggers on their project-scoped routes", async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ webhooks: [] }), {
      headers: { "content-type": "application/json" },
    }));
    const client = createBossApiClient({ baseUrl: "https://boss.test", fetchImpl });
    await client.listWorkflowWebhooks("p1", "orders");
    await client.rotateWorkflowWebhookSecret("p1", "wht_1");
    await client.listWorkflowWebhookDeliveries("p1", "wht_1");
    expect(fetchImpl).toHaveBeenCalledWith(
      "https://boss.test/v1/delivery-workflows/webhooks?project_id=p1&workflow_key=orders",
      expect.objectContaining({ method: "GET" }));
    expect(fetchImpl).toHaveBeenCalledWith(
      "https://boss.test/v1/delivery-workflows/webhooks/wht_1/rotate",
      expect.objectContaining({ method: "POST", body: JSON.stringify({ project_id: "p1" }) }));
    expect(fetchImpl).toHaveBeenCalledWith(
      "https://boss.test/v1/delivery-workflows/webhooks/wht_1/deliveries?project_id=p1&limit=50",
      expect.objectContaining({ method: "GET" }));
  });

  it("reviews a workflow BOSS designed on its project-scoped routes (T9)", async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ items: [], enabled: true }), {
      headers: { "content-type": "application/json" },
    }));
    const client = createBossApiClient({ baseUrl: "https://boss.test", fetchImpl });
    await client.listWorkflowDesigns("p1", { status: "pending" });
    await client.getWorkflowDesign("p1", "wdd 1");
    await client.approveWorkflowDesign("wdd 1", { project_id: "p1", start_run: true });
    await client.rejectWorkflowDesign("wdd 1", { project_id: "p1", reason: "too slow" });
    expect(fetchImpl).toHaveBeenCalledWith(
      "https://boss.test/v1/workflow-designs?project_id=p1&status=pending",
      expect.objectContaining({ method: "GET" }));
    expect(fetchImpl).toHaveBeenCalledWith(
      "https://boss.test/v1/workflow-designs/wdd%201?project_id=p1",
      expect.objectContaining({ method: "GET" }));
    expect(fetchImpl).toHaveBeenCalledWith(
      "https://boss.test/v1/workflow-designs/wdd%201/approve",
      expect.objectContaining({ method: "POST", body: JSON.stringify({ project_id: "p1", start_run: true }) }));
    expect(fetchImpl).toHaveBeenCalledWith(
      "https://boss.test/v1/workflow-designs/wdd%201/reject",
      expect.objectContaining({ method: "POST", body: JSON.stringify({ project_id: "p1", reason: "too slow" }) }));
  });

  it("a refused approval keeps the server's words and problems (T9)", async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({
      detail: "Your edit cannot be approved.",
      problems: [{ step_id: "release_approval", field: "steps", detail: "Your edit removes the release_approval gate." }],
    }), { status: 422, headers: { "content-type": "application/json" } }));
    const client = createBossApiClient({ baseUrl: "https://boss.test", fetchImpl });
    const refused = await client.approveWorkflowDesign("d1", { project_id: "p1", spec: { steps: [] } })
      .then(() => null, (e: unknown) => e as { status: number; message: string; body: { problems: unknown[] } });
    expect(refused?.status).toBe(422);
    expect(refused?.message).toBe("Your edit cannot be approved.");
    expect(refused?.body.problems).toHaveLength(1);
  });
});
