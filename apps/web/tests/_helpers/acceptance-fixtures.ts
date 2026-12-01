/**
 * The engine's acceptance payloads (acceptance/console.py run_view, list_findings, finding_detail;
 * acceptance/report.card_payload), as the API returns them. A fictional gateway build: every name
 * here is made up.
 */
export const RUN_ID = "wfr_7bd3aa01";
export const PROJECT_ID = "proj_gateway";
export const CHECK_ID = "acc_7f3a9c21";

const item = (n: number, id: string, text: string, status: string, evidence: string, ticket?: string) => ({
  n, id, text, status, evidence, source: "ticket", replayed: false, flaky: false,
  ticket: ticket ? { provider: "plane", key: ticket, url: `https://tracker.example/${ticket}`, state: "todo" } : null,
  finding_key: ticket ? `F-${n}` : "",
});

export const RUN_ACCEPTANCE = {
  ok: true, run_id: RUN_ID, project_id: PROJECT_ID,
  check: {
    id: CHECK_ID, verdict: "not_met", status: "completed", layer: "step", mode: "exercise",
    head_sha: "92f7785e1c0ffee", pr_url: "https://github.com/example/gateway/pull/1", created_at: "2026-12-01T10:00:00Z",
    duration_ms: 660_000, cost_usd: 0.92, engine: "claude", model: "strong", why: "",
    agent: { role: "acceptance_agent", name: "Assay" },
    banner: { accepted: false, verdict: "not_met", headline: "VERDICT: ✗ Not accepted", detail: "", diff_line: "+3 met, 1 regressed",
      counts: { met: 6, partial: 4, missing: 9, human: 2, unjudged: 0 } },
    contract: { id: "acn_1", version: 1, items_count: 21, sources: [{ kind: "ticket", ref: "GW-142", url: "https://tracker.example/GW-142" }, { kind: "prd", ref: "PRD v1", url: "" }] },
    items: [
      item(18, "AC-18", "No third-party branding anywhere", "met", "E15 grep -ri brand . → no matches (exit 1)"),
      item(15, "AC-15", "make run-staging boots the gateway; valid JWT → upstream, no token → 401", "missing", "E4 `make run-staging` → \"No rule to make target\" (exit 2)", "GW-31"),
      item(1, "AC-1", "Reverse-proxy API gateway (Go), one static binary", "missing", "no `go.mod`; `gateway/src/server.js:1` is Node", "GW-32"),
      item(9, "AC-9", "Lint rulebook of at least 20 rules", "partial", "15 rules in `lint/src/rules.js:1-324`", "GW-35"),
      item(20, "AC-20", "README reads clearly for a video", "human", "a person judges tone and clarity"),
    ],
    diff: { newly_met: ["AC-2", "AC-3", "AC-4"], regressed: ["AC-6"], still_open: [] },
    commands: [
      { id: "E4", cmd: "make run-staging", kind: "exec", exit: 2, status: null, duration_ms: 300, replay: false, refused: "", timed_out: false, method: "", url: "" },
      { id: "E15", cmd: "grep -ri brand .", kind: "exec", exit: 1, status: null, duration_ms: 90, replay: true, refused: "", timed_out: false, method: "", url: "" },
      { id: "E16", cmd: "", kind: "http", exit: null, status: 401, duration_ms: 40, replay: false, refused: "", timed_out: false, method: "GET", url: "http://localhost:8081/payments" },
    ],
  },
  pending: null,
  history: [{ id: CHECK_ID, verdict: "not_met", layer: "step", mode: "exercise", head_sha: "92f7785", created_at: "2026-12-01T10:00:00Z" }],
  flow: [
    { key: "contract", label: "Contract", detail: "21 items · GW-142 + PRD", state: "done" },
    { key: "ran", label: "Ran it", detail: "17 commands · 6 HTTP", state: "done" },
    { key: "verdict", label: "Verdict", detail: "not accepted", state: "bad" },
    { key: "tickets", label: "Tickets", detail: "6 filed · 3 merged", state: "done" },
    { key: "followup", label: "Follow-up", detail: "crun_9a1… running", state: "now", run_id: "crun_9a1b2c3d" },
  ],
  open_rows: [
    { id: "fnd_3", key: "F-3", number: 3, kind: "acceptance_gap", severity: "blocker", title: "make run-staging fails: no Makefile",
      status: "in_progress", contract_item_id: "AC-15", seen_count: 3, finders: [{ stage: "acceptance_step", label: "Acceptance", short: "AC" }, { stage: "review_code", label: "Code review", short: "CO" }],
      ticket: { provider: "plane", key: "GW-31", url: "https://tracker.example/GW-31", state: "todo" }, followup_run_id: "crun_9a1b2c3d" },
    { id: "fnd_7", key: "F-7", number: 7, kind: "review", severity: "major", title: "/readyz ignores JWKS reachability",
      status: "open", seen_count: 1, finders: [{ stage: "review_code", label: "Code review", short: "CO" }], ticket: null },
  ],
  totals: { tickets_filed: 6, merged: 3, followup: { run_id: "crun_9a1b2c3d", status: "running" } },
};

