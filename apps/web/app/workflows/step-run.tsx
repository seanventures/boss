"use client";

/**
 * A run step's panel, led by the step's RUN rather than by the agent (operator, 2026-10-04:
 * "too much info about the agent … more information about that workflow step's run").
 *
 * - `StepDoneBy`: one line, "Done by <face> <name>, $cost, model", the step's facts under it,
 *   and the full agent card (StepSignedBy) one press away, below the facts.
 * - `stepOutput`: what the step MADE, for a person, an allow-list of human outputs; every
 *   machine field (ids, awaits, verdicts) is kept under one "Details" disclosure.
 * - `StepActivity`: the step's log as sentences, errors first, and "Step log", a deep link to
 *   the activity log scoped to this step (`?area=activity&wfr=…&step=…`).
 * - `useStepActivity`: one read of that scope, shared by the Done-by line and Activity.
 *
 * WHO is one answer (`stepActor`): the agent that ran it (the run's work record, else ran_as),
 * else who the workflow assigns it to, the very view the lane node draws, so the node, the
 * chain and this panel cannot name three different people for one step.
 */
import { WhyThisModel, type RouteRow } from "../why-this-model";
import React, { useRef, useState } from "react";
import { StepOutputChunks, type StepOutputChunk } from "./step-output-chunks";

export { StepOutputChunks, parseWriterProvenance, type StepOutputChunk } from "./step-output-chunks";

import type { Act, AvatarVariant, StepSpend } from "../../lib/agent-world-types";
import type { StepView } from "../../lib/workflow-editor-types";
import type { ActivityLog, ActivityLogItem } from "../../lib/activity-log";
import { useConsoleLive } from "../../lib/console-live";
import { fetchLogPage } from "../../lib/log-api";
import { usePolledRead } from "../../lib/log-stream";
import { LIVE_FALLBACK_MS } from "../../lib/live-stream";
import { useLive } from "../use-live";
import { clock as logClock, utcTitle } from "../../lib/log-time";
import { logHref } from "../../lib/log-url";
import { isLoopbackPreviewUrl } from "../../lib/code-tasks";
import { consoleHref } from "../url-intent";
import { humanDuration } from "../../lib/datetime";
import { INCLUDED_TIP, laneAgentOf, spendLabel, type LaneAgent } from "../agents/chain-model";
import { nameOf, RunFace } from "../agents/run-face";
import { StepSignedBy } from "../agents/step-signed-by";
import { PlaybooksInContext, RanAs } from "../step-agents-ui";
import { useIdentityVersion } from "../../lib/use-agent-identities";

/** Rows shown in the panel; the rest are one click away in the step log. */
export const STEP_ACTIVITY_ROWS = 5;

/** The activity log, scoped to one step of one workflow run. Keeps the org and project, and
 *  carries the names the panel shows, so the log says "Build, review and test, Lead Triage
 *  Inbox" rather than two ids. */
export function stepLogHref(search: string, workflowRunId: string, stepId: string,
                            names: { step?: string; run?: string } = {}): string {
  return logHref({ wfr: workflowRunId, step: stepId, step_name: names.step || null,
                   run_name: names.run || null }, search);
}

/* ── Who ─────────────────────────────────────────────────────────────────────────── */

export type StepActor = { roleKey: string | null; variant: AvatarVariant; ran: boolean; personId?: string; name?: string };

/** The one answer to "who does this step": who RAN it, else who the workflow assigns it to. */
export function stepActor(ran: LaneAgent | undefined, planned: StepView["agent"] | undefined): StepActor | null {
  // A BANK'S OWN AGENT ran the step: its record says `ext_…`, which read "Ext e9286d…" on the
  // run page (2026-11-01). The step's plan already knows its name.
  const outsideName = planned && planned.kind === "named" && (planned.role_key ?? "").startsWith("outside:")
    ? planned.label : undefined;
  if (ran) {
    const name = ran.name ?? ((ran.roleKey ?? "").startsWith("ext_") ? outsideName : undefined);
    return { roleKey: ran.roleKey, variant: ran.variant, ran: true,
             ...(ran.personId ? { personId: ran.personId } : {}), ...(name ? { name } : {}) };
  }
  if (!planned) return null;
  if (planned.kind === "named") {
    return { roleKey: planned.role_key ?? null, variant: "agent", ran: false, ...(outsideName ? { name: outsideName } : {}) };
  }
  if (planned.kind === "auto") {
    // BOSS's own deterministic code says so ("BOSS, no model"), never "Auto".
    return planned.role_key ? { roleKey: planned.role_key, variant: "agent", ran: false }
      : planned.label !== "Auto" ? { roleKey: null, variant: "boss", ran: false, name: planned.label }
      : { roleKey: null, variant: "auto", ran: false };
  }
  return { roleKey: null, variant: planned.kind === "person" ? "person" : "you", ran: false };
}

/** The name a step's actor is called by, wherever a step shows it (callsign beside role). */
export function actorName(actor: StepActor): string {
  return nameOf(actor.roleKey, actor.variant, actor.personId, actor.name).name;
}

/* ── Output ──────────────────────────────────────────────────────────────────────── */

export type OutputFact = { label: string; value: string; tip?: string; href?: string };

