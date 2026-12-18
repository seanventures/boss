// @vitest-environment happy-dom

/**
 * OPERATION VIGIL'S CONSOLE (BOSSAPP-1678, S6): Tasks and Health & Reports.
 *
 * The pure parts (grades, rules, region lists, settings diffs, the run view's step and lane
 * derivation), the Reliability / AI SRE fold (old links land on their tab), and the screens
 * mounted against a fake API: the catalogue, the settings with the engine's explanations, the
 * fleet overview from a run's health file.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { consoleParams } from "../app/legacy-areas";
import { AREA_ACCESS } from "../lib/identity/areas";
import { isCommunityPrimaryNavVisible } from "../lib/edition";
import {
  availText, enginesFrom, gradeOf, gradeText, keptText, lanesFor, overridesFrom, paramDoc, parseRegionInput,
  periodText, regionsInScope, reportFiles, ruleMatches, ruleText, setIn, stepsFromFiles, trafficShares,
  contentReadError, isLearningBaseline, suspectsFromReport, timezoneSuspect, pipelineNodes, stepCostWords, sourceTestWords, sourceTestUrl, validationRows, lanesFromPipeline, vigilPublishOf, skillContextFor, withSuspect,
  type SettingsRegistry, type VigilRegion,
} from "../lib/vigil";
import { definitionOf, draftProblems, scheduleCron, scheduleText, type Draft } from "../app/vigil/new-task";
import { reposFor, skillsFor } from "../app/vigil/problem-actions";
import { demoLoading, demoProgressWords, startSteps } from "../app/vigil/getting-started";
import { endedWithoutReport, failureReason, newerFailure } from "../app/vigil/failed-run";
import { editableText, proposalState } from "../app/vigil/skill-editor";
import { diffLines } from "../app/vigil/confluence";
import { countsText, heatRowsFromReport, isDryRun, latestReadable, rcaReason, sparkProps } from "../app/vigil/health-home";
import { knobProblem, laneState, reportVersions, settingsProblems, settingsServerErrors } from "../lib/vigil";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

// Permissions a test takes away (the real gate otherwise): Health's tabs each need their own.
const gates = vi.hoisted(() => ({ denied: new Set<string>() }));
vi.mock("../components/gated", async (orig) => {
  const real = await orig<typeof import("../components/gated")>();
  return { ...real, useGate: (p: Parameters<typeof real.useGate>[0], pid?: string | null) => {
    const g = real.useGate(p, pid);
    return gates.denied.has(p) ? { ...g, allowed: false } : g;
  } };
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

const region = (key: string, p: Partial<VigilRegion> = {}): VigilRegion => ({
  key, display_name: key, tier: 2, status: "active", traffic_weight: 1, groups: [], manual_fields: [], labels: {},
  source: "discovered", last_seen_at: null, updated_at: null, ...p,
});

// ── pure ─────────────────────────────────────────────────────────────────────────────────────

describe("grades", () => {
  it("are the four grades by the cutoffs, and missing data is Unknown, never good", () => {
    expect(gradeOf(96)).toBe("healthy");
    expect(gradeOf(84)).toBe("watch");
    expect(gradeOf(69)).toBe("at_risk");
    expect(gradeOf(58)).toBe("unhealthy");
    expect(gradeOf(null)).toBe("unknown");
    expect(gradeOf(Number.NaN)).toBe("unknown");
    expect(gradeOf(91, { healthy: 95, watch: 85, at_risk: 70 })).toBe("watch");
    expect(gradeText(84.4)).toBe("Watch · 84");
    expect(gradeText(null)).toBe("Unknown");
    // The engine's own grade wins (a missed availability objective capped it).
    expect(gradeText(92, "at_risk")).toBe("At risk · 92");
  });
});

describe("the region catalogue", () => {
  it("says each group rule in words", () => {
    expect(ruleText({ kind: "top_traffic", n: 6 })).toBe("top 6 by traffic");
    expect(ruleText({ kind: "regex", pattern: "^eu-" })).toBe("region =~ ^eu-");
    expect(ruleText({ kind: "label", label: "launch_wave", equals: "new" })).toBe('label launch_wave = "new"');
    expect(ruleText({ kind: "status", in: ["building"] })).toBe("status = building");
    expect(ruleText(null)).toBe("by hand");
  });

  it("previews a rule like the engine applies it", () => {
    const rs = [region("us-east-1", { traffic_weight: 14 }), region("eu-west-1", { traffic_weight: 11, labels: { geo: "eu" } }),
                region("eu-north-2", { traffic_weight: 1 }), region("me-central-2", { status: "building", traffic_weight: 0 }),
                region("old-1", { status: "retired", traffic_weight: 99 })];
    expect(ruleMatches({ kind: "regex", pattern: "^eu-" }, rs)).toEqual(["eu-west-1", "eu-north-2"]);
    expect(ruleMatches({ kind: "top_traffic", n: 2 }, rs)).toEqual(["us-east-1", "eu-west-1"]);
    expect(ruleMatches({ kind: "label", label: "geo", equals: "eu" }, rs)).toEqual(["eu-west-1"]);
    expect(ruleMatches({ kind: "status", in: ["building"] }, rs)).toEqual(["me-central-2"]);
    expect(ruleMatches({ kind: "regex", pattern: "([" }, rs)).toEqual([]);
    const share = trafficShares(rs);
    expect(share["us-east-1"]).toBeCloseTo(53.85, 1);
    expect(share["old-1"]).toBe(0);
  });

  it("reads a pasted list, a CSV with labels, and a Prometheus label_values answer", () => {
    expect(parseRegionInput("us-east-1\n\n# comment\neu-west-1\nus-east-1")).toEqual([{ key: "us-east-1" }, { key: "eu-west-1" }]);
    expect(parseRegionInput("key,display_name,geo\nus-east-1,N. Virginia,us")).toEqual([
      { key: "us-east-1", display_name: "N. Virginia", labels: { geo: "us" } }]);
    expect(parseRegionInput('{"status":"success","data":["ap-south-2","sa-east-2"]}')).toEqual([{ key: "ap-south-2" }, { key: "sa-east-2" }]);
    expect(parseRegionInput('[{"key":"x-1","display_name":"X"}]')).toEqual([{ key: "x-1", display_name: "X" }]);
  });
});

describe("settings", () => {
  it("saves only what differs from the shipped defaults", () => {
    const defaults = { sensitivity: 4, false_positives: { fdr_q: 0.02, ensemble: "primary+1" },
                       detectors: { latency: { enabled: ["latency", "pelt"], params: { latency: { min_rel: 0.2 } } } } };
    let edited = setIn(defaults, "sensitivity", 6);
    edited = setIn(edited, "detectors.latency.params.latency.min_rel", 0.3);
    edited = setIn(edited, "detectors.latency.enabled", ["latency"]);
    expect(defaults.sensitivity).toBe(4); // never mutated
    expect(overridesFrom(defaults, edited)).toEqual({
      sensitivity: 6, detectors: { latency: { enabled: ["latency"], params: { latency: { min_rel: 0.3 } } } } });
    expect(overridesFrom(defaults, defaults)).toEqual({});
  });

  it("finds a parameter's explanation under the store's name or S2's", () => {
    const reg = { aliases: { baseline_how: { min_dur: "min_dur_s" } },
                  detectors: { baseline_how: { doc: "d", params: { min_dur_s: { doc: "Windows shorter than this are dropped" }, weeks: { doc: "w" } } } } } as unknown as SettingsRegistry;
    expect(paramDoc(reg, "baseline_how", "min_dur")?.doc).toMatch(/dropped/);
    expect(paramDoc(reg, "baseline_how", "weeks")?.doc).toBe("w");
    expect(paramDoc(reg, "nope", "x")).toBeNull();
  });

  it("offers the engines Vigil's agents can run on, with the models each lists", () => {
    const answer = { engines: [
      { engine: "codex", kind: "cli", verified: true, description: "OpenAI Codex CLI", models: ["gpt-5-codex", null], models_listed: true },
      { engine: "claude_code", kind: "cli", verified: false, description: "", models: [], models_listed: false }] };
    expect(enginesFrom(answer)).toEqual([
      { engine: "codex", label: "codex", working: true, models: ["gpt-5-codex"], description: "OpenAI Codex CLI", listed: true, cli: true },
      { engine: "claude_code", label: "claude_code", working: false, models: [], description: "", listed: false, cli: true }]);
    expect(enginesFrom(null)).toEqual([]);
    // Ready (connected or signed in here) wins over the registry's "verified" flag (S5 D-13).
    expect(enginesFrom({ engines: [{ engine: "codex", verified: false, ready: true, models: [] }] })[0].working).toBe(true);
    expect(enginesFrom({ engines: [{ engine: "codex", verified: true, ready: false, models: [] }] })[0].working).toBe(false);
  });
});

describe("runs", () => {
  const files = ["scope.json", "collect/us-east-1/latency.parquet", "collect/eu-west-1/latency.parquet", "coverage/ap-south-2.json",
                 "findings.jsonl", "problems.json", "health.json", "report/v1.html", "report/v2.html", "report/v1.json"];

  it("reads each step's state from the files the run wrote", () => {
    const done = stepsFromFiles(files, "complete");
    expect(done.map((s) => s.state)).toEqual(["done", "done", "done", "done", "todo", "done", "todo"]);
    expect(done.find((s) => s.key === "render")?.files).toHaveLength(3);
    const running = stepsFromFiles(["scope.json"], "running");
    expect(running.slice(0, 3).map((s) => s.state)).toEqual(["done", "running", "todo"]);
    expect(stepsFromFiles(["scope.json"], "failed")[1].state).toBe("failed");
    expect(reportFiles({ files: files.map((path) => ({ path, bytes: 1, sha256: "x" })) }, "html")).toEqual(["report/v2.html", "report/v1.html"]);
  });

  it("draws one lane per group in tier order, a region not collected in red", () => {
    const inScope = regionsInScope({ regions: [{ key: "us-east-1", tier: 0, groups: ["Highest traffic"] }, "eu-west-1", "ap-south-2", "ca-west-1"] }, files,
      [region("eu-west-1", { tier: 0, groups: ["Highest traffic", "EU"] }), region("ap-south-2", { groups: ["All other regions"] }), region("ca-west-1", { groups: ["All other regions"] })]);
    const lanes = lanesFor(inScope, files, { "Highest traffic": 0, EU: 1, "All other regions": 2 }, "complete");
    expect(lanes.map((l) => l.name)).toEqual(["Highest traffic", "All other regions"]);
    expect(lanes[0].regions.map((r) => r.state)).toEqual(["done", "done"]);
    expect(lanes[1].regions).toEqual([{ key: "ap-south-2", state: "failed" }, { key: "ca-west-1", state: "failed" }]);
    const live = lanesFor(inScope, files, { "Highest traffic": 0, "All other regions": 2 }, "running", 1);
    expect(live[1].regions.map((r) => r.state)).toEqual(["failed", "running"]);
  });

  it("says the period, retention and availability in words", () => {
    expect(periodText("2026-12-01T00:00:00Z", "2026-12-08T00:00:00Z")).toBe("Dec 1–7");
    expect(periodText("2026-12-28T00:00:00Z", "2027-01-04T00:00:00Z")).toBe("Dec 28 – Jan 3");
    expect(keptText({ expires_at: "2026-12-29T07:00:00Z", legal_hold: false, tombstone: null })).toBe("kept until Dec 29");
    expect(keptText({ expires_at: null, legal_hold: false, tombstone: { deleted_at: "2026-12-29T00:00:00Z", by: "retention" } }))
      .toBe("deleted on Dec 29 by retention");
    expect(availText(0.99934)).toBe("99.93%");
    expect(availText(null)).toBe("—");
  });

  it("lands on the newest report it can still read", () => {
    const r = (run_id: string, status: string, available = true) => ({ run_id, status, available, task_id: "vt_1" }) as never;
    expect(latestReadable([r("a", "running"), r("b", "complete", false), r("c", "complete")])).toMatchObject({ run_id: "c" });
    expect(latestReadable([])).toBeNull();
  });

  it("puts each group's regions under it, worst first, and a region in no group last", () => {
    const g = (name: string, score: number | null, regions: string[], tier = 0) => ({ name, grade: "", score, availability: null,
      worst_region: null, availability_data: null, availability_control: null, regions, why: [], partial: false, tier });
    const r = (region: string, score: number | null) => ({ region, grade: "", score, availability: null, tier: 0, groups: [], why: [] });
    const rows = heatRowsFromReport({
      groups: [g("Highest traffic", 58, ["us-east-1", "eu-west-1"])], regions: [r("us-east-1", 76), r("eu-west-1", 58), r("lone-1", null)],
      heatmap: { days: ["2026-12-01", "2026-12-02"], rows: [{ region: "eu-west-1", tier: 0, groups: [], cells: [
        { day: "2026-12-01", grade: "Healthy", score: 95 }, { day: "2026-12-02", grade: "Unhealthy", score: 41 }] }] } });
    expect(rows.map((x) => `${x.group ? "G" : ""}${x.name}`)).toEqual(["GHighest traffic · priority 0", "eu-west-1", "us-east-1", "GNo group", "lone-1"]);
    expect(rows[1].days).toEqual([95, 41]);
    // A region with no day cells is grey every day, never green.
    expect(rows[2].days).toEqual([null, null]);
    expect(rows[0].days).toEqual([]);
  });

  it("draws a report sparkline's window at the samples it covers, and says the counts in words", () => {
    expect(sparkProps({ finding_id: "f", t: [0, 300, 600, 900], v: [1, 2, 9, 3], band_lo: [0, 0, 0, 0], band_hi: [3, 3, 3, 3],
                        window: [300, 600], unit: null, signal: "rss" })?.window).toEqual([1, 2]);
    expect(sparkProps(null)).toBeNull();
    expect(countsText({ problems_new: 3, pattern_shifts: 1, rejected: 0, report_version: 2 })).toBe("3 new problems · 1 pattern shifts");
    expect(countsText({})).toBe("nothing found");
    expect(isDryRun({ task_id: "vt_1-dry" })).toBe(true);
  });
});

describe("what the engine doubts", () => {
  it("says a suspect timezone in words, with the zone or offset it suggests", () => {
    expect(timezoneSuspect({ timezone: "UTC", timezone_suspect: null })).toBeNull();
    expect(timezoneSuspect({ timezone: "UTC", timezone_suspect: true })?.text).toMatch(/does not peak when UTC/);
    const both = timezoneSuspect({ timezone: "UTC", timezone_suspect: { suggested_timezone: "Asia/Kolkata", suggested_offset: 5.5 } });
    expect(both).toEqual({ text: "Its traffic peaks look shifted: suggested Asia/Kolkata (+5:30h from UTC).", suggest: "Asia/Kolkata",
                          short: "Asia/Kolkata" });
    expect(timezoneSuspect({ timezone: "UTC", timezone_suspect: { suggested_offset_h: -5 } })?.short).toBe("UTC-5");
    expect(timezoneSuspect({ timezone: "Europe/Dublin", timezone_suspect: { offset_h: -3 } })?.text).toContain("-3h from Europe/Dublin");
    expect(timezoneSuspect({ timezone: null, timezone_suspect: { suggested_offset: "+05:00" } })?.suggest).toBeNull();
  });

  it("reads the report's structured timezone_suspect notices into the region, and stops once the region has a zone", () => {
    // report.py "notices" (S4 pipeline._notice): structured, no text parsing.
    const doc = { notices: [
      { kind: "timezone_suspect", region: "ap-south-1", suggested_timezone: "Asia/Kolkata", suggested_offset_h: 5.5, gain: 0.4 },
      { kind: "timezone_suspect", region: "ap-east-1", suggested_offset_h: 8 },
      { kind: "something_else", region: "eu-west-1" },
    ] } as never;
    const suspects = suspectsFromReport(doc);
    expect(suspects).toEqual({ "ap-south-1": { suggested_timezone: "Asia/Kolkata", suggested_offset_h: 5.5 },
                               "ap-east-1": { suggested_timezone: null, suggested_offset_h: 8 } });
    expect(suspectsFromReport({} as never)).toEqual({});
    expect(timezoneSuspect(withSuspect({ key: "ap-south-1", timezone: "UTC", timezone_suspect: null }, suspects))?.suggest).toBe("Asia/Kolkata");
    expect(withSuspect({ key: "ap-south-1", timezone: "Asia/Kolkata", timezone_suspect: null }, suspects).timezone_suspect).toBeNull();
    expect(timezoneSuspect({ timezone: "UTC", timezone_suspect: { suggested_offset_h: -3 } })?.text).toContain("-3h from UTC");
  });

  it("says what a source Test read, and tests a source at its own route", () => {
    expect(sourceTestWords({ ok: true, query: "count(up)", series: 3, points: 1800 }))
      .toBe("3 series · 1,800 points in the last hour (count(up))");
    expect(sourceTestUrl("vs_a/b")).toBe("/v1/vigil/sources/vs_a%2Fb/test");
    expect(sourceTestWords({ ok: true, query: "count(up)", series: 1, points: 60, fell_back: "fell back to count(up): no value for $cluster" }))
      .toBe("1 series · 60 points in the last hour (count(up)) · fell back to count(up): no value for $cluster");
  });

  it("draws S4's pipeline view: time, tokens and cost per step, and lanes while the run writes", () => {
    const pv = { steps: [
      { step_id: "learn", kind: "x", status: "pending", started_at: null, completed_at: null, duration_s: 0.2, tokens: 0, cost_usd: 0, attempts: 0, items: 0, last_error: null },
      { step_id: "scope", kind: "x", status: "completed", started_at: null, completed_at: null, duration_s: 3, tokens: 0, cost_usd: 0, attempts: 1, items: 1, last_error: null },
      { step_id: "collect_region", kind: "x", status: "running", started_at: null, completed_at: null, duration_s: 250, tokens: 0, cost_usd: 0, attempts: 1, items: 3, last_error: null },
      { step_id: "validate", kind: "x", status: "completed", started_at: null, completed_at: null, duration_s: 12, tokens: 2400, cost_usd: 0.031, attempts: 2, items: 1, last_error: null },
    ], lanes: [
      { region: "us-east-1", tier: 0, index: 0, status: "done", series: 10, findings: 1, reason: null, seconds: 30 },
      { region: "eu-west-1", tier: 2, index: 1, status: "running", series: null, findings: null, reason: null, seconds: null },
      { region: "ap-south-1", tier: 2, index: 2, status: "queued", series: null, findings: null, reason: null, seconds: null },
    ] } as never;
    const nodes = pipelineNodes(pv);
    expect(nodes.map((n) => [n.name, n.state, n.meta])).toEqual([["Scope", "done", "3 s"], ["Collect + Detect", "running", "4 m 10 s"], ["Validate", "done", "12 s"], ["Learn", "todo", "<1 s"]]);
    expect(nodes[1].count).toBe("1 / 3 finished · 1 active");
    expect(nodes[2].tok).toBe("2.4k tok · $0.03");
    // Per step from the run's counts (every attempt): calls, tokens and dollars; none says so.
    const costed = pipelineNodes({ ...(pv as object), counts: {
      step_validate_calls: 1, step_validate_tokens_in: 3000, step_validate_tokens_out: 200, step_validate_usd: 0.21,
      step_scope_calls: 0, step_scope_tokens_in: 0, step_scope_tokens_out: 0, step_scope_usd: 0 } } as never);
    expect(costed.find((n) => n.key === "scope")?.tok).toBe("0 agent calls · statistics only");
    expect(stepCostWords(1, 3200, 0.21)).toBe("1 agent call · 3.2k tokens · $0.21");
    expect(stepCostWords(3, 900, 1.5)).toBe("3 agent calls · 900 tokens · $1.50");
    // The API names a finished lane "collected" or "not_collected"; both count as done.
    const finishedRun = { steps: [{ step_id: "collect_region", kind: "x", status: "completed", started_at: null, completed_at: null, duration_s: 210, tokens: 0, cost_usd: 0, attempts: 12, items: 12, last_error: null }],
      lanes: ["collected", "collected", "not_collected"].map((status, index) => ({ region: `r${index}`, tier: 0, index, status, series: 1, findings: 0, reason: null, seconds: 60 })) } as never;
    expect(pipelineNodes(finishedRun)[0].count).toBe("3 / 3 finished");
    expect(pipelineNodes(finishedRun)[0].meta).toBe("3 m 30 s");
    const lanes = lanesFromPipeline((pv as { lanes: never }).lanes, [], {});
    expect(lanes.map((l) => [l.name, l.regions.map((r) => r.state)])).toEqual([["Priority 0", ["done"]], ["Priority 2", ["running", "queued"]]]);
    expect(vigilPublishOf({ vigil_run_id: "vr_1", consent_id: "ccn_1" })).toEqual({ runId: "vr_1", consentId: "ccn_1" });
    expect(vigilPublishOf({ consent_id: "ccn_1" })).toBeNull();
  });

  it("shows one validation row per check with its real result, not one per finding", () => {
    const f = (region: string, results: string[]) => ({ region, checks: ["requery", "peers"].map((check, i) => ({ check, result: results[i], detail: `${check} ${region}` })) });
    const rows = validationRows({ findings: [f("a", ["agree", "skipped"]), f("b", ["disagree", "skipped"]), f("c", ["agree", "skipped"])] } as never);
    expect(rows.map((r) => [r.label, r.result, r.word, r.regions])).toEqual([
      ["Re-query", "disagree", "disagrees (1 of 3)", ["b"]], ["Peers", "skipped", "skipped", []]]);
    const fromReport = validationRows({ findings: [], validation: [{ check: "coverage", result: "agree", ok: true, agree: 2, disagree: 0, skipped: 0, detail: "", regions: [] }] } as never);
    expect(fromReport.map((r) => [r.label, r.word])).toEqual([["Coverage", "agrees (2)"]]);
  });

  it("marks a finding from a series still learning its baseline", () => {
    expect(isLearningBaseline({ notes: ["learning baseline: under 3 days of history, so only hard rules run"] })).toBe(true);
    expect(isLearningBaseline({ learning_baseline: true })).toBe(true);
    expect(isLearningBaseline({ notes: ["counter reset handled"] })).toBe(false);
  });

  it("says why run content would not open, and treats a hidden run as not there", () => {
    expect(contentReadError(403, "forbidden")).toMatch(/run content access/);
    expect(contentReadError(404, "no such run")).toBeNull();
    expect(contentReadError(null, null)).toBeNull();
    expect(contentReadError(500, "boom")).toBe("boom");
  });
});

describe("a task's schedule", () => {
  it("is said in words and kept as a cron", () => {
    const s = { kind: "weekly" as const, time: "07:00", day: 0, tz: "Europe/London" };
    expect(scheduleText(s)).toBe("Mondays 07:00 · Europe/London");
    expect(scheduleCron(s)).toBe("0 7 * * 1");
    expect(scheduleCron({ ...s, kind: "daily", time: "06:30" })).toBe("30 6 * * *");
    expect(scheduleCron({ ...s, kind: "on_demand" })).toBeNull();
  });
});

describe("New task", () => {
  const draft = (p: Partial<Draft> = {}): Draft => ({
    name: "Checkout weekly", purpose: "", dashboard: "", sourceId: "vs_1",
    signalSet: { id: "vss_1", name: "Checkout SLO", source_id: "vs_1", dashboard_uid: null, imported_from: "upload", region_variable: "region",
                 region_label: "region", version: 1, signal_count: 5, updated_at: null },
    selector: { groups: ["Highest traffic"], exclude: ["ap-east-2"] }, schedule: { kind: "weekly", time: "07:30", day: 0, tz: "Europe/London" },
    confluence: false, confluenceSpace: "", confluenceTitle: "", retentionDays: null, budget: 6, periodDays: 7, skills: [], taskId: null, taskVersion: null, ...p,
  });

  it("sends S4 the task definition it validates", () => {
    expect(definitionOf(draft())).toEqual({
      name: "Checkout weekly", description: "", signal_set_id: "vss_1", signal_set_ids: ["vss_1"], source_id: "vs_1",
      region_selector: { groups: ["Highest traffic"], exclude: ["ap-east-2"] }, health_model: { standard: true, skills: [] }, period: { days: 7 },
      outputs: { internal: true, confluence: null }, retention_days: null, budget_usd: 6, run_as: "service",
      approval: { publish: "auto" }, schedule: { cadence: "weekly", hour: 7, minute: 30, weekday: 0, timezone: "Europe/London" } });
    // Confluence is always approved by a person.
    const conf = definitionOf(draft({ confluence: true, confluenceSpace: "SRE" }));
    expect(conf.outputs?.confluence).toEqual({ space: "SRE" });
    expect(conf.approval).toEqual({ publish: "person" });
    expect(definitionOf(draft({ schedule: { kind: "on_demand", time: "07:00", day: 0, tz: "UTC" } })).schedule).toBeNull();
    // Several dashboards in one task: the primary first, then the others, each once.
    expect(definitionOf(draft({ extraSets: ["vss_2", "vss_1", "vss_3"] })).signal_set_ids).toEqual(["vss_1", "vss_2", "vss_3"]);
  });

  it("says what still stops the task being made", () => {
    expect(draftProblems(draft())).toEqual([]);
    expect(draftProblems(draft({ sourceId: "", signalSet: null, selector: { groups: [] }, confluence: true }))).toEqual([
      "Pick the metric source (step 2).", "Import a dashboard or pick a signal set (step 2).", "Pick the regions (step 3).",
      "Name the Confluence space (step 7)."]);
  });
});

describe("the rail", () => {
  it("has Tasks and Health & Reports on by default, read with vigil:read", () => {
    expect(isCommunityPrimaryNavVisible("tasks")).toBe(true);
    expect(isCommunityPrimaryNavVisible("health")).toBe(true);
    expect(isCommunityPrimaryNavVisible("reliability")).toBe(false);
    expect(isCommunityPrimaryNavVisible("ai-sre")).toBe(false);
    expect(AREA_ACCESS.tasks).toEqual({ permission: "vigil:read" });
    // Reliability's old readers keep Health & Reports (its Incidents and AI SRE tabs) without vigil:read.
    expect(AREA_ACCESS.health).toEqual({ permission: "vigil:read", alsoBy: ["reliability:read"] });
  });

  it("sends Reliability and AI SRE links to their tab in Health & Reports, keeping the rest", () => {
    const rel = consoleParams(new URLSearchParams("org=o1&project_id=p1&area=reliability"));
    expect(rel.changed).toBe(true);
    expect(Object.fromEntries(rel.params)).toEqual({ org: "o1", project_id: "p1", area: "health", view: "incidents" });
    expect(consoleParams(new URLSearchParams("area=ai-sre")).params.get("view")).toBe("sre");
    expect(consoleParams(new URLSearchParams("area=AI SRE")).params.get("area")).toBe("health");
    expect(consoleParams(new URLSearchParams("area=Health %26 Reports")).params.get("area")).toBe("health");
    expect(consoleParams(new URLSearchParams("area=health")).changed).toBe(false);
    expect(consoleParams(new URLSearchParams("area=tasks")).changed).toBe(false);
  });
});

// ── mounted against a fake API ───────────────────────────────────────────────────────────────

type Call = { url: string; method: string; body: unknown };
let calls: Call[] = [];
let routes: Record<string, unknown> = {};
let root: Root | null = null;
let host: HTMLDivElement;

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

beforeEach(() => {
  calls = [];
  routes = {};
  host = document.createElement("div");
  document.body.appendChild(host);
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : null });
    const path = url.replace(/^https?:\/\/[^/]+/, "");
    const key = `${method} ${path.split("?")[0]}`;
    if (key in routes) return json(routes[key]);
    if (path.split("?")[0] in routes && method === "GET") return json(routes[path.split("?")[0]]);
    return json({ detail: "not found" }, 404);
  }));
});

afterEach(async () => {
  await act(async () => { root?.unmount(); });
  root = null;
  host.remove();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

async function mount(el: React.ReactElement) {
  root = createRoot(host);
  await act(async () => { root!.render(el); });
  for (let i = 0; i < 8; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
}

describe("Regions", () => {
  it("lists the catalogue with groups, tiers, traffic share and status, and the group rules in words", async () => {
    routes["/v1/vigil/regions"] = { regions: [
      region("us-east-1", { tier: 0, traffic_weight: 3, groups: ["Highest traffic", "US"] }),
      region("me-central-2", { tier: 3, traffic_weight: 0, status: "building", groups: ["Build-out"] }),
      region("ap-east-2", { traffic_weight: 1, status: "draining" }),
      region("ap-south-2", { traffic_weight: 0, timezone: "UTC", timezone_suspect: { suggested_timezone: "Asia/Kolkata", suggested_offset: 5.5 } })] };
    routes["/v1/vigil/groups"] = { groups: [
      { name: "Highest traffic", tier: 0, restricted: false, rule: { kind: "top_traffic", n: 6 }, sort: 0, updated_at: null },
      { name: "Restricted", tier: 1, restricted: true, rule: { kind: "regex", pattern: "gov|restricted" }, sort: 1, updated_at: null }] };
    const { RegionsTab } = await import("../app/vigil/regions");
    await mount(<RegionsTab />);
    expect(host.querySelector('[data-testid="vg-regions-count"]')?.textContent).toBe("4 regions · 2 groups");
    const doubt = host.querySelector('[data-testid="vg-tz-suspect-ap-south-2"]');
    expect(doubt?.textContent).toBe("Timezone? Asia/Kolkata");
    expect(doubt?.getAttribute("title")).toContain("+5:30h from UTC");
    expect(host.querySelector('[data-testid="vg-region-us-east-1"]')?.textContent).toContain("UTC");
    const row = host.querySelector('[data-testid="vg-region-us-east-1"]')?.textContent ?? "";
    expect(row).toContain("Highest traffic");
    expect(row).toContain("0 Critical");
    expect(row).toContain("75.0%");
    expect(host.querySelector('[data-testid="vg-region-me-central-2"]')?.textContent).toContain("Building");
    const rules = host.querySelector('[data-testid="vg-group-rules"]')?.textContent ?? "";
    expect(rules).toContain("top 6 by traffic");
    expect(rules).toContain("Restricted view");
    // Every action is a styled button with an icon.
    for (const id of ["vg-discover", "vg-import-csv", "vg-add-rule", "vg-apply-rules"]) {
      const b = host.querySelector(`[data-testid="${id}"]`);
      expect(b?.className, id).toMatch(/\bbutton\b/);
      expect(b?.querySelector("svg"), id).not.toBeNull();
    }
  });

  it("discovers regions the import way: read, confirm the pre-picked chips, one button", async () => {
    routes["/v1/vigil/regions"] = { regions: [region("us-east-1")] };
    routes["/v1/vigil/groups"] = { groups: [] };
    routes["POST /v1/vigil/regions/discover"] = { added: ["eu-west-1"], seen: 1, invalid: 0, rules: { changed: 0, regions: [] } };
    const { RegionsTab } = await import("../app/vigil/regions");
    await mount(<RegionsTab />);
    await act(async () => { (host.querySelector('[data-testid="vg-discover"]') as HTMLButtonElement).click(); });
    const input = document.querySelector('[data-testid="vg-add-input"]') as HTMLTextAreaElement;
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      set.call(input, '{"status":"success","data":["us-east-1","eu-west-1","bad key"]}');
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { (document.querySelector('[data-testid="vg-add-read"]') as HTMLButtonElement).click(); });
    const preview = document.querySelector('[data-testid="vg-add-preview"]')?.textContent ?? "";
    expect(preview).toContain("1 new");
    expect(preview).toContain("1 not a valid key");
    expect((document.querySelector('[data-testid="vg-add-chip-bad key"]') as HTMLButtonElement).disabled).toBe(true);
    await act(async () => { (document.querySelector('[data-testid="vg-add-confirm"]') as HTMLButtonElement).click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    const sent = calls.find((c) => c.method === "POST" && c.url.includes("/regions/discover"));
    // v1.5.3: new regions go into a new group for the day unless the person picks another place.
    expect(sent?.body).toEqual({ values: [{ key: "us-east-1" }, { key: "eu-west-1" }], into: { new_group: expect.stringMatching(/^Discovered \d{4}-\d{2}-\d{2}$/) } });
    expect(document.querySelector('[data-testid="vg-add-result"]')?.textContent).toContain("1 new region added");
  });
});

describe("Vigil settings", () => {
  const det = (enabled: boolean, params: Record<string, number>) => ({ enabled, params });
  const defaults = {
    detectors: { latency: { baseline_how: det(false, { weeks: 4, min_dur_s: 900 }), latency: det(true, { min_rel: 0.2 }), peers: det(true, { z: 4 }) },
                 availability: { baseline_how: det(true, { weeks: 4, min_dur_s: 900 }), peers: det(true, { z: 4 }) } },
    sensitivity: 4, fdr_q: 0.02, ensemble: "primary+1", hard_rules: true,
    tiers: { "0": { sensitivity: 5, min_dur_s: 600 }, "1": { sensitivity: 4.5, min_dur_s: 900 } },
    health: { weights: { availability: 0.5, latency: 0.2, errors: 0.15, saturation: 0.1, anomaly: 0.05 },
              grades: { healthy: 90, watch: 75, at_risk: 60 }, availability_cap: 69, availability_target: 0.999,
              error_slo: 0.999, latency_share_target: 0.99 },
    validator: { engine: "claude_code", model: "", adjudicate: true },
    root_cause: { engine: "claude_code", model: "", auto_severity: 80, max_per_run: 3, budget_usd: 5 },
    retention: { default_days: 21, ceiling_days: 90 }, parallelism: { cap: 12, cpu_reserve: 1 },
    group: { tau_s: 600, ongoing_gap_s: 3600, match_jaccard: 0.5 }, sources: { allowed_hosts: [] }, series_overrides: [],
  };
  const registry = {
    knobs: {
      sensitivity: { label: "Sensitivity", doc: "One knob for how readily Vigil calls something an anomaly." },
      "root_cause.engine": { label: "Root-cause engine", doc: "Set it apart from validation, for example Codex." },
      "root_cause.model": { label: "Root-cause model", doc: "The model that engine uses." },
      ensemble: { label: "Detectors that must agree", doc: "How many must vote.",
                  options: { "primary+1": "Main and one other.", any: "Any one.", majority: "More than half." } },
      "tiers.min_dur_s": { label: "Minimum duration", doc: "Shorter windows are dropped as blips, for this tier." },
    },
    kinds: { latency: "How long requests take.", availability: "Is it up." }, aliases: {},
    ensembles: ["primary+1", "any", "majority"], retention_hard_max_days: 90,
    detectors: { baseline_how: { doc: "Same time of week.", params: { min_dur_s: { default: 900, lo: 0, hi: 86400, unit: "seconds", doc: "Windows shorter than this are dropped as blips.", integer: false } } },
                 latency: { doc: "Latency.", params: { min_rel: { default: 0.2, lo: 0, hi: 10, unit: "fraction", doc: "At least this much above normal.", integer: false } } },
                 peers: { doc: "Peers.", params: {} } },
    kind_detectors: {}, kind_primary: { latency: "latency" },
  };

  it("explains each knob in the engine's words and saves only the changes, at the version it read", async () => {
    routes["/v1/vigil/settings"] = { effective: defaults, defaults, org: { version: 3, settings: {}, updated_by: "ana", updated_at: "2026-12-10T10:00:00Z" } };
    routes["/v1/vigil/settings/registry"] = registry;
    routes["/v1/vigil/engines"] = { engines: [
      { engine: "claude_code", kind: "cli", verified: true, description: "", models: ["opus"], models_listed: true },
      { engine: "codex", kind: "cli", verified: true, description: "", models: ["gpt-5-codex"], models_listed: true }] };
    routes["PUT /v1/vigil/settings"] = { org: { version: 4, settings: {} }, effective: defaults };
    const { SettingsTab } = await import("../app/vigil/settings");
    await mount(<SettingsTab projectId="p1" />);
    const page = host.textContent ?? "";
    expect(page).toContain("One knob for how readily Vigil calls something an anomaly.");
    expect(page).toContain("Set it apart from validation, for example Codex.");
    // A running detector's parameters carry S2's explanation; an off one shows no fields.
    expect(host.querySelector('[data-testid="vg-param-availability-baseline_how-min_dur_s"]')?.textContent).toContain("dropped as blips");
    await act(async () => { (host.querySelector('[data-testid="vg-kind-latency"]') as HTMLButtonElement).click(); });
    expect(host.querySelector('[data-testid="vg-param-latency-latency-min_rel"]')?.textContent).toContain("above normal");
    expect(host.querySelector('[data-testid="vg-param-latency-baseline_how-weeks"]')).toBeNull();
    // Root cause on Codex with a model it lists, apart from global routing.
    const engine = host.querySelector('[data-testid="vg-in-root_cause-engine"]') as HTMLButtonElement;
    await act(async () => { engine.click(); });
    const options = [...document.querySelectorAll<HTMLButtonElement>('[data-testid="vg-in-root_cause-engine-opt"]')];
    expect(options.map((o) => o.dataset.value)).toEqual(["claude_code", "codex"]);
    await act(async () => { options.find((o) => o.dataset.value === "codex")!.click(); });
    expect(engine.dataset.value).toBe("codex");
    const model = host.querySelector('[data-testid="vg-in-root_cause-model"]') as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(model, "gpt-5-codex");
      model.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => { (host.querySelector('[data-testid="vg-in-ensemble-majority"]') as HTMLButtonElement).click(); });
    // Tier 0 minimum duration: tiers are saved whole.
    const tier0 = host.querySelector('[aria-label="Priority 0 minimum duration in seconds"]') as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(tier0, "300");
      tier0.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(host.querySelector('[data-testid="vg-settings-savebar"]')?.textContent).toContain("4 changes");
    await act(async () => { (host.querySelector('[data-testid="vg-settings-save"]') as HTMLButtonElement).click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    const put = calls.find((c) => c.method === "PUT" && c.url.includes("/v1/vigil/settings"));
    expect(put?.body).toEqual({ expected_version: 3, settings: {
      ensemble: "majority", root_cause: { engine: "codex", model: "gpt-5-codex" },
      tiers: { "0": { sensitivity: 5, min_dur_s: 300 }, "1": { sensitivity: 4.5, min_dur_s: 900 } } } });
  });

  it("types a list knob (holidays) comma by comma and saves it as a list", async () => {
    routes["/v1/vigil/settings"] = { effective: defaults, defaults, org: { version: 1, settings: {}, updated_by: null, updated_at: null } };
    routes["/v1/vigil/settings/registry"] = registry;
    routes["/v1/vigil/engines"] = { engines: [] };
    routes["PUT /v1/vigil/settings"] = { org: { version: 2, settings: {} }, effective: defaults };
    const { SettingsTab } = await import("../app/vigil/settings");
    await mount(<SettingsTab projectId="p1" />);
    const box = host.querySelector('[data-testid="vg-in-holidays"]') as HTMLInputElement;
    expect(box).not.toBeNull();
    const type = async (v: string) => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(box, v);
      box.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await type("2026-12-25,");
    expect(box.value).toBe("2026-12-25,");
    await type("2026-12-25, 2027-01-01");
    await act(async () => { (host.querySelector('[data-testid="vg-settings-save"]') as HTMLButtonElement).click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    const put = calls.find((c) => c.method === "PUT" && c.url.includes("/v1/vigil/settings"));
    expect(put?.body).toEqual({ expected_version: 1, settings: { holidays: ["2026-12-25", "2027-01-01"] } });
  });

  it("says what failed, why and what to do when the Vigil store check fails", async () => {
    routes["/v1/vigil/settings"] = { effective: defaults, defaults, org: { version: 1, settings: {}, updated_by: null, updated_at: null } };
    routes["/v1/vigil/settings/registry"] = registry;
    routes["/v1/vigil/engines"] = { engines: [] };
    const { SettingsTab } = await import("../app/vigil/settings");
    await mount(<SettingsTab projectId="p1" />);
    await act(async () => { (host.querySelector('[data-testid="vg-store-check"]') as HTMLButtonElement).click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    const said = host.querySelector('[data-testid="vg-store-health"]')?.textContent ?? "";
    expect(said).toMatch(/^Couldn't check the Vigil store/);
    expect(said).toContain("not found");
    expect(said).toContain("BOSS_VIGIL_ROOT");
  });

  it("will not turn off the last detector a signal kind runs", async () => {
    routes["/v1/vigil/settings"] = { effective: defaults, defaults, org: { version: 0, settings: {}, updated_by: null, updated_at: null } };
    routes["/v1/vigil/settings/registry"] = registry;
    routes["/v1/vigil/engines"] = { engines: [] };
    const { SettingsTab } = await import("../app/vigil/settings");
    await mount(<SettingsTab projectId="p1" />);
    await act(async () => { (host.querySelector('[data-testid="vg-det-on-availability-baseline_how"]') as HTMLInputElement).click(); });
    await act(async () => { (host.querySelector('[data-testid="vg-det-on-availability-peers"]') as HTMLInputElement).click(); });
    expect((host.querySelector('[data-testid="vg-det-on-availability-peers"]') as HTMLInputElement).checked).toBe(true);
  });
});

const RUN = { run_id: "vr_1", org_id: "o", project_id: "ops", task_id: "vt_checkout", version: 2, status: "complete",
              file_count: 9, bytes: 2048, checksum: "c", legal_hold: false, period_start: "2026-12-01T00:00:00Z",
              period_end: "2026-12-08T00:00:00Z", created_at: "2026-12-08T07:00:00Z", expires_at: "2026-12-29T07:00:00Z",
              deleted_at: null, counts: { problems_new: 1 }, available: true, tombstone: null };

function reportDoc() {
  const group = (name: string, score: number | null, regions: string[], tier: number, worst: string | null = null) =>
    ({ name, grade: "", score, availability: 0.9993, worst_region: worst, availability_data: 0.9995, availability_control: 0.9971,
       regions, why: [], partial: false, tier });
  const region = (r: string, score: number | null, tier = 0) => ({ region: r, grade: "", score, availability: 0.999, tier, groups: [], why: [] });
  return {
    schema: "anomaly_report.v1", version: 2, dry_run: false, task: { id: "vt_checkout", name: "Checkout weekly", version: 3 },
    period: { start: "2026-12-01T00:00:00Z", end: "2026-12-08T00:00:00Z", start_ts: 0, end_ts: 0 },
    generated_at: "2026-12-08T07:00:00Z", available_until: "2026-12-29T07:00:00Z", summary: "",
    fleet: { grade: "Watch", score: 84, availability: 0.9993, availability_last_week: 0.9997, availability_4w_avg: 0.9996, why: [],
             regions_total: 3, regions_collected: 2, not_collected: [{ region: "ap-south-2", reason: "source timeout" }], partial: false },
    groups: [group("Highest traffic", 58, ["eu-west-1"], 0, "eu-west-1"), group("All other regions", 86, ["ca-west-1", "ap-south-2"], 2)],
    regions: [region("eu-west-1", 58), region("ca-west-1", 89, 2), region("ap-south-2", null, 2)],
    heatmap: { days: ["2026-12-01"], rows: [{ region: "eu-west-1", tier: 0, groups: [], cells: [{ day: "2026-12-01", grade: "Unhealthy", score: 58 }] }] },
    problems: { new: [{ id: "P1", title: "nginx-edge: rising steadily in 2 regions", severity: 86, status: "new", previous_id: null,
                        regions: ["eu-west-1", "us-east-1"], services: ["nginx-edge"], signals: ["worker_rss"], start: null, end: null,
                        region_tier: 0, origin: { finding_id: "f1", reason: "started first in eu-west-1" }, verdict: "confirmed",
                        findings: [{ id: "f1", kind: "leak", direction: "up", signal: "worker_rss", region: "eu-west-1", service: "nginx-edge",
                                     start: "2026-12-03T13:52:00Z", end: null, start_ts: 100, end_ts: 200, observed: 1, expected: 1,
                                     magnitude_rel: 1, z: 7.4, severity: 86, detectors: ["leak"], verdict: "confirmed",
                                     checks: [{ name: "1-minute requery", ok: true }],
                                     notes: ["learning baseline: under 3 days of history, so only hard rules run"] }],
                        sparkline: { finding_id: "f1", t: [0, 1, 2, 3], v: [1, 2, 3, 4], band_lo: [0, 0, 0, 0], band_hi: [2, 2, 2, 2],
                                     window: [2, 3], unit: "bytes", signal: "worker_rss" },
                        tickets: [{ key: "JIRA-4471", title: "Checkout errors" }], root_cause: null }],
                ongoing: [], recurring: [], resolved: [], counts: { new: 1 } },
    pattern_shifts: [], customer_impact: [], changes: [], alert_hygiene: [], actions: [],
    appendix: { method: {}, health_models: [{ name: "standard", version: "4" }], rejected: [], rejected_problems: [], inconclusive: [],
                coverage: [], cost: { tokens: 0, usd: 0.81 }, retention: "This report's data is kept until 2026-12-29." },
  };
}

describe("Health & Reports", () => {
  it("keeps Incidents and AI SRE for a role with reliability:read but not vigil:read, and reads no Vigil data for it", async () => {
    gates.denied = new Set(["vigil:read"]);
    try {
      const { HealthHome } = await import("../app/vigil/health-home");
      await mount(<HealthHome projectId="p1" actor="ceo" incidents={<p data-testid="inc">incidents</p>} />);
      const tabs = [...host.querySelectorAll('[role="tab"]')].map((t) => t.getAttribute("data-testid"));
      expect(tabs).toEqual(["vg-tab-incidents", "vg-tab-sre"]);
      expect(calls.some((c) => c.url.includes("/v1/vigil/"))).toBe(false);
    } finally { gates.denied = new Set(); }
  });

  it("hides Incidents and AI SRE from a role without reliability:read", async () => {
    gates.denied = new Set(["reliability:read"]);
    routes["/v1/vigil/runs"] = { runs: [] };
    try {
      const { HealthHome } = await import("../app/vigil/health-home");
      await mount(<HealthHome projectId="p1" actor="ceo" />);
      const tabs = [...host.querySelectorAll('[role="tab"]')].map((t) => t.getAttribute("data-testid"));
      expect(tabs).toEqual(["vg-tab-health", "vg-tab-reports", "vg-tab-problems"]);
    } finally { gates.denied = new Set(); }
  });

  it("with no run yet, says so and offers New task", async () => {
    routes["/v1/vigil/runs"] = { runs: [] };
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    expect(host.querySelector('[data-testid="vg-health-empty"]')?.textContent).toContain("No health report yet");
    expect(host.querySelector('[data-testid="vg-health-new-task"]')?.getAttribute("href")).toContain("area=tasks");
  });

  it("labels each threshold breach from the engine's own record (sev 2, line 0.05) as Sev2, in percent (P1 acceptance B1)", async () => {
    // The exact shape report.threshold_breaches writes (engine/boss_engine/vigil/report.py).
    const rec = { id: "f9", sev: 2, service: "checkout-api", region: "eu-central-1", signal: "data-plane-5xx-ratio",
                  start: "2026-12-10T21:40:00Z", start_ts: 1797026400, duration_s: 2400, peak: 0.0821, peak_at: null,
                  line: 0.05, direction: "up", unit: "percentunit", verdict: "confirmed" };
    routes["/v1/vigil/runs"] = { runs: [RUN] };
    routes["/v1/vigil/reports/vr_1/json"] = { ...reportDoc(), threshold_breaches: {
      breaches: [rec, { ...rec, id: "f10", sev: 3, line: 0.01, peak: 0.0125, duration_s: 900, start: "2026-12-08T21:40:00Z" }],
      spikes: [], counts: { sev2: 1, sev3: 1, spikes: 0 } } };
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    const card = host.querySelector('[data-testid="vg-threshold-breaches"]')?.textContent ?? "";
    expect(card).not.toContain("undefined");
    expect(host.querySelector('[data-testid="vg-breach-sev-0"]')?.textContent).toBe("Sev2");
    expect(host.querySelector('[data-testid="vg-breach-sev-1"]')?.textContent).toBe("Sev3");
    expect(host.querySelector('[data-testid="vg-breach-detail-0"]')?.textContent).toBe("eu-central-1 · 12/10 21:40 (40 min, peak 8.2%, above 5%)");
    expect(host.querySelector('[data-testid="vg-breach-detail-1"]')?.textContent).toBe("eu-central-1 · 12/08 21:40 (15 min, peak 1.3%, above 1%)");
    expect(host.querySelector('[data-testid="vg-breach-spikes"]')?.textContent).toBe("0 one-bucket spikes ignored");
  });

  it("shows filed tickets, supporting observations and weekly trends", async () => {
    routes["/v1/vigil/runs"] = { runs: [RUN] };
    routes["/v1/vigil/reports/vr_1/json"] = { ...reportDoc(), incidents: [{
      key: "PAY-51", title: "Worker restarted", severity: 2, regions: ["west"], created_at: "2030-01-01",
      url: "https://tickets.example/browse/PAY-51", metric_matches: [], reported_cause: "Queue exhausted",
      alarm_checks: [{ rule: "Restarts", status: "observed", entity_label: "worker", positive_entities: 2 }]
    }], weekly_trends: [{ region: "west", signal: "latency", current: 4, previous: 2, series: 1,
      coverage: 0.9, change_pct: 100 }] };
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    const card = host.querySelector('[data-testid="vg-incidents"]');
    expect(card?.querySelector("summary")?.textContent).toContain("PAY-51");
    expect(card?.querySelector("a")?.getAttribute("href")).toBe("https://tickets.example/browse/PAY-51");
    expect(card?.textContent).toContain("Queue exhausted");
    expect(card?.textContent).toContain("2 distinct worker");
    expect(host.querySelector('[data-testid="vg-weekly-trends"]')?.textContent).toContain("90% paired coverage");
  });

  it("shows hours of tickets that no problem explains", async () => {
    routes["/v1/vigil/runs"] = { runs: [RUN] };
    routes["/v1/vigil/reports/vr_1/json"] = { ...reportDoc(), customer_impact_spikes: [
      { start: "2026-12-03T14:00:00Z", end: "2026-12-03T15:00:00Z", count: 42, usual_per_hour: 3.5, common_words: ["checkout", "timeout"], keys: [] }] };
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    const card = host.querySelector('[data-testid="vg-ticket-spikes"]')?.textContent ?? "";
    expect(card).toContain("42 tickets · usual 3.5/h");
    expect(card).toContain("checkout, timeout");
  });

  it("shows the fleet grade, availability against last week, groups in tier order, the heatmap and problems from the report", async () => {
    routes["/v1/vigil/runs"] = { runs: [{ ...RUN, run_id: "vr_dry", task_id: "vt_checkout-dry" }, RUN] };
    routes["/v1/vigil/reports/vr_1/json"] = reportDoc();
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    expect(host.querySelector('[data-testid="vg-fleet-grade"]')?.textContent).toBe("Watch · 84");
    expect(host.querySelector('[data-testid="vg-fleet-avail"]')?.textContent).toBe("99.93% available");
    expect(host.querySelector('[data-testid="vg-fleet-head"]')?.textContent).toContain("▼ 0.04 pts");
    expect(host.querySelector('[data-testid="vg-fleet-collected"]')?.textContent).toBe("2 / 3");
    expect(host.querySelector('[data-testid="vg-fleet-head"]')?.textContent).toContain("ap-south-2: source timeout");
    const cards = [...host.querySelectorAll('[data-testid^="vg-gcard-"]')].map((c) => c.getAttribute("data-testid"));
    expect(cards).toEqual(["vg-gcard-Highest traffic", "vg-gcard-All other regions"]);
    expect(host.querySelector('[data-testid="vg-gcard-Highest traffic"]')?.textContent).toContain("Unhealthy 58");
    expect(host.querySelector('[data-testid="vg-gcard-Highest traffic"]')?.textContent).toContain("worst-of: eu-west-1 at 58");
    // Not collected is grey, never green.
    expect(host.querySelector('[data-testid="vg-heatmap"] [title="ap-south-2 Tue: unknown"]')).not.toBeNull();
    expect(host.querySelector('[data-testid="vg-prob-P1"]')?.textContent).toContain("Critical · 86");
    expect(host.querySelector('[data-testid="vg-prob-P1"]')?.textContent).toContain("Confirmed");
    expect(host.querySelector('[data-testid="vg-prob-P1"]')?.textContent).toContain("JIRA-4471");
    expect(host.querySelector('[data-testid="vg-prob-P1"] svg.vg-spark')).not.toBeNull();
    expect(host.querySelector('[data-testid="vg-prob-learning-P1"]')?.getAttribute("title")).toMatch(/only the hard rules ran/);
    expect(host.querySelector('[data-testid="vg-store"]')?.textContent).toContain("kept until Dec 29");
    // The dry run never becomes the landing report; the tabs hold what Reliability and AI SRE were.
    expect(calls.some((c) => c.url.includes("/reports/vr_dry/"))).toBe(false);
    const tabs = [...host.querySelectorAll('[role="tab"]')].map((t) => t.textContent);
    expect(tabs).toEqual(["Health", "Reports1", "Problems1", "Incidents", "AI SRE"]);
  });
});

describe("restricted runs", () => {
  it("are marked for whoever may see them, and a link to one the index leaves out says it is not there", async () => {
    routes["/v1/vigil/runs"] = { runs: [{ ...RUN, restricted: true }] };
    routes["/v1/vigil/reports/vr_1/json"] = reportDoc();
    window.history.replaceState(null, "", "/?area=health&view=reports");
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    expect(host.querySelector('[data-testid="vg-report-vr_1"] [data-testid="vg-run-restricted"]')).not.toBeNull();
    await act(async () => { root?.unmount(); });
    host.innerHTML = "";
    routes["/v1/vigil/runs"] = { runs: [] };
    window.history.replaceState(null, "", "/?area=health&view=reports&run=vr_hidden");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    expect(host.querySelector('[data-testid="vg-run-hidden"]')?.textContent).toMatch(/restricted regions you are not allowed to see/);
  });
});

describe("a deep link to a problem", () => {
  it("waits for the run and its report instead of saying there is none, then opens the problem", async () => {
    routes["/v1/vigil/runs"] = { runs: [RUN] };
    routes["/v1/vigil/reports/vr_1/json"] = reportDoc();
    window.history.replaceState(null, "", "/?area=health&view=problems&run=vr_1&problem=P1");
    const { HealthHome } = await import("../app/vigil/health-home");
    root = createRoot(host);
    await act(async () => { root!.render(<HealthHome projectId="p1" actor="ceo" />); });
    // First paint: nothing answered yet. Never the empty state.
    expect(host.querySelector('[data-testid="vg-health-empty"]')).toBeNull();
    for (let i = 0; i < 8; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    expect(host.querySelector('[data-testid="vg-health-empty"]')).toBeNull();
    expect(host.querySelector('[data-testid="vg-problem"]')?.textContent).toContain("nginx-edge");
    expect(host.querySelector('[data-testid="vg-finding-learning-f1"]')).not.toBeNull();
  });
  it("says no ticket system is connected instead of no impact, and shows each check's real result", async () => {
    routes["/v1/vigil/runs"] = { runs: [RUN] };
    const doc = reportDoc() as { problems: { new: { findings: { checks: unknown[] }[] }[] } };
    doc.problems.new[0].findings[0].checks = [{ check: "peers", result: "agree", detail: "0 of 4 peers moved" }];
    (doc.problems.new[0] as unknown as { tickets: unknown[] }).tickets = [];
    routes["/v1/vigil/reports/vr_1/json"] = doc;
    routes["/v1/docs-connections"] = { connections: [] };
    routes["/v1/ticket-systems"] = { connections: [{ id: "t1", provider: "jira", status: "disconnected" }] };
    window.history.replaceState(null, "", "/?area=health&view=problems&run=vr_1&problem=P1");
    const { HealthHome } = await import("../app/vigil/health-home");
    root = createRoot(host);
    await act(async () => { root!.render(<HealthHome projectId="p1" actor="ceo" />); });
    for (let i = 0; i < 8; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    expect(host.querySelector('[data-testid="vg-impact-no-tickets"]')?.textContent).toContain("No ticket system is connected");
    expect(host.querySelector('[data-testid="vg-impact-no-tickets-link"]')?.getAttribute("href")).toContain("focus=ticket_systems");
    expect(host.querySelector('[data-testid="vg-check-peers"]')?.textContent).toContain("agrees");
  });
});

describe("S5: health skills, root cause and feedback", () => {
  const model = { name: "checkout", version: "4", skill_key: "health-checkout", services: ["checkout-api", "payments"],
    investigate: { repos: [{ repo: "acme/checkout", path: "src/", service: "checkout-api" }, { repo: "acme/payments", service: "payments" }],
                   logs: [{ source: "loki", query: "{app=\"checkout\"}" }], hosts: [{ name: "co-1", kind: "vm", secret_ref: "sr_1", service: "checkout-api" }],
                   runbooks: ["https://runbooks.example/checkout"], owners: [{ team: "Checkout", oncall: "co-oncall" }] } };

  const draft = (p: Partial<Draft> = {}): Draft => ({
    name: "t", purpose: "", dashboard: "", sourceId: "", signalSet: null, selector: { groups: [], exclude: [] },
    schedule: { kind: "on_demand", time: "07:00", day: 0, tz: "UTC" }, confluence: false, confluenceSpace: "", confluenceTitle: "",
    retentionDays: null, budget: null, periodDays: 7, skills: [], taskId: null, taskVersion: null, ...p,
  }) as Draft;

  it("attaches the chosen health skills to a task as references", () => {
    expect(definitionOf(draft({ skills: ["health-checkout"] })).health_model).toEqual({ standard: true, skills: [{ skill_key: "health-checkout" }] });
    expect(definitionOf(draft()).health_model).toEqual({ standard: true, skills: [] });
  });

  it("shows where root cause looks for a problem's services, never a secret", () => {
    expect(skillsFor([model, { name: "other", services: ["search"], investigate: {} }], ["checkout-api"]).map((m) => m.name)).toEqual(["checkout"]);
    expect(skillsFor([{ name: "all", services: "*", investigate: {} }], ["x"]).length).toBe(1);
    const c = skillContextFor(model, ["checkout-api"]);
    expect(c.repos.map((r) => r.repo)).toEqual(["acme/checkout"]);
    expect(c.hosts).toHaveLength(1);
    expect(reposFor([model], ["payments"])).toEqual(["acme/payments"]);
  });

  it("edits a skill as text S5's parser takes back (BOSS keeps the key and version)", () => {
    const text = editableText(model);
    expect(JSON.parse(text)).not.toHaveProperty("skill_key");
    expect(JSON.parse(text)).not.toHaveProperty("version");
    expect(JSON.parse(text).name).toBe("checkout");
  });

  it("says where a skill proposal stands, following its decision", () => {
    expect(proposalState("pending")).toMatchObject({ word: "Waiting for approval", waiting: true });
    expect(proposalState("approved")).toMatchObject({ word: "In use", waiting: false });
    expect(proposalState("rejected").word).toBe("Rejected");
  });

  it("marks each line of a page change", () => {
    expect(diffLines("--- current\n+++ new\n@@ -1 +1 @@\n-old\n+new\n same").map((l) => l.kind)).toEqual(["hunk", "del", "add", "ctx"]);
  });
});

describe("acceptance round (BOSSAPP-1679)", () => {
  it("checks the registry's ranges before saving, and says the server's refusal once in words", () => {
    const reg = { knobs: { fdr_q: { label: "False-discovery rate", doc: "", lo: 0.001, hi: 0.2 } }, kinds: {}, aliases: {},
                  detectors: { baseline_how: { doc: "", params: { weeks: { default: 4, lo: 1, hi: 8, unit: "weeks", doc: "", integer: true } } } },
                  ensembles: {}, retention_hard_max_days: 365, kind_detectors: {}, kind_primary: {} } as never;
    expect(knobProblem(reg, "fdr_q", 0.5)).toBe("must be between 0.001 and 0.2; it is 0.5");
    expect(knobProblem(reg, "detectors.availability.baseline_how.params.weeks", 0)).toBe("must be between 1 and 8 weeks; it is 0");
    const bad = settingsProblems(reg, { fdr_q: 0.02, detectors: { availability: { baseline_how: { params: { weeks: 0 } } }, latency: { baseline_how: { params: { weeks: 4 } } } } });
    expect(bad.map((b) => b.label)).toEqual(["availability › baseline_how › weeks"]);
    const server = "invalid Vigil settings: - detectors.availability.baseline_how.params.weeks: must be between 1 and 8 weeks, got 0"
      + " - detectors.latency.baseline_how.params.weeks: must be between 1 and 8 weeks, got 0 - fdr_q: must be in (0, 0.2]";
    expect(settingsServerErrors(server, reg)).toEqual([
      "baseline_how › weeks (in 2 signal kinds): must be between 1 and 8 weeks, got 0", "False-discovery rate: must be in (0, 0.2]"]);
    expect(settingsServerErrors("the API answered 500", reg)).toEqual(["the API answered 500"]);
  });

  it("lists every report version the run's folder holds, newest first", () => {
    const files = ["report/v1.html", "report/v1.json", "report/v2.html", "report/v10.json", "report/v2.md", "scope.json"].map((path) => ({ path }));
    expect(reportVersions({ files } as never)).toEqual([10, 2, 1]);
    expect(reportVersions(null)).toEqual([]);
  });

  it("gives the root-cause agent's own reason when it failed", () => {
    expect(rcaReason({ status: "incomplete", reason: "codex exited 2: not logged in", summary: "the agent gave no root cause" })).toBe("codex exited 2: not logged in");
    expect(rcaReason({ status: "incomplete", summary: "the agent gave no root cause" })).toBe("the agent gave no root cause");
  });

  it("counts collected regions as done, and times a fanned-out step by the clock", () => {
    expect(["collected", "done", "running", "no_data", "queued"].map(laneState)).toEqual(["done", "done", "running", "failed", "queued"]);
    const nodes = pipelineNodes({ steps: [{ step_id: "collect_region", kind: "x", status: "completed", started_at: "2026-12-11T10:00:00Z",
      completed_at: "2026-12-11T10:03:30Z", duration_s: 697, tokens: 0, cost_usd: 0, attempts: 1, items: 12, last_error: null }],
      lanes: [{ region: "a", tier: 0, index: 0, status: "collected", series: 1, findings: 0, reason: null, seconds: 1 }] } as never);
    expect(nodes[0].meta).toBe("3 m 30 s");
    expect(nodes[0].count).toBe("1 / 1 finished");
  });
});

describe("getting started from the console (acceptance D-17)", () => {
  const gs = (p: Record<string, unknown> = {}) => ({ project: null, demo: { loaded: false, series: 0, end: null, load_run: null },
    counts: { regions: 0, sources: 0, signal_sets: 0, tasks: 0 }, can_manage: true, ...p });

  it("walks a first visit through Set up Operations, then data, then the first task", async () => {
    routes["/v1/vigil/runs"] = { runs: [] };
    routes["/v1/vigil/getting-started"] = gs();
    routes["POST /v1/vigil/operations-project"] = { project: { project_id: "operations", name: "Operations" } };
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    expect(host.querySelector('[data-testid="vg-start-project"]')?.getAttribute("data-next")).toBe("true");
    expect((host.querySelector('[data-testid="vg-start-demo-btn"]') as HTMLButtonElement).disabled).toBe(true);
    expect(host.querySelector('[data-testid="vg-health-empty"]')).toBeNull();
    await act(async () => { (host.querySelector('[data-testid="vg-start-project-btn"]') as HTMLButtonElement).click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/v1/vigil/operations-project"))).toBe(true);
  });

  it("loads the demo fleet and shows it loading; with data and a task it steps aside", async () => {
    routes["/v1/vigil/runs"] = { runs: [] };
    routes["/v1/vigil/getting-started"] = gs({ project: { project_id: "operations", name: "Operations" },
      demo: { loaded: false, series: 0, end: null, load_run: { workflow_run_id: "wfr_1", status: "running", started_at: null, updated_at: null } } });
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    expect(host.querySelector('[data-testid="vg-start-demo-loading"]')?.textContent).toContain("Loading the demo fleet");
    // The API never sends null now: no project is {exists: false}, no load run is {}.
    const none = gs({ project: { exists: false, project_id: "", name: "Operations" }, demo: { loaded: false, series: 0, end: "", load_run: {} } });
    expect(startSteps(none).next).toBe("project");
    expect(demoLoading(none)).toBe(false);
    expect(demoLoading(gs({ project: { exists: true, project_id: "o", name: "O" }, demo: { loaded: false, series: 0, end: "", load_run: { workflow_run_id: "w", status: "running" } } }))).toBe(true);
    expect(startSteps(gs({ project: { project_id: "o", name: "O" }, demo: { loaded: true, series: 624, end: null, load_run: null },
      counts: { regions: 12, sources: 1, signal_sets: 1, tasks: 1 } }) as never).next).toBeNull();
  });

  it("says reloading N/48 while a demo reload runs over the demo already there, never Done (BOSSAPP-1689)", async () => {
    routes["/v1/vigil/getting-started"] = gs({ project: { exists: true, project_id: "ops", name: "Operations" },
      demo: { loaded: true, series: 624, end: null, reloading: true, loading: true, progress: { written: 17, of: 48 },
              load_run: { workflow_run_id: "wfr_7", status: "running", started_at: null, updated_at: null } },
      counts: { regions: 12, sources: 0, signal_sets: 1, tasks: 1 } });
    const { GettingStarted } = await import("../app/vigil/getting-started");
    await mount(<GettingStarted always />);
    expect(host.querySelector('[data-testid="vg-start-data-busy"]')?.textContent).toBe("reloading 17/48");
    expect(host.querySelector('[data-testid="vg-start-data"]')?.textContent).not.toContain("Done");
    expect(host.querySelector('[data-testid="vg-start-demo-reloading"]')?.textContent).toContain("reloading 17/48");
    // Step 3 links the built-in sample.
    expect(host.querySelector('[data-testid="vg-start-sample"]')?.getAttribute("href")).toContain("sample=1");
    // Done again once the reload finishes.
    expect(demoProgressWords(gs({ demo: { loaded: true, series: 624, end: null, load_run: { workflow_run_id: "w", status: "completed" } } }) as never)).toBeNull();
    // Before the reload's first checkpoint: 0 of 48, never a bare "reloading".
    expect(demoProgressWords(gs({ demo: { loaded: true, series: 624, end: null, reloading: true, progress: null,
      load_run: { workflow_run_id: "w", status: "running" } } }) as never)).toBe("reloading 0/48");
  });
});

describe("a run that failed never reads as no problems (N-4)", () => {
  const FAILED = { ...RUN, run_id: "vr_bad", status: "failed", available: false, file_count: 3, created_at: "2026-12-15T07:00:00Z",
                   period_start: "2026-12-08T00:00:00Z", period_end: "2026-12-15T00:00:00Z" };

  it("knows a run with no readable report, and only a newer one counts as the latest failure", () => {
    expect(endedWithoutReport(FAILED as never)).toBe(true);
    expect(endedWithoutReport(RUN as never)).toBe(false);
    expect(newerFailure([FAILED, RUN] as never, RUN as never)?.run_id).toBe("vr_bad");
    expect(newerFailure([RUN, { ...FAILED, created_at: "2026-12-01T00:00:00Z" }] as never, RUN as never)).toBeNull();
    expect(failureReason({ steps: [{ step_id: "collect_region", status: "failed", last_error: "prometheus answered 503" }] } as never))
      .toEqual({ step: "collect region", reason: "prometheus answered 503" });
  });

  it("says the newest run failed, with its reason, a link and Rerun, above the last good report", async () => {
    routes["/v1/vigil/runs"] = { runs: [FAILED, RUN] };
    routes["/v1/vigil/reports/vr_1/json"] = reportDoc();
    routes["/v1/vigil/tasks/vt_checkout/runs"] = { runs: [{ workflow_run_id: "wfr_bad", vigil_run_id: "vr_bad", workflow_status: "failed" }] };
    routes["/v1/vigil/tasks/vt_checkout/runs/wfr_bad/pipeline"] = { pipeline: { workflow_status: "failed", steps: [
      { step_id: "collect_region", status: "failed", last_error: "prometheus answered 503" }], lanes: [], totals: { tokens: 0, cost_usd: 0 } } };
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    const card = host.querySelector('[data-testid="vg-failed-run"]')?.textContent ?? "";
    expect(card).toContain("failed: it wrote no report");
    expect(card).toContain("prometheus answered 503");
    expect(card).toContain("unknown, not healthy");
    expect(host.querySelector('[data-testid="vg-failed-run-rerun"]')).not.toBeNull();
    expect(host.querySelector('[data-testid="vg-failed-run-open"]')?.getAttribute("href")).toContain("wfr=wfr_bad");
  });

  it("a deep link to the failed run's problems says it failed, not that there are none", async () => {
    routes["/v1/vigil/runs"] = { runs: [FAILED, RUN] };
    window.history.replaceState(null, "", "/?area=health&view=problems&run=vr_bad");
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    expect(host.querySelector('[data-testid="vg-focus-failed"]')).not.toBeNull();
    expect(host.textContent).not.toContain("No open problems");
  });
});


describe("a failed draft or import says why (#549 re-test P-2)", () => {
  it("lists the newest jobs with a failed one's reason, and the job sheet shows its problems", async () => {
    routes["/v1/vigil/health-skills/jobs"] = { jobs: [
      { job_id: "arun_f1", status: "failed", draft: true, name: "edge fleet", origin: "a draft with BOSS",
        error: "the health skill is not valid: slis: an object, component -> {signal, source?}",
        problems: ["slis: an object, component -> {signal, source?}", "weights.foo: unknown component"] },
      { job_id: "arun_p1", status: "proposed", draft: false, name: "checkout", origin: "a file" }] };
    const { RecentSkillJobs } = await import("../app/vigil/health-models");
    await mount(<RecentSkillJobs />);
    expect(host.querySelector('[data-testid="vg-skill-job-arun_f1"]')?.textContent).toContain("Failed");
    expect(host.querySelector('[data-testid="vg-skill-job-error-arun_f1"]')?.textContent).toContain("slis: an object");
    expect(host.querySelector('[data-testid="vg-skill-job-arun_p1"]')?.textContent).toContain("Waiting for approval");
    await act(async () => { root?.unmount(); });
    root = null;
    routes["/v1/vigil/health-skills/jobs/arun_f1"] = { job: { job_id: "arun_f1", status: "failed",
      error: "the health skill is not valid: slis: an object", problems: ["slis: an object", "weights.foo: unknown component"] } };
    const { JobView } = await import("../app/vigil/skill-editor");
    await mount(<JobView job={{ job_id: "arun_f1", status: "running" }} onProposal={() => {}} />);
    expect(host.querySelector('[data-testid="vg-skill-job-failed"]')?.textContent).toContain("slis: an object");
    expect(host.querySelector('[data-testid="vg-skill-job-problems"]')?.textContent).toContain("weights.foo");
  });
});

describe("a proposal whose SLIs return no data says so (#549 re-test 2)", () => {
  it("shows the warning above the diff", async () => {
    const { ProposalView } = await import("../app/vigil/skill-editor");
    await mount(<ProposalView p={{ skill_key: "health_edge", status: "pending", decision_id: "", consent_id: "c", diff: "", origin: "a draft with BOSS",
      live: { ok: false, checks: [{ sli: "availability", signal: "invented", returns_data: false, note: "no data" }] }, review: null, document: "kind: health_model",
      warnings: ["WARNING: no SLI of this skill returns any data from the metric source"] }} />);
    expect(host.querySelector('[data-testid="vg-skill-proposal-warning"]')?.textContent).toContain("no SLI");
  });
});


describe("the workflow behind every task and run (BOSSAPP-1689)", () => {
  const TASK = { id: "vt_1", org_id: "o", project_id: "ops_1", name: "Weekly", status: "active", version: 1, schedule: null,
                 definition: { name: "Weekly", region_selector: { all: true }, period: { days: 7 }, outputs: { internal: true } } };
  const TRUN = { workflow_run_id: "wfr_9", task_version: 1, vigil_run_id: "vr_9", trigger: "run_now", period_start: null, period_end: null,
                 dry_run: false, actor: "ceo", created_at: "2026-12-08T07:00:00Z", workflow_status: "completed", vigil_status: "complete",
                 counts: {}, report_version: 1 };
  const SAMPLE = { id: "weekly-health-from-a-dashboard", name: "Sample: weekly health from a dashboard", read_only: true, built_in: true,
                   summary: "Weekly health and anomaly review of the demo fleet.", definition: { name: "Sample: weekly health from a dashboard",
                   settings: { noise: { profile: "balanced" } } }, trigger: { schedule: "Mondays 06:00 UTC", run_now: "Run now", api: ["POST /v1/vigil/tasks/{task_id}/run"] },
                   workflow: { key: "vigil_health_anomaly_report", name: "Health & Anomaly Report", project: "Operations",
                               steps: [{ id: "scope", capability: "vigil.scope" }, { id: "render", capability: "vigil.render" }] },
                   expected: { threshold_breaches: ["Sev2: the data-plane 5xx ratio in eu-central-1"], problems: [], pattern_shifts: [], not_reported: [], files: [] },
                   doc: "docs/product/VIGIL_SAMPLE_TASK.md", needs: ["The Operations project"] };

  it("a task links its workflow, and each run its exact workflow run, in the Operations project", async () => {
    routes["/v1/vigil/tasks"] = { tasks: [TASK] };
    routes["/v1/vigil/tasks/vt_1"] = { task: TASK };
    routes["/v1/vigil/tasks/vt_1/runs"] = { runs: [TRUN] };
    routes["/v1/vigil/tasks/vt_1/versions"] = { versions: [] };
    const { TasksTab } = await import("../app/vigil/tasks-list");
    await mount(<TasksTab projectId="p1" selected="vt_1" onRun={() => {}} onNew={() => {}} onSelect={() => {}} />);
    const wf = new URLSearchParams(host.querySelector('[data-testid="vg-task-workflow"]')?.getAttribute("href") ?? "");
    expect([wf.get("area"), wf.get("project_id"), wf.get("wf"), wf.get("tab")]).toEqual(["delivery_workflows", "ops_1", "vigil_health_anomaly_report", "library"]);
    const run = new URLSearchParams(host.querySelector('[data-testid="vg-task-run-wfr-wfr_9"]')?.getAttribute("href") ?? "");
    expect([run.get("area"), run.get("project_id"), run.get("wfr"), run.get("tab"), run.get("task")]).toEqual(["delivery_workflows", "ops_1", "wfr_9", "runs", null]);
    expect(host.querySelector('[data-testid="vg-task-run-wfr-wfr_9"]')?.textContent).toBe("wfr_9");
  });

  it("shows the built-in sample read-only and makes a real task from it", async () => {
    routes["/v1/vigil/tasks"] = { tasks: [TASK] };
    routes["/v1/vigil/sample-task"] = { sample: SAMPLE };
    routes["POST /v1/vigil/sample-task/use"] = { task: { id: "vt_sample" }, created: true, made: {} };
    const picked: (string | null)[] = [];
    const { TasksTab } = await import("../app/vigil/tasks-list");
    await mount(<TasksTab projectId="p1" selected={null} onRun={() => {}} onNew={() => {}} onSelect={(id) => picked.push(id)} />);
    expect(host.querySelector('[data-testid="vg-sample-row"]')?.textContent).toContain("Built-in · read-only");
    await act(async () => { (host.querySelector('[data-testid="vg-sample-view"]') as HTMLButtonElement).click(); });
    const sheet = document.querySelector('[data-testid="vg-sample-sheet"]');
    expect(sheet?.querySelector('[data-testid="vg-sample-definition"]')?.textContent).toContain('"profile": "balanced"');
    expect(sheet?.querySelector('[data-testid="vg-sample-steps"]')?.textContent).toContain("vigil.render");
    expect(new URLSearchParams(sheet?.querySelector('[data-testid="vg-sample-workflow"]')?.getAttribute("href") ?? "").get("project_id")).toBe("ops_1");
    await act(async () => { (sheet?.querySelector('[data-testid="vg-sample-use-sheet"]') as HTMLButtonElement).click(); });
    for (let i = 0; i < 5; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 5)); });
    expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/v1/vigil/sample-task/use"))).toBe(true);
    expect(picked).toEqual(["vt_sample"]);
  });

  it("a dry run's problem page says the agent check was skipped", async () => {
    const dry = { ...RUN, run_id: "vr_dry", task_id: "vt_checkout-dry" };
    routes["/v1/vigil/runs"] = { runs: [dry] };
    routes["/v1/vigil/reports/vr_dry/json"] = reportDoc();
    window.history.replaceState(null, "", "/?area=health&view=problems&run=vr_dry&problem=P1");
    const { HealthHome } = await import("../app/vigil/health-home");
    await mount(<HealthHome projectId="p1" actor="ceo" />);
    expect(host.querySelector('[data-testid="vg-problem-agent-skipped"]')?.textContent).toBe("agent check skipped in preview");
  });
});