export const FINDINGS_PAGE = {
  ok: true,
  counts: { open: 11, in_followup: 6, fixed: 23, waived: 2, merged: 1, total: 43 },
  total: 3,
  items: [
    { ...RUN_ACCEPTANCE.open_rows[0], body: "make run-staging boots the gateway…", lineage_root_run_id: "crun_root" },
    { ...RUN_ACCEPTANCE.open_rows[1], body: "", lineage_root_run_id: "crun_root" },
    { id: "fnd_9", key: "F-9", number: 9, kind: "review", severity: "minor", title: "Polish: 4 items", status: "open", seen_count: 1,
      finders: [{ stage: "review_code", label: "Code review", short: "CO" }], ticket: null, lineage_root_run_id: "crun_root" },
  ],
  prs: [{ pr_url: "https://github.com/example/gateway/pull/1", number: 1, lineage: "crun_root", label: "PR #1" }],
  finders: [{ stage: "acceptance_step", label: "Acceptance", short: "AC" }, { stage: "review_code", label: "Code review", short: "CO" }],
  unfiled_gaps: 2,
};

export const FINDING_DETAIL = {
  ok: true,
  finding: { ...FINDINGS_PAGE.items[1] },
  observations: [{ stage: "review_code", label: "Code review", status_seen: "open", run_id: "crun_root", check_id: "", at: "2026-12-01T09:00:00Z" }],
  life: [
    { key: "found", label: "Found", detail: "Code review · round 1", state: "done", at: "2026-12-01T09:00:00Z" },
    { key: "merged", label: "Merged", detail: "nothing merged", state: "todo", at: "" },
    { key: "filed", label: "Filed", detail: "not filed yet", state: "todo", at: "" },
    { key: "followup", label: "Follow-up", detail: "none yet", state: "todo", at: "" },
    { key: "fixed", label: "Proven fixed", detail: "next check", state: "todo", at: "" },
  ],
};

/** A balanced-profile decision card's recommendation (the step parked on not met). */
export const CARD_REC = {
  capability: "acceptance",
  decision_options: { kind: "acceptance_decide", options: ["send_back", "accept_with_tickets", "stop"] },
  auto_rounds_done: 1, profile: "balanced",
  acceptance: {
    verdict: "not_met", accepted: false, headline: "", detail: "",
    counts: { met: 6, partial: 4, missing: 9, human: 2, unjudged: 0 },
    items: [
      ...RUN_ACCEPTANCE.check.items,
      { n: 2, id: "AC-2", text: "Hot reload keeps the last good config", status: "missing", evidence: "", ticket: null },
      { n: 3, id: "AC-3", text: "gwlint --fix writes a corrected file", status: "missing", evidence: "", ticket: null },
      { n: 4, id: "AC-4", text: "Rate limiting per tenant", status: "partial", evidence: "", ticket: null },
    ],
    items_total: 21, check_id: CHECK_ID, layer: "step", mode: "exercise", head_sha: "92f7785e1c",
    duration_ms: 660_000, cost_usd: 0.92, agent_name: "Assay",
    source_ticket: { key: "GW-142", url: "https://tracker.example/GW-142" },
    open_tickets: [
      { finding_key: "F-3", severity: "blocker", title: "make run-staging fails", ticket_key: "GW-31", ticket_url: "https://tracker.example/GW-31" },
      { finding_key: "F-1", severity: "blocker", title: "Built in Node", ticket_key: "GW-32", ticket_url: "https://tracker.example/GW-32" },
      { finding_key: "F-7", severity: "major", title: "/readyz", ticket_key: null, ticket_url: null },
    ],
    workflow_run_id: RUN_ID, pr_url: "https://github.com/example/gateway/pull/1",
  },
};