/** A RECORD ID IS A LINK, NEVER TEXT (rc10 tester: "Details, 11" listed `deprun_…`, `dec_…`,
 *  `chg_…` on a finished deploy step). The kinds a person can open become a named link; the
 *  rest (targets, jobs, acts) are bookkeeping the panel already names elsewhere and drop. */
const ID_LINKS: Array<[RegExp, string, (id: string) => Record<string, string>]> = [
  [/^deprun_/, "Deployment", (id) => ({ area: "infra", view: "deploys", deploy: `delivery:${id}` })],
  [/^sdep_/, "Deployment", (id) => ({ area: "infra", view: "deploys", deploy: `stack:${id}` })],
  [/^dec_/, "Decision", (id) => ({ area: "decisions", decision: id })],
  [/^chg_/, "Change set", (id) => ({ area: "infra", view: "cloud", cloud: "changes", changeset: id })],
  [/^crun_/, "Build", (id) => ({ area: "code_tasks", build: id })],
  [/^wfr_/, "Workflow run", (id) => ({ area: "delivery_workflows", wfr: id })],
  [/^sfx_/, "Self-fix", (id) => ({ area: "self_fixes", sfx: id })],
];
/** THROUGH consoleHref, so the org AND the project this run is in ride along: a bare
 *  `?area=code_tasks&build=…` reopened the build under the home project ("Can't reach BOSS"). */
const idHref = (params: Record<string, string>) =>
  consoleHref(typeof window === "undefined" ? "" : window.location.search, params);
// BOSS's own record prefixes, named: a looser shape matched words like "not_applicable".
const RECORD_ID = /^(deprun|sdep|dec|chg|crun|wfr|deptgt|job|act|rrcpt|res|agt|usr|dh|tsk|mrun|prev|qg|drun|asb|tpl|tapp|disc|mtg|sfx)_[A-Za-z0-9]+$/;
/** Lifecycle fields that describe a step IN FLIGHT. On a finished step they are stale: a
 *  succeeded deploy still said "verdict awaiting, next action approve_decision". */
const IN_FLIGHT = new Set(["await", "verdict", "awaited_status", "next_action", "waiting_on",
  "awaiting", "pending_decision"]);
const FINISHED = new Set(["succeeded", "failed", "skipped", "deadlettered", "cancelled", "completed"]);

/** WHAT A PERSON WANTS FROM A STEP'S OUTPUT, by name. An allow-list: a new engine field lands
 *  under Details until someone decides it is an output, rather than on the page by default. */
const HUMAN: Array<[string, string]> = [
  ["summary", "Summary"], ["headline", "Summary"], ["outcome", "Decision"],
  ["approved_by", "Approved by"], ["repository", "Repository"], ["repo", "Repository"],
  ["branch", "Branch"], ["head_branch", "Branch"], ["base_branch", "Base branch"],
  ["app_name", "App"], ["environment", "Environment"], ["subject", "Subject"],
  ["recipient", "Sent to"], ["to", "Sent to"], ["tickets", "Tickets"], ["findings", "Findings"],
  ["title", "Title"],
];
/** Never shown at all: who ran it is the Done-by line's; the project is the whole run's. */
// The self-fix strip (app/self-fix/strip.tsx) says these three, above the output.
const NEVER = new Set(["inputs", "ran_as", "act_id", "project_id", "capability", "tool", "status",
  "self_fix", "self_fix_skipped", "self_fix_outcome"]);
const WORDS: Record<string, string> = { auto_approval: "Automatic", approved: "Approved", rejected: "Rejected" };


/** One value as a line of text, or "" when there is nothing to say (null, empty, a null id). */
export function factText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "string") return value.trim();
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) return value.length ? `${value.length}` : "";
  if (typeof value === "object") {
    const o = value as Record<string, unknown>;
    // The first id or url that HAS a value: `{job_id: null, run_id: "mrun_…"}` is the run.
    const key = Object.keys(o).find((k) => /(^|_)(id|url)$/.test(k) && factText(o[k]) !== "");
    return key ? factText(o[key]) : "";
  }
  return String(value);
}

function sentenceOf(text: string): string {
  const first = text.split(/(?<=[.!?])\s/)[0] ?? text;
  return first.length > 90 ? `${first.slice(0, 88)}…` : first;
}

/**
 * The step's output for a person (`facts`) and everything else (`details`), each line once.
 *
 * `noteShownAbove`: on a step that did not succeed the note is its live reason and the panel
 * shows it above; on a succeeded step it is what the step has to say, so it is an output.
 */
export function stepOutput(output: Record<string, unknown> | null | undefined,
                           opts: { noteShownAbove: boolean; status?: string }): { facts: OutputFact[]; details: OutputFact[] } {
  const out = output ?? {};
  const facts: OutputFact[] = [];
  const seen = new Set<string>();
  const add = (list: OutputFact[], label: string, raw: unknown, tip?: string) => {
    const text = factText(raw);
    // A loopback address is where an app listens ON THE HOST; nobody else can open it.
    if (!text || text === "—" || isLoopbackPreviewUrl(text)) return;
    // THE SAME TEXT IS ONE FACT. `await` and `run_id` held the same crun_ on every build step.
    if (seen.has(text)) return;
    seen.add(text);
    if (RECORD_ID.test(text)) {
      const link = ID_LINKS.find(([re]) => re.test(text));
      if (!link) return;
      const [, kind, href] = link;
      list.push({ label, value: `Open ${kind.toLowerCase()}`, tip: kind, href: idHref(href(text)) });
      return;
    }
    list.push({ label, value: WORDS[text] ?? text, ...(tip ? { tip } : {}) });
  };
  const finished = FINISHED.has(String(opts.status ?? ""));
  if (!opts.noteShownAbove && typeof out.note === "string" && out.note.trim()) {
    // The first sentence, WHOLE: a finding's verdict sentence wraps (.wf-stepout-prose) instead of
    // being cut at 88 characters; the rest is the tooltip.
    add(facts, "Note", out.note.trim().split(/(?<=[.!?])\s/)[0] ?? out.note.trim(), out.note.trim());
  }
  for (const [key, label] of HUMAN) add(facts, label, out[key]);
  // A preview records its branch inside itself.
  const preview = out.preview && typeof out.preview === "object" ? out.preview as Record<string, unknown> : null;
  if (preview) { add(facts, "Branch", preview.branch); add(facts, "Repository", preview.repo); }
  const details: OutputFact[] = [];
  const human = new Set(["note", ...HUMAN.map(([k]) => k)]);
  for (const [key, value] of Object.entries(out)) {
    if (NEVER.has(key) || human.has(key)) continue;
    if (finished && IN_FLIGHT.has(key)) continue;
    add(details, key.replace(/_/g, " ").replace(/ (id|run id)$/, ""), value);
  }
  return { facts, details: details.slice(0, 12) };
}

/* ── Activity ────────────────────────────────────────────────────────────────────── */

/** The lifecycle bookkeeping every step emits, and raw process output: the step log keeps
 *  them, the panel does not. */
// `workflow.step_succeeded` too: the step's own row says it, with how long it took.
const NOISE = new Set(["workflow.step_ready", "workflow.step_leased", "workflow.step_succeeded",
  "code_task.github_plane",
  "code_task.integration_ref", "code_task.work_checkpointed"]);

const SENTENCES: Record<string, string> = {
  "workflow.step_succeeded": "Step finished",
  "workflow.step_failed": "Step failed",
  "workflow.step_skipped": "Step skipped",
  "workflow.step_waiting": "Waiting for a decision",
  "workflow.panel_waits_on_person": "Panel waiting on you",
  "workflow.spec_fallback": "Built from brief after panel stopped",
  "workflow.research_skipped": "Research skipped",
  "workflow.governed_code_task_service": "Build runner",
  "workflow.code_task_service": "Build runner",
  "workflow.meeting_service": "Agent panel",
  "workflow.workflow_capability_runner": "Workflow runner",
  "workflow.failure_owner": "Failure tracker",
  "code_task.started": "Work started",
  "code_task.branch_refreshed": "Updated the branch",
  "code_task.auto_preview_skipped": "Preview skipped",
  "code_task.auto_preview_started": "Preview is up",
  "code_task.preview_ready": "Preview is up",
  "code_task.retrospective": "Wrote the retrospective",
  "code_task.review_comments_failed": "Review comments failed",
  "code_task.quality_pass": "Passed the quality check",
  "code_task.app_serve_checked": "Checked the app serves",
  "code_task.tests_reused": "Reused the tests",
  "code_task.step_escalating": "Escalated a stuck stage",
  "code_task.completed": "Work finished",
  "code_task.failed": "Work failed",
  // Fix and redeploy (engine deploy_repair): the deploy failed for the app's reason.
  "deploy.fix_started": "Deploy failed, fixing the app",
  "deploy.redeploying": "App fixed, deploying again",
  "recovery.decided": "The step's agent decided how to recover",
  "recovery.resumed": "Recovery: running the step again",
  "boss.recommendation_recorded": "Recorded a fix for BOSS's developers",
};

const INTERNAL_SERVICE_LABELS: Record<string, string> = {
  governed_code_task_service: "Build runner",
  "governed code task service": "Build runner",
  code_task_service: "Build runner",
  "code task service": "Build runner",
  meeting_service: "Agent panel",
  "meeting service": "Agent panel",
  workflow_capability_runner: "Workflow runner",
  "workflow capability runner": "Workflow runner",
  failure_owner: "Failure tracker",
  "failure owner": "Failure tracker",
};

function cleanStepLogWords(text: string): string {
  return text.replace(
    /\b(governed_code_task_service|governed code task service|code_task_service|code task service|meeting_service|meeting service|workflow_capability_runner|workflow capability runner|failure_owner|failure owner)\b/gi,
    (m) => INTERNAL_SERVICE_LABELS[m.toLowerCase()] ?? m,
  );
}

/** Words a log line says in capitals, or in full ("Pr opened" read as a typo). */
const ACRONYMS: Record<string, string> = { pr: "PR", prs: "PRs", ci: "CI", api: "API", url: "URL", db: "database", cli: "CLI", id: "ID", ssh: "SSH", http: "HTTP", json: "JSON", yaml: "YAML" };

/** "code_task.pr_opened_with_checks_failing" → "PR opened with checks failing": an id in
 *  sentence case, its source's name dropped, acronyms kept, never Title Case Every Word. */
export function kindWords(kind: string): string {
  const parts = String(kind || "").split(".").filter(Boolean);
  const tail = parts.length > 1 ? parts.slice(1).join(" ") : parts.join(" ");
  const ws = tail.replace(/_/g, " ").trim().split(/\s+/).filter(Boolean).map((w) => ACRONYMS[w.toLowerCase()] ?? w.toLowerCase());
  if (!ws.length) return "";
  const first = ws[0];
  return [first === first.toUpperCase() ? first : first[0].toUpperCase() + first.slice(1), ...ws.slice(1)].join(" ");
}

/** A stage name a person reads, or "" for the generic ones ("model_call", "llm"): "Model call:
 *  model call failed" said the same thing twice. */
function stageWords(stage: unknown): string {
  const raw = String(stage ?? "").trim();
  if (!raw || /^(model[_ ]?call|llm|model|call|unknown)$/i.test(raw)) return "";
  return kindWords(`x.${raw}`);
}

/** The first plain clause of an error: no JSON, no "Exit code N" prefix, at most ~90 characters. */
function firstClause(text: unknown): string {
  let t = String(text ?? "").replace(/^\s*Exit code \d+\s*/i, "").split(/\n/).map((x) => x.trim()).find(Boolean) ?? "";
  const brace = t.search(/[{[]/);
  if (brace >= 0) t = t.slice(0, brace);
  t = t.replace(/[\s:;,—-]+$/, "").trim();
  return t.length > 90 ? `${t.slice(0, 89).trimEnd()}…` : t;
}

/** LINES A TOOL'S OUTPUT CARRIES THAT SAY NOTHING ABOUT THE WORK (video 2, laptop run 4): git's
 *  "warning: unable to access '.git/info/exclude': Permission denied" is about git's own files
 *  in the checkout (its cause, the exclude's mode, is fixed in the engine's sandbox), never the
 *  agent's command. Dropped before a line is chosen. */
const TOOL_NOISE = [/^\s*warning: unable to access '\.git\/[^']*': Permission denied\s*$/i];

export function withoutToolNoise(body: unknown): string {
  return String(body ?? "").split(/\r?\n/).filter((l) => !TOOL_NOISE.some((re) => re.test(l))).join("\n");
}

/** A tool's error in plain words: no `<tool_use_error>` tags, and the agent tool's "Path does not
 *  exist: X. Note: your current working directory is …" said as "no such path: X". */
export function plainToolWords(said: string): string {
  let t = String(said ?? "").replace(/<\/?tool_use_error>/gi, "").trim();
  const missing = /^(?:File |Path )?does not exist:?\s*([^\s]+?)\.?(?:\s+Note:.*|…)?$/i.exec(t)
    ?? /^Path does not exist:\s*(\S+?)\.?(?:\s.*)?$/i.exec(t);
  if (missing) t = `no such path: ${missing[1].replace(/[.…]+$/, "")}`;
  // git asked for a file at a commit that does not have it (laptop run 10: "fatal: path
  // 'config/tenants/lumen-pay.yaml' exists on disk, but not in '8cd43a99…'"): the file, in words,
  // never git's "fatal:" or a hash.
  const atCommit = /^fatal: path '([^']+)' (?:exists on disk, but not in|does not exist in) '[^']*'?/i.exec(t)
    ?? /^fatal: invalid object name '([^']+)'/i.exec(t);
  if (atCommit) t = `${atCommit[1]} is not in that commit`;
  return t.replace(/^fatal:\s*/i, "").replace(/\b[0-9a-f]{12,40}…?/g, "a commit");
}

/** What an agent's tool does, in words: "Bash" → "a shell command". */
const TOOL_WORDS: Record<string, string> = { bash: "a shell command", shell: "a shell command", read: "a file read", write: "a file write",
  edit: "a file edit", multiedit: "a file edit", grep: "a code search", glob: "a file search", webfetch: "a web fetch", websearch: "a web search" };

/** A process log's logger as a subsystem name: "db" → "Database". */
function loggerWords(logger: string): string {
  // The module, not its package path: "boss_engine.services.governed_code_task_service" read
  // "Boss engine services Build runner" (video 2, laptop run 6).
  const k = (logger.toLowerCase().split(".").pop() ?? "").trim();
  return INTERNAL_SERVICE_LABELS[k] ?? (k === "db" ? "Database" : kindWords(`x.${k}`));
}

/** A log message that is an event id with key=value fields ("code_task.fix_round_changed_nothing
 *  run=crun_5f round=1") as words ("Fix round changed nothing"); anything else, its first clause. */
function messageWords(message: unknown): string {
  const m = String(message ?? "").trim();
  const id = eventIdOf(m);
  return id ? kindWords(id) : firstClause(m);
}

function eventIdOf(message: string): string | null {
  const id = /^([a-z0-9_]+(?:\.[a-z0-9_]+)+)(?:\s+[\w.-]+=\S*)*\s*$/.exec(message);
  return id ? id[1] : null;
}

/** Process log events that read as a whole sentence on their own, with no subsystem in front. */
const PLAIN_LOG_EVENTS: Record<string, string> = {
  "code_task.fix_round_changed_nothing": "The fix round made no changes",
};

/** The diagnostic line a successful command's output carries — a compiler-style warning or a
 *  deprecation, with or without a `file:line:` lead — or null when there is none. */
export function warningLine(body: unknown): string | null {
  for (const raw of String(body ?? "").split(/\r?\n/)) {
    const line = raw.trim();
    if (/^(?:[\w./@-]+:\d+(?::\d+)?:\s*)?(?:warning|warn|deprecated|deprecation(?:warning)?)\b\s*[:\]-]?/i.test(line)
        || /\b\w*(?:Deprecation)?Warning:\s/.test(line)) {
      return line.length > 160 ? `${line.slice(0, 157)}…` : line;
    }
  }
  return null;
}

/** A log row as a sentence a person reads, or null for bookkeeping the panel leaves out. */
export function stepLogSentence(item: Pick<ActivityLogItem, "source" | "kind" | "level" | "title" | "data"> & { body?: string }): string | null {
  const data = (item.data ?? {}) as Record<string, unknown>;
  const loud = item.level === "error" || item.level === "warn";
  if (item.source === "app_log" && !loud) return null;
  if (NOISE.has(item.kind)) return null;
  if (item.kind === "code_task.pr_opened") {
    const n = factText(data.number ?? data.pull_request_number ?? data.pr_number);
    return n ? `Opened pull request #${n}` : "Opened a pull request";
  }
  if (item.source === "llm_call") {
    const stage = stageWords(data.stage ?? item.kind.replace(/^llm\./, ""));
    if (data.ok === false) {
      // The engine's one plain line (model_failures.one_line) when it gave one: what happened and
      // the fix, never "claude CLI exited 1".
      if (typeof data.said === "string" && data.said.trim()) return `${stage ? `${stage}: ` : ""}${data.said.trim()}`;
      const why = firstClause(data.error);
      return `${stage ? `${stage}: a` : "A"} model call failed${why ? ` (${why})` : ""}`;
    }
    return `${stage || "Model"}: model call`;
  }
  // AN AGENT'S TOOL CALL: only one that failed or warned is worth a line, said as what it was
  // and what it said ("Implement: a shell command failed — curl: (5) Could not resolve proxy").
  if (item.source === "agent_turn" || item.kind.startsWith("turn.")) {
    if (!loud || !item.kind.startsWith("turn.tool_result")) return null;
    const tool = String(data.tool ?? item.kind.split(".")[2] ?? "");
    const what = TOOL_WORDS[tool.toLowerCase()] ?? (tool ? `the ${tool} tool` : "a tool");
    const stage = stageWords(data.stage);
    // A COMMAND THAT SUCCEEDED is not a failure, and the words its output happens to contain
    // ("error" in a file it printed, `go vet`'s `# package config` header) are not a warning
    // (video 2, round 4: "Review panel: a shell command warned — package config"). Only a real
    // diagnostic line ("warning: …", "x.go:3:1: deprecated …") is worth a line, said as itself.
    const body = withoutToolNoise(item.body);
    const warned = item.level === "error" ? null : warningLine(body);
    if (item.level !== "error" && !warned) return null;
    const said = plainToolWords(warned ?? firstClause(body));
    const verb = item.level === "error" ? "failed" : "warned";
    const head = `${stage ? `${stage}: ` : ""}${stage ? what : what[0].toUpperCase() + what.slice(1)} ${verb}`;
    return said ? `${head} — ${said}` : head;
  }
  // A PROCESS LOG LINE: its subsystem and its own message, never "Log Db".
  if (item.source === "app_log") {
    const logger = String(data.logger ?? data.service ?? item.kind.replace(/^log\./, ""));
    const plain = PLAIN_LOG_EVENTS[eventIdOf(String(data.message ?? item.body ?? "").trim()) ?? ""];
    if (plain) return plain;
    const said = messageWords(data.message ?? item.body);
    const who = loggerWords(logger);
    return said ? cleanStepLogWords(`${who}: ${said}`) : null;
  }
  if (item.source === "workflow_step") {
    const status = String(data.status ?? "");
    const attempt = Number(data.attempt) || 0;
    const secs = Number(data.duration_seconds);
    const took = Number.isFinite(secs) && secs > 0 ? ` in ${humanDuration(secs)}` : "";
    const which = attempt > 1 ? `Attempt ${attempt}` : "Step";
    // A STEP THAT STOOD ASIDE is drawn Skipped (phaseOf); its log line says the same, with why.
    if (status === "succeeded" && data.not_applicable === true) {
      const note = messageWords(data.note);
      return note ? `${which} skipped — ${note}` : `${which} skipped`;
    }
    return status ? `${which} ${status}${took}` : null;
  }
  // The recovery agent (engine step_recovery) says each decision in its own words:
  // "Harbor: port 8000 held by this app's earlier release (helpdesk-ai) → cleaning it up…".
  // BOSS's own edits to the partner's file, said as the engine words them (input_fidelity.
  // reverted_words): "BOSS undid 1 unrequested edit to the partner's file (a quote change on
  // /v1/payments)" — the file and hunk stay under Details.
  if ((item.kind.startsWith("recovery.") || item.kind === "boss.recommendation_recorded"
       || item.kind === "code_task.unexplained_changes_reverted")
      && typeof data.sentence === "string" && data.sentence.trim()) {
    return cleanStepLogWords(data.sentence.trim());
  }
  if (SENTENCES[item.kind]) return SENTENCES[item.kind];
  // Fallback: the event's own id in sentence case ("PR opened with checks failing"), never the
  // classifier's Title Case Of Every Word.
  const flat = (t: string) => t.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  const title = (item.title || "").replace(/^(Code Task|Workflow|Log|Llm)\s+/i, "");
  // The classifier's title is often the kind in Title Case; then the kind's own words. A title
  // that says more ("Governed Code Task Service started") is kept.
  const mechanical = !title || flat(item.kind).endsWith(flat(title));
  const raw = (mechanical ? kindWords(item.kind) : title) || title;
  return raw ? cleanStepLogWords(raw) : null;
}

export type StepLogRow = { id: string; at: string; text: string; level: string; tip: string };

export type StepActivityState = {
  rows: StepLogRow[];
  loaded: boolean;
  errors: number;
  warnings: number;
  /** The model the step's work ran on, from its model calls. */
  model: string;
  /** What the step's model calls cost, in dollars, and how many there were. */
  cost: number;
  calls: number;
};

const EMPTY: StepActivityState = { rows: [], loaded: false, errors: 0, warnings: 0, model: "", cost: 0, calls: 0 };

/** The step's log as the panel shows it: sentences, bookkeeping out, repeats folded, and
 *  errors and warnings PINNED FIRST, a panel that shows five rows must never hide the error
 *  the step log has. Pure, so it is tested without a fetch. */
export function summariseStepActivity(items: ActivityLogItem[]): Omit<StepActivityState, "loaded"> {
  const calls = items.filter((i) => i.source === "llm_call");
  const model = String(calls.find((c) => typeof c.data?.model === "string" && c.data.model)?.data?.model ?? "");
  const cost = calls.reduce((sum, c) => sum + (Number(c.data?.cost_usd) || 0), 0);
  const rows: StepLogRow[] = [];
  for (const i of items) {
    if (i.level === "verbose") continue;
    const text = stepLogSentence(i);
    if (!text) continue;
    if (rows.length && rows[rows.length - 1].text === text) continue;
    rows.push({ id: i.id, at: i.createdAt, text, level: i.level, tip: i.body || i.title || text });
  }
  const loud = (r: StepLogRow) => (r.level === "error" ? 0 : r.level === "warn" ? 1 : 2);
  // Within each group, newest first by TIME: the reader merges sources, so input order alone
  // put 04:14 above 21:57 above 06:45.
  const t = (r: StepLogRow) => Date.parse(r.at) || 0;
  const ordered = rows.map((r, n) => ({ r, n }))
    .sort((a, b) => loud(a.r) - loud(b.r) || t(b.r) - t(a.r) || a.n - b.n).map((x) => x.r);
  return {
    rows: ordered, model, cost, calls: calls.length,
    errors: rows.filter((r) => r.level === "error").length,
    warnings: rows.filter((r) => r.level === "warn").length,
  };
}

/** The step's log, read in ONE bounded query (`summary=1`: the newest non-verbose rows, errors
 *  first, with the error/warn counts and the step's model calls) with its ETag, a 304 when
 *  nothing happened, and never while the console is Paused or the tab hidden. It used to page
 *  100 rows through a 50,000-row scan every 5s. While the step is live it is re-read when the
 *  live stream (BOSSAPP-1510) says this step moved (its agent's turns, its state, its output),
 *  coalesced; it polls, slowly, only while the stream is down. */
export function useStepActivity(projectId: string, workflowRunId: string | undefined, stepId: string,
                                live: boolean, version: string): StepActivityState {
  const consoleLive = useConsoleLive();
  const reload = useRef<() => void>(() => {});
  const soon = useRef<ReturnType<typeof setTimeout> | null>(null);
  const streamUp = useLive({
    enabled: live && Boolean(workflowRunId),
    sources: ["turn", "step", "output"],
    runIds: [workflowRunId],
    match: (row) => row.data.step_id === stepId,
    onRow: () => {
      if (soon.current) return;
      soon.current = setTimeout(() => { soon.current = null; reload.current(); }, 400);
    },
  });
  const read = usePolledRead<ActivityLog>({
    key: `${projectId}|${workflowRunId ?? ""}|${stepId}|${version}`,
    pollMs: live && !streamUp ? LIVE_FALLBACK_MS : null,
    paused: !consoleLive,
    enabled: Boolean(workflowRunId),
    read: async (etag, signal) => {
      const got = await fetchLogPage(projectId, { workflow_run_id: workflowRunId, step_id: stepId,
                                                  summary: 1, limit: 12 }, { etag, signal });
      if (!got.ok) return { ok: false as const, error: got.error };
      return got.data ? { ok: true as const, data: got.data, etag: got.etag }
        : { ok: true as const, notModified: true, etag: got.etag };
    },
  });
  reload.current = read.reload;
  if (!workflowRunId) return { ...EMPTY, loaded: true };
  if (!read.data) return { ...EMPTY, loaded: !read.loading };
  const summary = summariseStepActivity(read.data.items);
  return {
    ...summary,
    errors: read.data.counts?.error ?? summary.errors,
    warnings: read.data.counts?.warn ?? summary.warnings,
    model: read.data.calls?.model || summary.model,
    cost: read.data.calls ? read.data.calls.costUsd : summary.cost,
    calls: read.data.calls ? read.data.calls.count : summary.calls,
    loaded: true,
  };
}

/** `18:02`, local, as every log in the console says a time (lib/log-time); UTC in the tooltip. */
export function clock(iso: string): string {
  return logClock(iso, { seconds: false });
}

/* ── The panel's parts ───────────────────────────────────────────────────────────── */

/** Done by / Doing / Queued for / Assigned to / Skipped, from the step's own state. */
export function actorVerb(phase: string, status: string): string {
  if (phase === "skipped") return "Skipped";
  if (phase === "wait") return "Waiting on";
  if (phase === "ahead") return "Assigned to";
  if (phase === "now") return ["ready", "queued", "pending"].includes(status) ? "Queued for" : "Doing";
  // A step that failed was not "done": the run card said "Done by BOSS" over a failed smoke test.
  if (["failed", "deadlettered", "blocked"].includes(status)) return "Tried by";
  if (status === "cancelled") return "Stopped while with";
  return "Done by";
}

/** "Done by <face> <name>, $0.03, model", the step's facts, and the agent's card below them. */
export function StepDoneBy({ act, approval, output, phase, status, planned, viewer, projectId, failure,
                             question, cost, calls, model, onAsk, stepId, facts, skipped,
                             askBossTip = "Ask about this step", route = null, spend = null }: {
  act: Act | null; approval?: Act | null; output: unknown;
  /** phaseOf(step), and the raw status for Queued vs Doing. */
  phase: string; status: string;
  /** Who the workflow assigns the step to: the lane node's own view of it. */
  planned?: StepView["agent"];
  projectId: string; viewer: string; failure?: string | null; question: string;
  /** Cost and count of the step's own model calls, for when the work record has no cost. */
  cost: number; calls: number; model: string;
  onAsk(): void; stepId: string;
  /** The Ask's tooltip when no agent has the step: the caller's, since the caller owns the door
   *  (it opens the dock through openDockAbout). */
  askBossTip?: string;
  /** "Started 18:02" (local), "Attempt 2". */
  facts: string[];
  /** Why a skipped step did not apply. */
  skipped?: string;
  /** The model router's route for this step ("Why this model"), when it recorded one. */
  route?: RouteRow | null;
  /** What the step spent over every attempt it started (chain.steps), when the chain has it. */
  spend?: StepSpend | null;
}) {
  useIdentityVersion();
  const [open, setOpen] = useState(false);
  const verb = actorVerb(phase, status);
  if (phase === "skipped") {
    return (
      <div className="wf-doneby" data-testid="dw-step-doneby">
        <div className="wf-doneby-line">
          <span className="wf-doneby-verb" data-testid="dw-step-skipped">Skipped</span>
          {skipped ? <span className="wf-doneby-why" data-tip={skipped}>{sentenceOf(skipped).replace(/^Skipped:\s*/i, "")}</span> : null}
        </div>
      </div>
    );
  }
  const actor = stepActor(laneAgentOf(output, act, viewer), planned);
  const named = actor ? nameOf(actor.roleKey, actor.variant, actor.personId, actor.name) : null;
  // EVERY ATTEMPT'S SPEND. The step's own act holds none of it, the calls land on its build
  // stages and panel seats, and a retry is a new act, so the chain's per-step sum comes first.
  const spent = spend ? spend.costUsd : act?.costUsd || cost;
  const included = spend ? spend.includedUsd : act?.includedUsd ?? 0;
  // A PRICE ONLY WHERE MODELS WERE USED. A deploy a person approved made no model call, and
  // "$0.00" beside it read as a cost line that had failed to load.
  const priced = calls > 0 || spent > 0 || included > 0;
  const hasCard = !!act || !!(output && typeof output === "object" && (output as { ran_as?: unknown }).ran_as);
  return (
    <div className="wf-doneby" data-testid="dw-step-doneby">
      {actor && named ? (
        <div className="wf-doneby-line">
          <span className="wf-doneby-who">
            <span className="wf-doneby-verb">{verb}</span>
            <RunFace roleKey={actor.roleKey} variant={actor.variant} size={20} />
            <strong className="wf-doneby-name" data-testid="dw-step-doneby-name"
                    data-tip={named.role !== named.name ? named.role : undefined}>{named.name}</strong>
          </span>
          {priced || model || route ? (
            <span className="wf-doneby-facts">
              {priced ? (
                <span className="wf-doneby-fact" data-testid="dw-step-cost"
                      data-tip={[spend && spend.attempts > 1 ? `Across ${spend.attempts} attempts` : "",
                                 included > 0 ? INCLUDED_TIP : ""].filter(Boolean).join("\n") || undefined}>
                  {spendLabel(spent, included)}
                </span>
              ) : null}
              {route ? <span className="wf-doneby-fact" data-testid="dw-step-route"><WhyThisModel route={route} /></span>
                : model ? <span className="wf-doneby-fact" data-testid="dw-step-model" data-user-text>{model}</span> : null}
            </span>
          ) : null}
          <span className="wf-doneby-acts">
            {/* Always an Ask: the agent's own when an agent has the step, BOSS otherwise. */}
            <button type="button" className="wf-link" data-testid="dw-step-ask"
                    data-tip={actor.roleKey ? `Ask ${named.name} about this step` : askBossTip}
                    onClick={onAsk}>
              Ask
            </button>
            {hasCard ? (
              <button type="button" className="wf-link" aria-expanded={open} data-testid="dw-step-agent-toggle"
                      data-tip="Who did it and how it reached them" onClick={() => setOpen((o) => !o)}>
                {open ? "Hide agent" : "Agent"}
              </button>
            ) : null}
          </span>
        </div>
      ) : null}
      {facts.length ? (
        <div className="wf-step-facts" data-testid="dw-step-facts">
          {facts.map((f) => <span key={f}>{f}</span>)}
        </div>
      ) : null}
      {open ? (
        <div className="wf-doneby-card" data-testid="dw-step-agent-card">
          {act ? (
            // ONE ASK. The line above has it; the card's own would be a second, identical door.
            <StepSignedBy act={act} approval={approval} projectId={projectId} viewer={viewer}
                          failure={failure} question={question} askless />
          ) : (
            <RanAs output={output} stepId={stepId} />
          )}
          <PlaybooksInContext output={output} stepId={stepId} />
        </div>
      ) : null}
    </div>
  );
}

/** What the step made: human outputs on the page, the machine's fields under Details. */
export function StepOutputFacts({
  facts,
  details,
  chunks,
}: {
  facts: OutputFact[];
  details: OutputFact[];
  chunks?: StepOutputChunk[];
}) {
  return (
    <>
      {facts.length ? (
        <dl className="wf-stepout" data-testid="dw-step-out">
          {facts.map((f) => (
            // A finding is prose: it reads in full across the row, never cut to one line.
            <div key={`${f.label}:${f.value}`} className={f.value.length > 70 ? "wf-stepout-prose" : undefined}>
              <dt>{f.label}</dt>
              <dd data-tip={f.tip ?? f.value} data-user-text>{f.value}</dd>
            </div>
          ))}
        </dl>
      ) : null}
      {chunks && chunks.length ? <StepOutputChunks chunks={chunks} /> : null}
      {details.length ? (
        <details className="wf-stepout-details" data-testid="dw-step-details">
          <summary>Details, {details.length}</summary>
          <dl className="wf-stepout wf-stepout-mono">
            {details.map((f) => (
              <div key={`${f.label}:${f.value}`}>
                <dt>{f.label}</dt>
                <dd data-tip={f.tip ?? f.value} data-user-text>
                  {f.href ? <a className="inf-link" href={f.href}>{f.value}</a> : f.value}
                </dd>
              </div>
            ))}
          </dl>
        </details>
      ) : null}
    </>
  );
}

/** The step's log as sentences, errors first, and the way into its whole log. */
export function StepActivity({ state, href, live, settled = false, failed = false }: {
  state: StepActivityState; href: string; live: boolean;
  /** The step SUCCEEDED: what went wrong along the way was fixed by the step itself. */
  settled?: boolean;
  /** The step FAILED (or stopped the run): now its warnings are worth a count too. */
  failed?: boolean;
}) {
  const rows = state.rows.slice(0, STEP_ACTIVITY_ROWS);
  // A BUILD THAT PASSED DID NOT END IN 29 ERRORS. Failing a test before fixing it is how the
  // work is done; once the step has succeeded those are counted as recovered, in a neutral
  // voice, and red is kept for a step that is still failing or has failed. Warnings ("npm WARN
  // deprecated") are noise while a step works: they are counted only once it has failed.
  const errors = state.errors ? `${state.errors} error${state.errors === 1 ? "" : "s"}` : "";
  const loud = settled
    ? (state.errors ? `${state.errors} recovered` : "")
    : failed
      ? [errors, state.warnings ? `${state.warnings} warning${state.warnings === 1 ? "" : "s"}` : ""]
          .filter(Boolean).join(" · ")
      : errors;
  return (
    <section className="wf-step-sec" data-testid="dw-step-activity" aria-label="Activity">
      <header className="wf-step-sec-head">
        <span className="area-name">Activity</span>
        {loud ? <span className="wf-step-sec-loud" data-testid="dw-step-log-loud"
                      data-level={settled ? "recovered" : state.errors ? "error" : "warn"}
                      title={settled ? "Problems the step hit and fixed before it succeeded" : undefined}>
                  {loud}</span> : null}
        <a className="wf-link wf-step-sec-link" href={href} data-testid="dw-step-log">Step log</a>
      </header>
      {!state.loaded ? (
        <span className="wf-step-empty">Reading…</span>
      ) : rows.length ? (
        <ol className="wf-step-log">
          {rows.map((r) => (
            <li key={r.id} data-level={r.level} data-testid="dw-step-log-row">
              <time dateTime={r.at} title={utcTitle(r.at)}>{clock(r.at)}</time>
              <span className="wf-step-log-title" data-tip={r.tip} data-user-text>{r.text}</span>
            </li>
          ))}
        </ol>
      ) : (
        <span className="wf-step-empty">{live ? "Nothing logged yet" : "Nothing logged"}</span>
      )}
    </section>
  );
}

/** A titled block of the step panel (Output). */
export function StepSection({ title, testId, children, empty }: {
  title: string; testId: string; children?: React.ReactNode; empty?: string;
}) {
  return (
    <section className="wf-step-sec" data-testid={testId} aria-label={title}>
      <header className="wf-step-sec-head"><span className="area-name">{title}</span></header>
      {children ?? <span className="wf-step-empty">{empty}</span>}
    </section>
  );
}

/** "Started 18:01, Attempt 2": when it began (the reader's own local time, like every other
 *  clock in the console, see lib/log-time) and whether it is a retry. No "Z": `clock()` is
 *  local, not UTC, and a trailing "Z" mislabelled it as UTC (BOSSAPP-615). */
export function stepFacts(step: { started_at?: string | null; attempt?: number }): string[] {
  const out: string[] = [];
  if (step.started_at && clock(step.started_at)) out.push(`Started ${clock(step.started_at)}`);
  if ((step.attempt ?? 0) > 1) out.push(`Attempt ${step.attempt}`);
  return out;
}
