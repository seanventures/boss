/**
 * OPERATION VIGIL in the console (BOSSAPP-1678, S6; DESIGN.md rev 2 §9): the API's shapes, the
 * URLs the screens read, and the pure helpers they share (grades, tiers, rules, settings diffs).
 *
 * Every read goes to the same-origin `/v1` proxy (app/v1/[...path]), which carries the person's
 * session; every write goes through `obsWrite` (one press, one effect). Run contents (reports,
 * findings, health) are files on the Vigil store, read only through
 * `/v1/vigil/runs/{id}/files/{path}`: the API checks the permission and streams them, and no store
 * location ever reaches the browser.
 */

import { apiWrite } from "./api-write";
import { formatMonthDay } from "./datetime";

// ── shapes (S1: apps/api/app/routers/vigil.py) ─────────────────────────────────────────────────

export type RegionStatus = "active" | "building" | "draining" | "retired";
export const REGION_STATUSES: RegionStatus[] = ["active", "building", "draining", "retired"];

export type VigilRegion = {
  key: string;
  display_name: string;
  tier: number;
  status: RegionStatus;
  traffic_weight: number;
  groups: string[];
  manual_fields: string[];
  labels: Record<string, string>;
  /** IANA timezone (default UTC): its days and hours of week are counted in it. */
  timezone?: string | null;
  /** The engine's doubt about that timezone (its traffic peaks sit at another offset), when it
   *  has one: a flag, or what it suggests. Read through `timezoneSuspect`. */
  timezone_suspect?: TimezoneSuspect | boolean | null;
  source: string | null;
  last_seen_at: string | null;
  updated_at: string | null;
};

export type TimezoneSuspect = {
  suggested_timezone?: string | null;
  /** Hours from the configured zone (+5, -3.5), or an offset string ("+05:00"). */
  suggested_offset?: number | string | null;
  /** S2's notice field (detect/suite.py: {kind, region, suggested_timezone, suggested_offset_h, gain}). */
  suggested_offset_h?: number | null;
  offset_h?: number | null;
  reason?: string | null;
};

export type GroupRule =
  | { kind: "regex"; pattern: string }
  | { kind: "label"; label: string; equals?: string; in?: string[] }
  | { kind: "top_traffic"; n: number }
  | { kind: "status"; in: RegionStatus[] }
  | { kind: "launched_within"; label?: string; days: number }
  | { kind: "list"; keys: string[] }
  | { kind: "others" };

/** The neutral sample fleets and rules (GET /v1/vigil/groups/samples; vigil/regions.py SAMPLE_*). */
export type GroupSample = { name: string; tier: number; sort: number; restricted: boolean; rule: GroupRule; why: string };
export const groupSamplesUrl = () => "/v1/vigil/groups/samples";

export type VigilGroup = {
  name: string;
  tier: number | null;
  restricted: boolean;
  /** A timezone the group's rule gives its members (a region set by hand keeps its own). */
  timezone?: string | null;
  rule: GroupRule | null;
  sort: number;
  updated_at: string | null;
};

export type RegionSelector = {
  all?: boolean;
  groups?: string[];
  tiers?: number[];
  max_tier?: number;
  include?: string[];
  exclude?: string[];
};

export type ResolvedSelector = {
  regions: Pick<VigilRegion, "key" | "display_name" | "tier" | "traffic_weight" | "groups" | "status">[];
  count: number;
  by_group: Record<string, number>;
  by_tier: Record<string, number>;
  unknown: string[];
};

export type DiscoverResult = { added: string[]; seen: number; invalid: number; rules: { changed: number; regions: string[] };
  /** Where the new regions go (v1.5.3): a group the person picked, the holding group, or a new "Discovered <date>". */
  into?: { group: string; create: boolean; rule: string | null; restricted: boolean }; preview?: boolean };
/** Where discovery puts NEW regions: never a catch-all rule the person did not pick. */
export type DiscoverInto = { new_group: string } | { holding: true } | { group: string };
export const HOLDING_GROUP = "Newly discovered";
export function discoveredGroupName(now: Date = new Date()): string {
  return `Discovered ${now.toISOString().slice(0, 10)}`;
}

/** The run index row (vigil_runs): ids, status, counts, expiry. Never contents, never a path. */
export type VigilRun = {
  run_id: string;
  org_id: string;
  project_id: string;
  task_id: string;
  version: number;
  status: string;
  file_count: number | null;
  bytes: number;
  checksum: string | null;
  legal_hold: boolean;
  /** Its scope includes a restricted region group: only people who may see restricted regions
   *  get it at all (the index leaves it out for everyone else, and its files answer 404). */
  restricted?: boolean;
  period_start: string | null;
  period_end: string | null;
  created_at: string | null;
  expires_at: string | null;
  deleted_at: string | null;
  counts: Record<string, number>;
  available: boolean;
  tombstone: { deleted_at: string | null; by: string } | null;
};

export type ManifestEntry = { path: string; bytes: number; sha256: string };
export type VigilManifest = {
  run_id: string;
  created_at?: string;
  expires_at?: string;
  files: ManifestEntry[];
  [k: string]: unknown;
};

/** A settings object in the store's JSON (settings_store.defaults()). Loosely typed on purpose:
 *  the Settings screen walks it, so a knob the store adds shows without a console change. */
export type SettingsObject = Record<string, unknown>;

export type SettingsView = {
  effective: SettingsObject;
  org: { version: number; settings: SettingsObject; updated_by: string | null; updated_at: string | null };
  defaults: SettingsObject;
};

export type SettingsHistory = { history: SettingsView["org"][] };

export type KnobDoc = { label: string; doc: string; unit?: string; lo?: number; hi?: number; step?: number;
                        options?: Record<string, string> };
export type ParamDoc = { default: number; lo: number; hi: number; unit: string; doc: string; integer: boolean };
export type SettingsRegistry = {
  knobs: Record<string, KnobDoc>;
  kinds: Record<string, string>;
  aliases: Record<string, Record<string, string>>;
  ensembles: string[];
  retention_hard_max_days: number;
  detectors: Record<string, { doc: string; params: Record<string, ParamDoc> }>;
  kind_detectors: Record<string, string[]>;
  kind_primary: Record<string, string>;
};

/** One engine BOSS can route to (Setup › Model routing's sources) and the models it lists. */
export type EngineOption = { engine: string; label: string; working: boolean; models: string[]; description?: string; listed?: boolean;
  /** A CLI engine signed in as one account (its agent slots default to 1). */
  cli?: boolean };

// ── URLs ───────────────────────────────────────────────────────────────────────────────────────

const enc = encodeURIComponent;
export const VIGIL = "/v1/vigil";
export const regionsUrl = () => `${VIGIL}/regions`;
export const groupsUrl = () => `${VIGIL}/groups`;
export const settingsUrl = () => `${VIGIL}/settings`;
export const settingsHistoryUrl = (limit = 20) => `${VIGIL}/settings/history?limit=${limit}`;
export const registryUrl = () => `${VIGIL}/settings/registry`;
export const storeHealthUrl = () => `${VIGIL}/store/health`;
export function runsUrl(f: { projectId?: string | null; taskId?: string | null; status?: string | null; limit?: number } = {}): string {
  const q = new URLSearchParams();
  if (f.projectId) q.set("project_id", f.projectId);
  if (f.taskId) q.set("task_id", f.taskId);
  if (f.status) q.set("status", f.status);
  if (f.limit) q.set("limit", String(f.limit));
  const s = q.toString();
  return `${VIGIL}/runs${s ? `?${s}` : ""}`;
}
export const runUrl = (runId: string) => `${VIGIL}/runs/${enc(runId)}`;
export const manifestUrl = (runId: string) => `${VIGIL}/runs/${enc(runId)}/manifest`;
/** A run file, streamed by the API after its permission check. Each segment encoded. */
export const runFileUrl = (runId: string, path: string) =>
  `${VIGIL}/runs/${enc(runId)}/files/${path.split("/").filter(Boolean).map(enc).join("/")}`;
export const legalHoldPath = (runId: string) => `${VIGIL}/runs/${enc(runId)}/legal-hold`;
export const enginesUrl = () => `${VIGIL}/engines`;

// ── words ──────────────────────────────────────────────────────────────────────────────────────

export const TIER_WORDS = ["Critical", "High", "Normal", "Low"] as const;
export function tierLabel(tier: number | null | undefined): string {
  if (tier === null || tier === undefined || !Number.isFinite(tier)) return "—";
  return `${tier} ${TIER_WORDS[tier] ?? ""}`.trim();
}

export const STATUS_TONE: Record<RegionStatus, Tone> = { active: "ok", building: "warn", draining: "mut", retired: "mut" };
export const STATUS_WORD: Record<RegionStatus, string> = { active: "Active", building: "Building", draining: "Draining", retired: "Retired" };

export type Tone = "ok" | "info" | "warn" | "bad" | "mut";
export type Grade = "healthy" | "watch" | "at_risk" | "unhealthy" | "unknown";
export const GRADE_WORD: Record<Grade, string> = {
  healthy: "Healthy", watch: "Watch", at_risk: "At risk", unhealthy: "Unhealthy", unknown: "Unknown",
};
export const GRADE_TONE: Record<Grade, Tone> = {
  healthy: "ok", watch: "info", at_risk: "warn", unhealthy: "bad", unknown: "mut",
};
export type Cutoffs = { healthy: number; watch: number; at_risk: number };
export const STANDARD_CUTOFFS: Cutoffs = { healthy: 90, watch: 75, at_risk: 60 };

/** A 0-100 score's grade. Missing data is Unknown, never good (DESIGN §6.1). */
export function gradeOf(score: number | null | undefined, cutoffs: Cutoffs = STANDARD_CUTOFFS): Grade {
  if (score === null || score === undefined || !Number.isFinite(score)) return "unknown";
  if (score >= cutoffs.healthy) return "healthy";
  if (score >= cutoffs.watch) return "watch";
  if (score >= cutoffs.at_risk) return "at_risk";
  return "unhealthy";
}

/** "Watch · 84", "Unknown". A grade the engine already named wins over the cutoffs. */
export function gradeText(score: number | null | undefined, grade?: string | null, cutoffs?: Cutoffs): string {
  const g = normalGrade(grade) ?? gradeOf(score, cutoffs);
  if (g === "unknown" || score === null || score === undefined || !Number.isFinite(score)) return GRADE_WORD[g];
  return `${GRADE_WORD[g]} · ${Math.round(score)}`;
}

export function normalGrade(grade: string | null | undefined): Grade | null {
  const g = String(grade ?? "").trim().toLowerCase().replace(/[\s-]+/g, "_");
  return g in GRADE_WORD ? (g as Grade) : null;
}

/** A group rule in words, as the wireframe's rules box shows it. */
export function ruleText(rule: GroupRule | null | undefined): string {
  if (!rule) return "by hand";
  switch (rule.kind) {
    case "regex": return `region =~ ${rule.pattern}`;
    case "label": return rule.in?.length ? `label ${rule.label} in ${rule.in.join(", ")}` : `label ${rule.label} = "${rule.equals ?? ""}"`;
    case "top_traffic": return `top ${rule.n} by traffic`;
    case "status": return `status = ${rule.in.join(" | ")}`;
    case "launched_within": return `launched in the last ${rule.days} days`;
    case "list": return rule.keys.join(", ");
    case "others": return "every region no other rule placed";
    default: return "by hand";
  }
}

/** Each region's share of the catalogue's traffic weight, as a percentage (0 when none has any). */
export function trafficShares(regions: Pick<VigilRegion, "key" | "traffic_weight" | "status">[]): Record<string, number> {
  const live = regions.filter((r) => r.status !== "retired");
  const total = live.reduce((s, r) => s + Math.max(0, r.traffic_weight || 0), 0);
  const out: Record<string, number> = {};
  for (const r of regions) out[r.key] = total > 0 && r.status !== "retired" ? (Math.max(0, r.traffic_weight || 0) / total) * 100 : 0;
  return out;
}

export function pct(v: number, digits = 1): string {
  return `${v.toFixed(digits)}%`;
}

/** How many live regions each group holds: the chips' counts ("Highest traffic (6)"). */
export function groupCounts(regions: Pick<VigilRegion, "groups" | "status">[]): Record<string, number> {
  const out: Record<string, number> = {};
  for (const r of regions) {
    if (r.status === "retired") continue;
    for (const g of r.groups) out[g] = (out[g] ?? 0) + 1;
  }
  return out;
}

/**
 * A pasted or uploaded region list → the discover call's values. One region per line; a header
 * row is skipped; CSV columns after the key are `display_name` and then `label=value` pairs (or
 * named by the header). Blank lines and `#` comments are ignored.
 */
export function parseRegionList(text: string): { key: string; display_name?: string; labels?: Record<string, string> }[] {
  const lines = text.split(/\r?\n/).map((l) => l.trim()).filter((l) => l && !l.startsWith("#"));
  if (!lines.length) return [];
  const split = (l: string) => l.split(",").map((c) => c.trim().replace(/^"(.*)"$/, "$1"));
  let header: string[] | null = null;
  const first = split(lines[0]).map((c) => c.toLowerCase());
  if (["key", "region", "name"].includes(first[0])) {
    header = first;
    lines.shift();
  }
  const out: { key: string; display_name?: string; labels?: Record<string, string> }[] = [];
  const seen = new Set<string>();
  for (const line of lines) {
    const cols = split(line);
    const key = cols[0];
    if (!key || seen.has(key)) continue;
    seen.add(key);
    const item: { key: string; display_name?: string; labels?: Record<string, string> } = { key };
    const labels: Record<string, string> = {};
    cols.slice(1).forEach((c, i) => {
      if (!c) return;
      const named = header?.[i + 1];
      if (named === "display_name" || named === "display" || (!header && i === 0 && !c.includes("="))) {
        item.display_name = c;
      } else if (c.includes("=") && (!named || named === "labels")) {
        const [k, ...v] = c.split("=");
        if (k.trim()) labels[k.trim()] = v.join("=").trim();
      } else if (named && named !== "key") {
        labels[named] = c;
      }
    });
    if (Object.keys(labels).length) item.labels = labels;
    out.push(item);
  }
  return out;
}

// ── settings ───────────────────────────────────────────────────────────────────────────────────

export function getIn(obj: unknown, path: string): unknown {
  let cur: unknown = obj;
  for (const part of path.split(".")) {
    if (cur === null || typeof cur !== "object") return undefined;
    cur = (cur as Record<string, unknown>)[part];
  }
  return cur;
}

/** A copy of `obj` with `path` set to `value` (objects on the way are copied, never mutated). */
export function setIn<T extends Record<string, unknown>>(obj: T, path: string, value: unknown): T {
  const [head, ...rest] = path.split(".");
  const copy: Record<string, unknown> = { ...obj };
  if (!rest.length) {
    copy[head] = value;
  } else {
    const inner = copy[head];
    copy[head] = setIn((inner && typeof inner === "object" && !Array.isArray(inner) ? inner : {}) as Record<string, unknown>,
                       rest.join("."), value);
  }
  return copy as T;
}

function same(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

/**
 * What the org changed from the shipped defaults: the object the store saves (it keeps only the
 * changes, so a new code default reaches every org that did not override it). Objects are
 * compared key by key; anything else (lists included) is kept whole when it differs.
 */
export function overridesFrom(defaults: unknown, edited: unknown): SettingsObject {
  const out: SettingsObject = {};
  if (!edited || typeof edited !== "object") return out;
  for (const [k, v] of Object.entries(edited as Record<string, unknown>)) {
    const d = defaults && typeof defaults === "object" ? (defaults as Record<string, unknown>)[k] : undefined;
    if (v && typeof v === "object" && !Array.isArray(v) && d && typeof d === "object" && !Array.isArray(d)) {
      const inner = overridesFrom(d, v);
      if (Object.keys(inner).length) out[k] = inner;
    } else if (!same(v, d)) {
      out[k] = v;
    }
  }
  return out;
}

/** The registry's explanation of an org knob (`tiers.0.sensitivity` → the tier one). */
export function knobDoc(reg: SettingsRegistry | null | undefined, path: string): KnobDoc | null {
  if (!reg) return null;
  return reg.knobs[path] ?? reg.knobs[path.replace(/^tiers\.\d+\./, "tiers.")]
    ?? reg.knobs[path.replace(/^parallelism\.agent_slots\.[^.]+$/, "parallelism.agent_slots")] ?? null;
}

/** The registry's explanation of a detector parameter, under the store's name or S2's. */
export function paramDoc(reg: SettingsRegistry | null | undefined, detector: string, name: string): ParamDoc | null {
  if (!reg) return null;
  const det = reg.detectors[detector];
  if (!det) return null;
  return det.params[name] ?? det.params[reg.aliases[detector]?.[name] ?? ""] ?? null;
}

/** The engines Vigil's agents can run on (GET /v1/vigil/engines: the install's harnesses, each with
 *  the models it lists for the signed-in account). An engine that cannot list its models takes a
 *  typed model, checked when the agent runs. */
export function enginesFrom(answer: unknown): EngineOption[] {
  const rows = (getIn(answer, "engines") ?? []) as { engine?: string; kind?: string; verified?: boolean; ready?: boolean; description?: string;
                                                    models?: (string | null)[]; models_listed?: boolean }[];
  if (!Array.isArray(rows)) return [];
  return rows.filter((r) => r?.engine).map((r) => ({
    // Ready = connected or signed in on this install (not the registry's "verified" flag).
    engine: String(r.engine), label: String(r.engine), working: Boolean(r.ready ?? r.verified),
    models: (r.models ?? []).filter((m): m is string => Boolean(m)), description: r.description ?? "",
    listed: Boolean(r.models_listed), cli: r.kind === "cli",
  }));
}

// ── runs and retention ─────────────────────────────────────────────────────────────────────────

export function fmtBytes(n: number | null | undefined): string {
  const b = Number(n ?? 0);
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(b < 10 * 1024 ? 1 : 0)} KB`;
  if (b < 1024 ** 3) return `${(b / 1024 / 1024).toFixed(b < 10 * 1024 ** 2 ? 1 : 0)} MB`;
  return `${(b / 1024 ** 3).toFixed(1)} GB`;
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
/** "Dec 29" (UTC: the store's expiry is a UTC instant and the sweeper runs on UTC days). */
export function shortDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return `${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()}`;
}

/** "Dec 1–7" for a run's period ("Dec 28 – Jan 3" across months). */
export function periodText(start: string | null | undefined, end: string | null | undefined): string {
  if (!start || !end) return start ? shortDate(start) : "—";
  const a = new Date(start);
  // The period end is exclusive (the next period's start): the last day shown is the day before.
  const b = new Date(new Date(end).getTime() - 1000);
  if (Number.isNaN(a.getTime()) || Number.isNaN(b.getTime())) return "—";
  if (a.getUTCMonth() === b.getUTCMonth() && a.getUTCFullYear() === b.getUTCFullYear()) {
    return a.getUTCDate() === b.getUTCDate() ? shortDate(start) : `${MONTHS[a.getUTCMonth()]} ${a.getUTCDate()}–${b.getUTCDate()}`;
  }
  return `${shortDate(start)} – ${MONTHS[b.getUTCMonth()]} ${b.getUTCDate()}`;
}

/** What retention says about a run: "kept until Dec 29", "on legal hold", or its tombstone. */
export function keptText(run: Pick<VigilRun, "expires_at" | "legal_hold" | "tombstone">): string {
  if (run.tombstone) return `deleted on ${shortDate(run.tombstone.deleted_at)} by retention`;
  if (run.legal_hold) return "on legal hold (kept past retention)";
  return `kept until ${shortDate(run.expires_at)}`;
}

/** A run's display folder, as the wireframe shows it: never the store's own location. */
export function runFolder(run: Pick<VigilRun, "task_id" | "run_id" | "period_start">): string {
  return `vigil://${run.task_id}/${(run.period_start ?? "").slice(0, 10) || "period"}/${run.run_id}`;
}

/**
 * Which regions a group rule would pick: the live count beside a rule being drafted. The same
 * matching as the engine (regions.py `_matches`); the engine's answer after Apply is the truth.
 * An invalid regex picks nothing.
 */
export function ruleMatches(rule: GroupRule | null, regions: Pick<VigilRegion, "key" | "labels" | "status" | "traffic_weight">[],
                            now: number = Date.now(), otherRules: GroupRule[] = []): string[] {
  if (!rule) return [];
  const live = regions.filter((r) => r.status !== "retired");
  switch (rule.kind) {
    case "regex": {
      let re: RegExp;
      try { re = new RegExp(rule.pattern); } catch { return []; }
      return regions.filter((r) => re.test(r.key)).map((r) => r.key);
    }
    case "label":
      return regions.filter((r) => {
        const v = r.labels?.[rule.label];
        if (v === undefined) return false;
        return rule.in?.length ? rule.in.includes(v) : v === rule.equals;
      }).map((r) => r.key);
    case "top_traffic":
      return [...live].sort((a, b) => (b.traffic_weight - a.traffic_weight) || a.key.localeCompare(b.key))
        .slice(0, Math.max(0, rule.n)).map((r) => r.key);
    case "status":
      return regions.filter((r) => rule.in.includes(r.status)).map((r) => r.key);
    case "launched_within":
      return regions.filter((r) => {
        const v = r.labels?.[rule.label ?? "launched"];
        const at = v === undefined ? NaN : /^\d+(\.\d+)?$/.test(v) ? Number(v) * 1000 : Date.parse(v);
        return Number.isFinite(at) && now - at >= 0 && now - at <= rule.days * 86_400_000;
      }).map((r) => r.key);
    case "list":
      return regions.filter((r) => rule.keys.includes(r.key)).map((r) => r.key);
    case "others": {
      const placed = new Set(otherRules.filter((o) => o.kind !== "others").flatMap((o) => ruleMatches(o, regions, now)));
      return regions.filter((r) => !placed.has(r.key)).map((r) => r.key);
    }
    default:
      return [];
  }
}

type RegionItem = { key: string; display_name?: string; labels?: Record<string, string> };

/**
 * What a person pasted into Discover: a Prometheus `label_values` answer
 * (`{"status":"success","data":[…]}`), a JSON list (of keys or `{key, display_name, labels}`), or
 * a plain / CSV list (parseRegionList). Duplicates and empty keys dropped.
 */
export function parseRegionInput(text: string): RegionItem[] {
  const t = text.trim();
  if (t.startsWith("{") || t.startsWith("[")) {
    try {
      const j = JSON.parse(t) as unknown;
      const list = Array.isArray(j) ? j : Array.isArray((j as { data?: unknown })?.data) ? (j as { data: unknown[] }).data : null;
      if (list) {
        const out: RegionItem[] = [];
        const seen = new Set<string>();
        for (const v of list) {
          const item: RegionItem | null = typeof v === "string" ? { key: v.trim() }
            : v && typeof v === "object" && typeof (v as RegionItem).key === "string" ? { ...(v as RegionItem), key: (v as RegionItem).key.trim() } : null;
          if (!item?.key || seen.has(item.key)) continue;
          seen.add(item.key);
          out.push(item);
        }
        return out;
      }
    } catch { /* not JSON: read it as a list */ }
  }
  return parseRegionList(text);
}

// ── run contents (files on the store, S2 shapes: health.py HealthReport, group.py Problem) ───────

export type Rollup = {
  name: string;
  score: number | null;
  grade: string;
  availability: number | null;
  traffic: number;
  members: string[];
  worst?: string | null;
  partial?: boolean;
  why?: string[];
};

export type HealthFile = {
  model?: { name: string; version: string };
  models?: { name: string; version: string }[];
  fleet: Rollup;
  groups: Rollup[];
  regions: Rollup[];
  units?: unknown[];
  /** Per-day scores when the pipeline writes them: `days` labels, `scores[name]` one per day. */
  daily?: { days: string[]; scores: Record<string, (number | null)[]> };
};

export type ProblemFile = {
  id: string;
  signature: string;
  members: string[];
  finding_ids: string[];
  start: number;
  end: number;
  regions: string[];
  services: string[];
  signals: string[];
  severity: number;
  origin: string | null;
  origin_reason?: string;
  lead_lag?: { region?: string; lag_s?: number; [k: string]: unknown }[];
  status: string;
  previous_id?: string | null;
};

/** The report a run holds, newest version first: `report/v2.html` before `report/v1.html`. */
export function reportFiles(manifest: Pick<VigilManifest, "files"> | null | undefined, ext: "html" | "json" | "md" | "confluence.xml"): string[] {
  const re = new RegExp(`^report/v(\\d+)\\.${ext.replace(".", "\\.")}$`);
  return (manifest?.files ?? []).map((f) => f.path).filter((p) => re.test(p))
    .sort((a, b) => Number(b.match(re)?.[1] ?? 0) - Number(a.match(re)?.[1] ?? 0));
}

export function hasFile(manifest: Pick<VigilManifest, "files"> | null | undefined, path: string): boolean {
  return Boolean(manifest?.files?.some((f) => f.path === path));
}

/** Severity 0-100 in words and tone: Critical ≥ 80, High ≥ 60, Medium ≥ 40, Low. */
export function severityOf(sev: number): { word: string; tone: Tone; bar: "h" | "m" | "l" } {
  if (sev >= 80) return { word: "Critical", tone: "bad", bar: "h" };
  if (sev >= 60) return { word: "High", tone: "bad", bar: "h" };
  if (sev >= 40) return { word: "Medium", tone: "warn", bar: "m" };
  return { word: "Low", tone: "info", bar: "l" };
}

/** "99.93%" from a 0-1 availability (null → "—"). */
export function availText(a: number | null | undefined, digits = 2): string {
  if (a === null || a === undefined || !Number.isFinite(a)) return "—";
  return `${(a * 100).toFixed(digits)}%`;
}

// ── the run view: what a run's files say about each step and each region ───────────────────────

export type StepKey = "scope" | "collect" | "group" | "health" | "validate" | "render" | "rca";
export type StepDef = { key: StepKey; name: string; model: boolean; tok: string; evidence: (path: string) => boolean };

/** The pipeline as the run view draws it (DESIGN §7), and the files that prove each step ran. */
export const STEPS: StepDef[] = [
  { key: "scope", name: "Scope", model: false, tok: "0 tok", evidence: (p) => p === "scope.json" },
  { key: "collect", name: "Collect + Detect", model: false, tok: "0 tok",
    evidence: (p) => p.startsWith("collect/") || p.startsWith("coverage/") || p === "findings.jsonl" },
  { key: "group", name: "Peers + Group", model: false, tok: "0 tok", evidence: (p) => p === "problems.json" },
  { key: "health", name: "Health", model: false, tok: "0 tok", evidence: (p) => p === "health.json" },
  { key: "validate", name: "Validate", model: true, tok: "model on ties", evidence: (p) => p === "validation.jsonl" },
  { key: "render", name: "Render · Approve", model: false, tok: "0 tok", evidence: (p) => /^report\/v\d+\./.test(p) },
  { key: "rca", name: "Root cause", model: true, tok: "capped", evidence: (p) => p.startsWith("rca/") },
];

export type StepView = { key: StepKey; name: string; model: boolean; tok: string; state: "done" | "running" | "failed" | "todo";
                         files: string[] };

/**
 * Each step's state from the files the run wrote. A running run: the steps with files are done,
 * the first without is running. A failed run: that one failed. A complete run: a step with no
 * files did not run (no findings to validate, no critical problem for root cause): todo.
 */
export function stepsFromFiles(paths: string[], status: string): StepView[] {
  const out: StepView[] = STEPS.map((s) => {
    const files = paths.filter(s.evidence);
    return { key: s.key, name: s.name, model: s.model, tok: s.tok, state: files.length ? "done" : "todo", files };
  });
  if (status === "running" || status === "failed") {
    // Everything up to the last step with files is done; the next is where it is (or stopped).
    let last = -1;
    out.forEach((s, i) => { if (s.state === "done") last = i; });
    const next = out[last + 1];
    if (next) next.state = status === "running" ? "running" : "failed";
  }
  return out;
}

export type RegionInScope = { key: string; tier: number; groups: string[] };

/** The regions a run covers: scope.json's list when it has one, else the folders it wrote. */
export function regionsInScope(scope: unknown, paths: string[], catalogue: Pick<VigilRegion, "key" | "tier" | "groups">[]): RegionInScope[] {
  const cat = new Map(catalogue.map((r) => [r.key, r]));
  const listed = (getIn(scope, "regions") ?? []) as unknown[];
  const keys: string[] = [];
  if (Array.isArray(listed)) {
    for (const r of listed) {
      const k = typeof r === "string" ? r : r && typeof r === "object" ? String((r as { key?: unknown }).key ?? "") : "";
      if (k && !keys.includes(k)) keys.push(k);
    }
  }
  if (!keys.length) {
    for (const p of paths) {
      const m = p.match(/^(?:collect\/([^/]+)\/|coverage\/([^/]+)\.json$)/);
      const k = m?.[1] ?? m?.[2];
      if (k && !keys.includes(k)) keys.push(k);
    }
  }
  return keys.map((k) => {
    const fromScope = Array.isArray(listed) ? listed.find((r) => r && typeof r === "object" && (r as { key?: unknown }).key === k) as Partial<RegionInScope> | undefined : undefined;
    const c = cat.get(k);
    return { key: k, tier: Number(fromScope?.tier ?? c?.tier ?? 2), groups: (fromScope?.groups as string[] | undefined) ?? c?.groups ?? [] };
  });
}

export type LaneView = { name: string; tier: number | null; regions: { key: string; state: "done" | "running" | "queued" | "failed" }[] };

/**
 * One lane per group (tier order), each region in its lowest-tier group once; regions in no group
 * share a lane per tier. A region with collected files is done; one whose coverage file exists
 * with nothing collected was not collected (failed); while the run runs, the next `atOnce` are
 * running and the rest queued; once it ended, an uncollected region was not collected.
 */
export function lanesFor(regions: RegionInScope[], paths: string[], groupTiers: Record<string, number | null>, status: string,
                         atOnce = 1): LaneView[] {
  const collected = new Set<string>();
  const covered = new Set<string>();
  for (const p of paths) {
    const c = p.match(/^collect\/([^/]+)\//);
    if (c) collected.add(c[1]);
    const v = p.match(/^coverage\/([^/]+)\.json$/);
    if (v) covered.add(v[1]);
  }
  const lanes = new Map<string, LaneView>();
  const ordered = [...regions].sort((a, b) => a.tier - b.tier || a.key.localeCompare(b.key));
  // Shards start in tier order, `atOnce` at a time: the first uncollected ones are the running ones.
  let runningLeft = status === "running" ? Math.max(1, atOnce) : 0;
  for (const r of ordered) {
    const group = [...r.groups].sort((a, b) => (groupTiers[a] ?? 9) - (groupTiers[b] ?? 9) || a.localeCompare(b))[0];
    const name = group ?? `Priority ${r.tier}`;
    const lane = lanes.get(name) ?? { name, tier: group ? (groupTiers[group] ?? r.tier) : r.tier, regions: [] };
    let state: "done" | "running" | "queued" | "failed";
    if (collected.has(r.key)) state = "done";
    else if (covered.has(r.key) || status !== "running") state = "failed";
    else if (runningLeft > 0) { state = "running"; runningLeft -= 1; }
    else state = "queued";
    lane.regions.push({ key: r.key, state });
    lanes.set(name, lane);
  }
  return [...lanes.values()].sort((a, b) => (a.tier ?? 9) - (b.tier ?? 9) || a.name.localeCompare(b.name));
}

/** A region key the catalogue accepts (regions.py KEY_RE): checked before anything is sent. */
export const REGION_KEY_RE = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
export const validRegionKey = (key: string) => REGION_KEY_RE.test(key);

// ── S4: sources, signal sets, tasks, reports (apps/api/app/routers/vigil.py) ───────────────────

export type SourceKind = "prometheus" | "mimir" | "victoriametrics" | "thanos" | "grafana" | "boss_floor" | "mcp";
export const SOURCE_KINDS: { kind: SourceKind; label: string; tip: string }[] = [
  { kind: "prometheus", label: "Prometheus", tip: "Prometheus, or anything that answers its query API" },
  { kind: "grafana", label: "Grafana", tip: "Any datasource behind Grafana, through its query API" },
  { kind: "mimir", label: "Mimir", tip: "Grafana Mimir (Prometheus API)" },
  { kind: "victoriametrics", label: "VictoriaMetrics", tip: "VictoriaMetrics (Prometheus API)" },
  { kind: "thanos", label: "Thanos", tip: "Thanos Query (Prometheus API)" },
  { kind: "mcp", label: "MCP connection", tip: "Read dashboards and metrics with a delegated Operations connection" },
  { kind: "boss_floor", label: "BOSS metrics", tip: "The metrics BOSS itself stores for a project (OTLP, remote write, the demo fleet)" },
];
export type VigilSource = { id: string; name: string; kind: SourceKind; config: Record<string, unknown>; secret_ref?: string | null;
  /** Archived (v1.5.3): kept for the tasks that read it, never offered to a new one. */
  archived?: boolean; archived_at?: string | null; has_secret?: boolean;
  /** The live tasks that read it. */
  used_by?: { id: string; name: string }[] };

/** The sources a person may pick for a new task, or a change of source: never an archived one. */
export function pickableSources(list: VigilSource[] | null | undefined, keep: string | null = null): VigilSource[] {
  return (list ?? []).filter((x) => !x.archived || x.id === keep);
}
export const sourceUrl = (id: string) => `/v1/vigil/sources/${encodeURIComponent(id)}`;

export type SignalDraft = {
  id: string; title: string; query: string; datasource: Record<string, string>; kind: string; direction: string;
  unit: string | null; plane: string | null; quantile: number | null; confidence: number; counter: boolean;
  needs_review: boolean; reasons: string[]; panel_id: number | null; panel_title: string;
  /** S2 (P1): the signal's Sev2/Sev3 lines, the way that is bad, how long a breach must last, and
   *  where they came from (the panel's lines, a Grafana alert rule, or a person). */
  thresholds?: SignalThresholds | null;
  /** S2's own shapes: the import's `threshold` ({sev2, sev3, direction up|down, persistence_s,
   *  source steps|legacy|alert|manual, why, conflict}) and the flat fields on the stored signal. */
  threshold?: { sev2?: number | null; sev3?: number | null; direction?: string | null; persistence_s?: number | null;
                source?: string | null; why?: string | null; conflict?: boolean } | null;
  sev2?: number | null; sev3?: number | null; threshold_direction?: string | null; threshold_persistence_s?: number | null;
  /** The service the panel watches, when the import could tell. */
  service?: string | null;
};
export type SignalSet = {
  id: string; name: string; source_id: string | null; dashboard_uid: string | null; imported_from: string;
  region_variable: string | null; region_label: string | null; version: number; signal_count: number;
  updated_at: string | null; signals?: SignalDraft[]; variables?: unknown[];
  /** Only on the import answer: the signals rules could not classify, and panels skipped. */
  needs_review?: string[]; skipped?: { title?: string; reason?: string }[];
};
export type SignalDiff = { added: SignalDraft[]; removed: SignalDraft[]; changed: { id: string; new_id: string; fields: string[]; new: SignalDraft }[];
                           unchanged: string[]; empty: boolean; applied: boolean; version: number };

export type TaskSchedule = { cadence?: "hourly" | "daily" | "weekly"; minute?: number; hour?: number; weekday?: number | null;
                             timezone?: string; cron?: string };
export type TaskDefinition = {
  name: string; description?: string; signal_set_id: string;
  /** The task's signal sets (dashboards), the first the primary; an older task has only signal_set_id. */
  signal_set_ids?: string[];
  source_id?: string; region_selector: RegionSelector;
  health_model?: { standard: boolean; skills: ({ skill_key: string; version?: number } | Record<string, unknown>)[] }; period?: { days: number; step_s?: number };
  outputs?: { internal: true; confluence?: { space: string; title?: string } | null };
  retention_days?: number | null; budget_usd?: number | null; run_as?: "service" | "person";
  settings?: Record<string, unknown>; approval?: { publish: "auto" | "person" }; schedule?: TaskSchedule | null;
};
/** Whether a scheduled run can act (vigil/tasks.py schedule_authority): the standing grant the
 *  schedule is linked to, or none / ended, in words. */
export type ScheduleAuthority = { state: "linked" | "expired" | "none"; words: string; grant_id?: string; purpose?: string;
                                  scope?: string; linked_by?: string | null; expires_at?: string | null; status?: string };
export type TaskScheduleView = { id: string; enabled: boolean; describes: string; next_run_at: string | null;
                                 last_run_at: string | null; last_error: string | null; authority?: ScheduleAuthority };
export type VigilTask = {
  id: string; org_id: string; project_id: string; name: string; status: "active" | "paused" | "archived"; version: number;
  /** The metric source it reads, and whether that source is archived (the task says so). */
  source?: { id: string; name: string; archived: boolean } | null;
  schedule_id: string | null; created_by: string; created_at: string | null; updated_at: string | null;
  schedule: TaskScheduleView | null; definition?: TaskDefinition | null;
  last_run?: { run_id: string; status: string; version: number; period_end: string | null; counts: Record<string, number> } | null;
};
export type TaskRun = {
  workflow_run_id: string; task_version: number; vigil_run_id: string | null; trigger: string; period_start: string | null;
  period_end: string | null; dry_run: boolean; actor: string; created_at: string | null; workflow_status: string | null;
  vigil_status: string | null; report_version: number | null; counts: Record<string, number>;
};
export type StartedRun = { workflow_run_id: string; vigil_run_id: string | null; duplicate: boolean; task_version: number; trigger?: string };

export const sourcesUrl = () => `${VIGIL}/sources`;
export const signalSetsUrl = () => `${VIGIL}/signal-sets`;
export const signalSetUrl = (id: string) => `${VIGIL}/signal-sets/${enc(id)}`;
export const tasksUrl = () => `${VIGIL}/tasks`;
export const sampleTaskUrl = () => `${VIGIL}/sample-task`;

/** A dry run (preview) runs the deterministic checks only, never the validator agent (BOSSAPP-1689). */
export const PREVIEW_AGENT_SKIPPED = "agent check skipped in preview";

// ── the workflow behind every task and run (BOSSAPP-1689) ─────────────────────────────────────

/** The catalogue workflow every Vigil task runs, in the Operations project. */
export const VIGIL_WORKFLOW_KEY = "vigil_health_anomaly_report";
/** The demo-fleet load's workflow, in the same project. */
export const VIGIL_DEMO_WORKFLOW_KEY = "vigil_demo_fleet";

const CLEAR_VIGIL = { task: null, run: null, view: null, problem: null, new: null, sample: null, step: null } as const;

/** URL params that open the Operations project's workflow (its steps, versions and runs) in Workflows. */
export function workflowParams(projectId: string, key: string = VIGIL_WORKFLOW_KEY): Record<string, string | null> {
  return { ...CLEAR_VIGIL, area: "delivery_workflows", project_id: projectId, wf: key, tab: "library", wfr: null };
}

/** URL params that open one exact workflow run of a Vigil task in Workflows. */
export function workflowRunParams(projectId: string, workflowRunId: string): Record<string, string | null> {
  return { ...CLEAR_VIGIL, area: "delivery_workflows", project_id: projectId, wf: null, tab: "runs", wfr: workflowRunId };
}

/** The built-in sample task (GET /v1/vigil/sample-task): read-only, "Use this sample" makes a real one. */
export type SampleTask = {
  id: string; name: string; read_only: boolean; built_in: boolean; summary: string;
  definition: Record<string, unknown>;
  trigger: { schedule: string; run_now: string; api: string[] };
  workflow: { key: string; name: string; project: string; steps: { id: string; capability: string }[] };
  expected: { threshold_breaches: string[]; problems: string[]; pattern_shifts: string[]; not_reported: string[]; files: string[] };
  doc: string; needs: string[];
};
export const taskUrl = (id: string) => `${VIGIL}/tasks/${enc(id)}`;
export const taskRunsUrl = (id: string, limit = 30) => `${VIGIL}/tasks/${enc(id)}/runs?limit=${limit}`;
export const taskVersionsUrl = (id: string) => `${VIGIL}/tasks/${enc(id)}/versions`;
export const reportUrl = (runId: string, fmt: "json" | "html" | "markdown" | "confluence") => `${VIGIL}/reports/${enc(runId)}/${fmt}`;

/** A schedule from the New task form: weekly (0 is Monday), daily, or none (on demand). */
export function scheduleOf(s: { kind: "on_demand" | "daily" | "weekly"; time: string; day: number; tz: string }): TaskSchedule | null {
  if (s.kind === "on_demand") return null;
  const [h, m] = s.time.split(":").map((x) => Number(x) || 0);
  return s.kind === "daily" ? { cadence: "daily", hour: h, minute: m, timezone: s.tz }
    : { cadence: "weekly", hour: h, minute: m, weekday: s.day, timezone: s.tz };
}

/** A region selector in words, as the Tasks list shows it ("Highest traffic, Newest regions · priority ≤ 1"). */
export function selectorText(sel: RegionSelector | null | undefined): string {
  if (!sel) return "—";
  if (sel.all) return `All active${sel.exclude?.length ? `, not ${sel.exclude.join(", ")}` : ""}`;
  const parts = [...(sel.groups ?? [])];
  if (sel.tiers?.length) parts.push(`priority ${sel.tiers.join(", ")}`);
  if (sel.max_tier !== undefined) parts.push(`priority ≤ ${sel.max_tier}`);
  if (sel.include?.length) parts.push(...sel.include);
  return (parts.join(", ") || "—") + (sel.exclude?.length ? ` (not ${sel.exclude.join(", ")})` : "");
}

// ── the report document (anomaly_report.v1, vigil/report.py) ───────────────────────────────────

export type ReportFinding = {
  id: string; kind: string; direction: string; signal: string | null; region: string | null; service: string | null;
  start: string | null; end: string | null; start_ts: number; end_ts: number; observed: number | null; expected: number | null;
  magnitude_rel: number | null; z: number | null; severity: number; detectors: string[]; verdict: string;
  /** verify.py Check.as_dict: {check, result: agree | disagree | skipped, detail}. */
  checks: { check?: string; result?: string; detail?: string; name?: string; ok?: boolean; passed?: boolean; verdict?: string; [k: string]: unknown }[];
  notes: string[];
  /** S5: who settled a disagreement between the checks, and what it said. */
  adjudicated_by?: string | null;
  verdict_note?: string;
  /** Hard rules only: the series has under 3 days of history (S2 profiling). */
  learning_baseline?: boolean;
};
export type Sparkline = { finding_id: string; t: number[]; v: (number | null)[]; band_lo: (number | null)[]; band_hi: (number | null)[];
                          window: [number, number]; unit: string | null; signal: string };
export type ReportProblem = {
  id: string; title: string; severity: number; status: string; previous_id: string | null; regions: string[]; services: string[];
  signals: string[]; start: string | null; end: string | null; region_tier: number;
  origin: { finding_id: string | null; reason: string }; verdict: string; findings: ReportFinding[];
  sparkline: Sparkline | null; tickets: { key?: string; title?: string; url?: string; [k: string]: unknown }[];
  root_cause: Record<string, unknown> | null;
  /** One row per deterministic check over the whole problem (report.problem_validation). */
  validation?: ValidationRow[];
};
export type ValidationRow = { check: string; result: "agree" | "disagree" | "skipped"; ok: boolean | null; agree: number;
                              disagree: number; skipped: number; detail: string; regions: string[] };

const CHECK_WORDS: Record<string, string> = {
  requery: "Re-query", changepoint: "Change point", coverage: "Coverage", alternate_source: "Second source",
  baseline: "Baseline", peers: "Peers", changes: "Known changes", exclusions: "Exclusions" };

/** The Validation panel: one row per check with its real result, from the report's own
 *  `validation` rows, or folded from the findings' checks for an older report. */
export function validationRows(p: Pick<ReportProblem, "findings" | "validation">): (ValidationRow & { label: string; word: string })[] {
  let rows = p.validation;
  if (!rows) {
    const by = new Map<string, ValidationRow>();
    for (const f of p.findings) for (const c of f.checks) {
      const name = String(c.check ?? c.name ?? "check");
      const row = by.get(name) ?? { check: name, result: "skipped", ok: null, agree: 0, disagree: 0, skipped: 0, detail: "", regions: [] };
      const res = String(c.result ?? (c.ok === true ? "agree" : c.ok === false ? "disagree" : "skipped"));
      const k = res === "agree" || res === "disagree" ? res : "skipped";
      row[k] += 1;
      if (k === "disagree" && f.region && !row.regions.includes(f.region)) row.regions.push(f.region);
      if (!row.detail && c.detail) row.detail = String(c.detail);
      by.set(name, row);
    }
    rows = [...by.values()].map((r) => ({ ...r, result: r.disagree ? "disagree" : r.agree ? "agree" : "skipped",
                                          ok: r.disagree ? false : r.agree ? true : null }));
  }
  return rows.map((r) => {
    const ran = r.agree + r.disagree;
    const word = r.result === "disagree" ? `disagrees${ran > 1 ? ` (${r.disagree} of ${ran})` : ""}`
      : r.result === "agree" ? `agrees${ran > 1 ? ` (${ran})` : ""}` : "skipped";
    return { ...r, label: CHECK_WORDS[r.check] ?? r.check.replace(/_/g, " "), word };
  });
}
/** A dry run's preview (P1 acceptance B2): which regions it read and why, and one chart per signal. */
export type PreviewDoc = {
  picked_by?: "you" | "breaches" | "traffic" | string; regions?: string[]; candidates?: string[];
  scores?: Record<string, number>;
  signals?: Record<string, { region?: string | null; service?: string | null; t: number[]; v: (number | null)[];
                             unit?: string | null; threshold_lines?: { sev: number; value: number }[] }>;
};

export const PREVIEW_PICKED_WORDS: Record<string, string> = {
  you: "the regions you picked",
  breaches: "the regions whose signals crossed their own lines most this period",
  traffic: "no region crossed a line this period, so the busiest regions",
};

/** Why THESE regions were read, in words, with each picked region's crossing score when the
 *  pick was by breaches ("picked: most Sev2/Sev3 crossings this week · eu-central-1 18"). Only
 *  the picked regions are named: the scores of other candidates are never shown, and an
 *  unrestricted run's preview never holds a restricted region (pipeline.public_scope). */
export function previewPickedText(p: PreviewDoc | null | undefined): string {
  if (!p?.regions?.length) return "";
  const why = PREVIEW_PICKED_WORDS[p.picked_by ?? ""] ?? "the first regions in run order";
  if (p.picked_by !== "breaches") return `Read ${p.regions.join(", ")}: ${why}.`;
  const scored = p.regions.map((r) => [r, p.scores?.[r]] as const).filter(([, s]) => typeof s === "number" && s > 0);
  const detail = scored.length ? ` · ${scored.map(([r, s]) => `${r} ${Math.round(s as number)}`).join(", ")} (a point past Sev2 counts 2, past Sev3 1)` : "";
  return `Read ${p.regions.join(", ")}: picked for the most Sev2/Sev3 crossings this period${detail}.`;
}

export type ReportDoc = {
  schema: "anomaly_report.v1"; version: number; dry_run: boolean; preview?: PreviewDoc;
  task: { id: string; name: string; version: number }; period: { start: string; end: string; start_ts: number; end_ts: number };
  generated_at: string; available_until: string; summary: string;
  fleet: { grade: string; score: number | null; availability: number | null; availability_last_week: number | null;
           availability_4w_avg: number | null; why: string[]; regions_total: number; regions_collected: number;
           not_collected: { region: string; reason: string }[]; partial: boolean };
  groups: { name: string; grade: string; score: number | null; availability: number | null; worst_region: string | null;
            availability_data: number | null; availability_control: number | null; regions: string[]; why: string[];
            partial: boolean; tier: number }[];
  regions: { region: string; grade: string; score: number | null; availability: number | null; tier: number; groups: string[]; why: string[] }[];
  /** Region-level notices (S2 via S4): today `timezone_suspect`, structured. */
  notices?: Notice[];
  heatmap: { days?: string[]; rows?: { region: string; tier: number | null; groups: string[]; cells: { day: string; grade: string; score: number | null }[] }[] };
  problems: { new: ReportProblem[]; ongoing: ReportProblem[]; recurring: ReportProblem[]; resolved: Record<string, unknown>[];
              counts: Record<string, number> };
  pattern_shifts: ReportFinding[];
  /** S5: hours with unusually many tickets that no problem explains. */
  incidents?: { key: string; title: string; url: string; severity: number; regions: string[];
    created_at: string; reported_cause?: string; reported_impact?: string; mitigation?: string;
    metric_matches: { id: string; reasons: string[] }[];
    entity_matches?: { rule: string; weekly_entities: number; nearby_entities: number; alarm_tickets: string[] }[];
    alarm_checks?: { rule: string; status: string; entity_label: string; positive_entities?: number; grafana_url?: string }[];
    window_evidence?: { signal: string; samples: number; peak: number | null; anchor: string; grafana_url?: string }[] }[];
  ticket_coverage?: { seen: number; notes: string[] };
  weekly_trends?: { region: string; signal: string; unit?: string | null; current: number; previous: number;
    series: number; coverage: number; change_pct: number | null; excursion_days?: number;
    grafana_url?: string; excursion_url?: string; peak_url?: string; trough_url?: string }[];
  customer_impact_spikes?: { start: string; end: string; count: number; usual_per_hour: number; common_words?: string[]; keys?: string[] }[];
  actions: { problem_id: string; action: string; why: string; severity: number }[];
  appendix: { method: Record<string, unknown>; health_models: HealthSkillModel[]; rejected: ReportFinding[];
              inconclusive: ReportFinding[]; coverage: { region: string; status: string; reason?: string; [k: string]: unknown }[];
              cost: { tokens?: number; usd?: number }; retention: string };
};

/** "Mon" … for a heatmap day "2026-12-01" (UTC). */
export function dayLabel(day: string): string {
  const d = new Date(`${day}T00:00:00Z`);
  return Number.isNaN(d.getTime()) ? day : ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][d.getUTCDay()];
}

/** Every open problem of a report, most severe first (new, then ongoing, then recurring). */
export function openProblems(doc: ReportDoc | null | undefined): ReportProblem[] {
  if (!doc) return [];
  return [...doc.problems.new, ...doc.problems.ongoing, ...doc.problems.recurring]
    .sort((a, b) => b.severity - a.severity || a.region_tier - b.region_tier);
}


// ── region timezones and the learning baseline ─────────────────────────────────────────────────

function offsetText(v: number | string | null | undefined): string | null {
  if (v === null || v === undefined || v === "") return null;
  if (typeof v === "string") return v;
  if (!Number.isFinite(v) || v === 0) return null;
  const h = Math.trunc(v), m = Math.round(Math.abs(v - h) * 60);
  return `${v > 0 ? "+" : "-"}${Math.abs(h)}${m ? `:${String(m).padStart(2, "0")}` : ""}h`;
}

/**
 * What the engine doubts about a region's timezone, in words, or null when it has no doubt. The
 * suggestion is the zone it would use instead, or the offset its traffic peaks sit at.
 */
export function timezoneSuspect(r: Pick<VigilRegion, "timezone" | "timezone_suspect">): { text: string; suggest: string | null; short?: string | null } | null {
  const s = r.timezone_suspect;
  if (!s) return null;
  const zone = r.timezone || "UTC";
  if (s === true) return { text: `Its traffic does not peak when ${zone} says it should: check the timezone.`, suggest: null };
  const off = offsetText(s.suggested_offset ?? s.suggested_offset_h ?? s.offset_h);
  const suggest = s.suggested_timezone || null;
  const what = suggest && off ? `${suggest} (${off} from ${zone})` : suggest ? suggest : off ? `${off} from ${zone}` : null;
  const text = what ? `Its traffic peaks look shifted: suggested ${what}.` : `Its traffic does not peak when ${zone} says it should: check the timezone.`;
  return { text: s.reason ? `${text} ${s.reason}` : text, suggest, short: suggest ?? (off ? `UTC${off.replace(/h$/, "")}` : null) };
}

/** S2 profiling: a series with under 3 days of history runs hard rules only ("learning baseline").
 *  A finding says so in its notes (or a flag); the console marks it so nobody reads it as a
 *  statistical finding. */
export const LEARNING_BASELINE_TIP = "Under 3 days of history: only the hard rules ran. Statistical detection starts once the baseline is learned.";
export function isLearningBaseline(f: { notes?: string[] | null; learning_baseline?: boolean | null }): boolean {
  return Boolean(f.learning_baseline) || (f.notes ?? []).some((n) => /learning baseline/i.test(n));
}

/** What a failed run-content read means, in words (S1: run_content:read; restricted runs 404). */
export function contentReadError(status: number | null | undefined, error: string | null): string | null {
  if (!error) return null;
  if (status === 403) return "Opening a run's reports and files needs run content access (owners, admins and operators have it).";
  if (status === 404) return null;
  return error;
}

// ── legal hold (S1, BOSSAPP-1675) ───────────────────────────────────────────────────────────

/**
 * Operation Vigil (BOSSAPP-1675). A run's legal hold: PUT /v1/vigil/runs/{id}/legal-hold, which
 * needs vigil:legal_hold (owner, admin) and a fresh second factor. The press goes through apiWrite,
 * so the step-up sheet opens on the press (and only then) when the API answers step_up_required.
 * Held files are never deleted by retention; every change is audited.
 */
export type LegalHoldResult = { ok: true; legalHold: boolean } | { ok: false; error: string };

export async function setLegalHold(runId: string, on: boolean, reason = ""): Promise<LegalHoldResult> {
  try {
    const r = await apiWrite(`/v1/vigil/runs/${encodeURIComponent(runId)}/legal-hold`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ on, reason }),
    }, { press: { scope: "vigil-legal-hold", label: on ? "Hold" : "Release hold" } });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const detail = (body as { detail?: unknown; message?: string }).detail;
      return { ok: false, error: String((body as { message?: string }).message ?? (typeof detail === "string" ? detail : `BOSS answered ${r.status}`)) };
    }
    return { ok: true, legalHold: Boolean((body as { run?: { legal_hold?: boolean } }).run?.legal_hold) };
  } catch (error) {
    return { ok: false, error: error instanceof Error ? error.message : String(error) };
  }
}


export type Notice = { kind: string; region: string | null; suggested_timezone?: string | null; suggested_offset_h?: number | null;
                       gain?: number | null };

/** Every region the report says may have the wrong timezone, from its structured notices
 *  (`timezone_suspect`: the region is read in UTC but its busy hours fit another zone). */
export function suspectsFromReport(doc: Pick<ReportDoc, "notices"> | null | undefined): Record<string, TimezoneSuspect> {
  const out: Record<string, TimezoneSuspect> = {};
  for (const n of doc?.notices ?? []) {
    if (n.kind !== "timezone_suspect" || !n.region || out[n.region]) continue;
    out[n.region] = { suggested_timezone: n.suggested_timezone ?? null, suggested_offset_h: n.suggested_offset_h ?? null };
  }
  return out;
}

/** A region with the suspicion the latest report raised about it, unless its timezone was set
 *  since (a region already on a named zone other than UTC is not second-guessed by an old run). */
export function withSuspect<R extends Pick<VigilRegion, "key" | "timezone" | "timezone_suspect">>(r: R, suspects: Record<string, TimezoneSuspect>): R {
  if (r.timezone_suspect) return r;
  const zone = r.timezone || "UTC";
  const s = suspects[r.key];
  return s && /^(UTC|Etc\/UTC|GMT)$/i.test(zone) ? { ...r, timezone_suspect: s } : r;
}


// ── S4: the run's pipeline while it runs, signal corrections, the Confluence approval view ────

export type PipelineStep = { step_id: string; kind: string; status: string; started_at: string | null; completed_at: string | null;
                             duration_s: number | null; tokens: number; cost_usd: number; attempts: number; items: number; last_error: string | null;
                             regions_done?: number; regions_total?: number };
export type PipelineLane = { region: string | null; tier: number | null; index: number; status: "queued" | "running" | string;
                             series: number | null; findings: number | null; reason: string | null; seconds: number | null };
export type PipelineView = { workflow_run_id: string; vigil_run_id: string | null; workflow_status: string | null; vigil_status: string | null;
                             report_version: number | null; trigger: string; dry_run: boolean; counts: Record<string, number>;
                             steps: PipelineStep[]; lanes: PipelineLane[]; totals: { tokens: number; cost_usd: number } };
export const taskPipelineUrl = (taskId: string, workflowRunId: string) =>
  `${VIGIL}/tasks/${enc(taskId)}/runs/${enc(workflowRunId)}/pipeline`;

/** The pipeline's steps as the run view draws them: name, whether a model may run, words. */
const STEP_WORDS: Record<string, { name: string; model: boolean }> = {
  scope: { name: "Scope", model: false }, regions: { name: "Regions", model: false },
  collect_region: { name: "Collect + Detect", model: false }, fan_in: { name: "Peers + Group + Health", model: false },
  validate: { name: "Validate", model: true }, impact: { name: "Impact", model: false }, render: { name: "Render", model: false },
  publish: { name: "Approve · Publish", model: false }, root_cause: { name: "Root cause", model: true }, learn: { name: "Learn", model: false },
};

/** A duration in a few characters: "3 s", "4 m 10 s", "1 h 2 m". */
export function durationText(s: number | null | undefined): string {
  if (s === null || s === undefined || !Number.isFinite(s) || s < 0) return "—";
  if (s < 1) return "<1 s";
  if (s < 60) return `${Math.round(s)} s`;
  if (s < 3600) return `${Math.floor(s / 60)} m ${Math.round(s % 60)} s`;
  return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} m`;
}

export function stepState(status: string): "done" | "running" | "waiting" | "failed" | "todo" {
  const st = status.toLowerCase();
  if (["completed", "complete", "succeeded", "skipped"].includes(st)) return "done";
  if (["running", "leased"].includes(st)) return "running";
  if (["waiting", "blocked", "awaiting_approval"].includes(st)) return "waiting";
  if (["failed", "deadlettered", "cancelled"].includes(st)) return "failed";
  return "todo";
}

/** The pipeline's step rows as run-view nodes: state, time, tokens and cost per step. */
const STEP_ORDER = ["scope", "regions", "collect_region", "fan_in", "validate", "impact", "render", "publish", "root_cause", "learn"];
/** What the run's agents spent, in tokens and dollars. The agents run on the worker, outside the
 *  step rows, so the pipeline's own totals read 0; the run's counts carry the agents' totals (S5:
 *  `agent_tokens`/`agent_usd`; older runs: the root-cause and validator counts). */
export function runCost(counts: Record<string, unknown> | null | undefined, totals?: { tokens: number; cost_usd: number } | null) {
  const n = (k: string) => { const v = Number((counts ?? {})[k]); return Number.isFinite(v) ? v : 0; };
  const tokens = n("agent_tokens") || n("root_cause_tokens") + n("validator_tokens") + n("validate_tokens") || (totals?.tokens ?? 0);
  const usd = n("agent_usd") || n("root_cause_usd") + n("validator_usd") + n("validate_usd") || (totals?.cost_usd ?? 0);
  return { tokens, usd };
}

/** The validate step's budget use (v1.5.3): "$0.72 of $1.00 budget · 12 not agent-checked". */
export function validationBudgetWords(counts: Record<string, unknown> | null | undefined): string {
  const n = (k: string) => { const v = Number((counts ?? {})[k]); return Number.isFinite(v) ? v : NaN; };
  const budget = n("validator_budget_usd");
  if (!Number.isFinite(budget)) return "";
  const spent = Number.isFinite(n("validator_usd")) ? n("validator_usd") : 0;
  const left = Number.isFinite(n("not_agent_checked")) ? n("not_agent_checked") : 0;
  return `$${spent.toFixed(2)} of $${budget.toFixed(2)} budget${left ? ` · ${left} not agent-checked` : ""}`;
}

/** A step's own agent spend from the run's counts, when its row says 0 (the agent ran on the worker). */
function stepCost(stepId: string, counts: Record<string, unknown> | null | undefined): { tokens: number; usd: number; calls?: number } {
  const n = (k: string) => { const v = Number((counts ?? {})[k]); return Number.isFinite(v) ? v : 0; };
  // Per step, every attempt counted (runs.refresh_spend `step_costs`): calls, tokens in/out, $.
  // The run index holds flat numbers: step_<step>_calls / _tokens_in / _tokens_out / _usd.
  if (counts && `step_${stepId}_calls` in counts) {
    return { tokens: n(`step_${stepId}_tokens_in`) + n(`step_${stepId}_tokens_out`), usd: n(`step_${stepId}_usd`),
             calls: n(`step_${stepId}_calls`) };
  }
  if (stepId === "root_cause") return { tokens: n("root_cause_tokens"), usd: n("root_cause_usd") };
  if (stepId === "validate") return { tokens: n("validator_tokens") || n("validate_tokens"), usd: n("validator_usd") || n("validate_usd") };
  return { tokens: 0, usd: 0 };
}

/** MCP metric profiles (GET /v1/vigil/sources/profiles) and the Grafana MCP datasource pick. */
export type SourceProfile = { name: string; label: string; built_in: boolean; needs_datasource: boolean };
export type DatasourceChoice = { uid: string; name: string; type: string; default: boolean };
export const sourceProfilesUrl = () => "/v1/vigil/sources/profiles";
export type SourceTestResult = { ok: boolean; query: string; series: number; points: number; seconds?: number; start?: number; end?: number;
                                  /** Set when the signal's own query could not run: "fell back to count(up): <reason>". */
                                  fell_back?: string };
export const sourceTestUrl = (id: string) => `/v1/vigil/sources/${encodeURIComponent(id)}/test`;
/** A Test's answer in words: "3 series · 180 points in the last hour (count(up))", or "… in
 *  the hour to 30 Nov, 14:00 UTC" when the test read an earlier window (the "at" picker). */
export function sourceTestWords(r: SourceTestResult, nowS: number = Date.now() / 1000): string {
  const end = r.end;
  let when = "in the last hour";
  if (end != null && nowS - end >= 600) {
    const span = r.start != null && end - r.start > 3600 ? `${Math.round((end - r.start) / 3600)} hours` : "hour";
    // "30 Nov, 14:00" from the UTC parts: the same text on the server and in every browser.
    const d = new Date(end * 1000);
    const [day, mon] = formatMonthDay(d.toISOString()).split(" ").reverse();
    const at = `${day} ${mon}, ${String(d.getUTCHours()).padStart(2, "0")}:${String(d.getUTCMinutes()).padStart(2, "0")}`;
    when = `in the ${span} to ${at} UTC`;
  }
  const read = `${r.series} series · ${r.points.toLocaleString("en-US")} points ${when} (${r.query})`;
  return r.fell_back ? `${read} · ${r.fell_back}` : read;
}
/** The test window for an "at" time (a datetime-local value, read as UTC): the hour before it.
 *  Empty means now (the server's default). */
export function sourceTestBody(at: string): { start?: number; end?: number } {
  if (!at) return {};
  const end = Math.floor(Date.parse(`${at}:00Z`) / 1000);
  return Number.isFinite(end) ? { start: end - 3600, end } : {};
}

export type StepCost = { calls: number; tokens_in: number; tokens_out: number; usd: number };

/** A step's model spend in words: "1 agent call · 3.2k tokens · $0.21". */
export function stepCostWords(calls: number, tokens: number, usd: number): string {
  if (!calls) return "0 agent calls · statistics only";
  const tok = tokens >= 1000 ? `${(tokens / 1000).toFixed(1)}k` : String(tokens);
  return `${calls} agent call${calls === 1 ? "" : "s"} · ${tok} tokens · $${usd.toFixed(2)}`;
}

export function pipelineNodes(view: Pick<PipelineView, "steps" | "lanes"> & { counts?: Record<string, unknown> }) {
  // The workflow's order (vigil/catalogue.py), whatever order the API lists them in.
  const rank = (id: string) => { const i = STEP_ORDER.indexOf(id); return i < 0 ? STEP_ORDER.length : i; };
  return [...view.steps].sort((a, b) => rank(a.step_id) - rank(b.step_id)).map((s) => {
    const w = STEP_WORDS[s.step_id] ?? { name: s.step_id.replace(/_/g, " "), model: false };
    const own = stepCost(s.step_id, view.counts);
    const tokens = s.tokens > 0 ? s.tokens : own.tokens;
    const usd = s.tokens > 0 ? s.cost_usd : own.usd;
    const calls = (s as { agent_calls?: number }).agent_calls ?? own.calls;
    const budget = s.step_id === "validate" ? validationBudgetWords(view.counts) : "";
    const tok0 = calls !== undefined ? stepCostWords(calls, tokens, usd)
      : tokens > 0 || usd > 0 ? `${tokens >= 1000 ? `${(tokens / 1000).toFixed(1)}k` : tokens} tok · $${usd.toFixed(2)}`
      : w.model ? (s.step_id === "root_cause" ? "capped · 0 tok" : "model on ties · 0 tok") : "0 tok";
    const tok = budget ? `${tok0} · ${budget}` : tok0;
    // A lane is finished once it is collected, not collected or failed (the API says "collected").
    const finished = (st: string) => !["queued", "running", "pending", "ready", "leased", "waiting"].includes(st.toLowerCase());
    const done = s.step_id === "collect_region" ? (s.regions_done ?? view.lanes.filter((l) => finished(l.status)).length) : null;
    const total = s.regions_total ?? view.lanes.length;
    const active = view.lanes.filter((lane) => laneState(lane.status) === "running").length;
    // Wall-clock time where the step's start and end are known: a fanned-out step's own
    // duration sums its shards (acceptance D-08: "11 m 37 s" on a 3.5-minute run).
    const wall = s.started_at && s.completed_at ? (Date.parse(s.completed_at) - Date.parse(s.started_at)) / 1000 : NaN;
    return { key: s.step_id, name: w.name, state: stepState(s.status), model: w.model, tok,
             meta: durationText(Number.isFinite(wall) && wall >= 0 ? wall : s.duration_s),
             count: s.step_id === "collect_region" && total ? `${done} / ${total} finished${active ? ` · ${active} active` : ""}` : s.items > 1 ? `${s.items} items` : undefined,
             error: s.last_error, attempts: s.attempts };
  });
}

/** A region lane's state from the pipeline's word for it. */
export function laneState(status: string): "done" | "running" | "failed" | "queued" {
  const st = String(status ?? "").toLowerCase();
  if (["done", "completed", "complete", "collected", "succeeded", "skipped"].includes(st)) return "done";
  if (["running", "leased", "collecting"].includes(st)) return "running";
  if (["failed", "not_collected", "deadlettered", "no_data", "error"].includes(st)) return "failed";
  return "queued";
}

/** The pipeline's region lanes grouped as the run view draws them (one lane per group, tier order). */
export function lanesFromPipeline(lanes: PipelineLane[], catalogue: Pick<VigilRegion, "key" | "groups" | "tier">[],
                                  groupTiers: Record<string, number | null>): LaneView[] {
  const cat = new Map(catalogue.map((r) => [r.key, r]));
  const out = new Map<string, LaneView>();
  for (const l of [...lanes].sort((a, b) => a.index - b.index)) {
    const key = l.region ?? `#${l.index}`;
    const groups = cat.get(key)?.groups ?? [];
    const tier = l.tier ?? cat.get(key)?.tier ?? 2;
    const group = [...groups].sort((a, b) => (groupTiers[a] ?? 9) - (groupTiers[b] ?? 9) || a.localeCompare(b))[0];
    const name = group ?? `Priority ${tier}`;
    const lane = out.get(name) ?? { name, tier: group ? (groupTiers[group] ?? tier) : tier, regions: [] };
    const state = laneState(l.status);
    lane.regions.push({ key, state });
    out.set(name, lane);
  }
  return [...out.values()].sort((a, b) => (a.tier ?? 9) - (b.tier ?? 9) || a.name.localeCompare(b.name));
}

export const SIGNAL_KINDS = ["availability", "latency", "errors", "traffic", "saturation", "queue", "business", "other"];
export const SIGNAL_DIRECTIONS: { key: string; label: string }[] = [
  { key: "down_bad", label: "lower is bad" }, { key: "up_bad", label: "higher is bad" }, { key: "both", label: "both" }];
export const signalPath = (setId: string, signalId: string) => `${VIGIL}/signal-sets/${enc(setId)}/signals/${enc(signalId)}`;

export type PublishView = { consent_id: string; status: string; op: string | null; space: string | null; title: string | null;
                            vigil_run_id: string | null; report_path: string | null; report_version: number | null;
                            report?: "available" | "report_expired" | "unreadable" | string; detail?: string;
                            diff: string | null; page_unreadable?: string };
export const confluenceViewUrl = (runId: string, consentId: string) => `${VIGIL}/runs/${enc(runId)}/confluence/${enc(consentId)}`;

/** A decision that is a Vigil Confluence publish (vigil/publish.py): its run and consent, else null. */
export function vigilPublishOf(recommendation: Record<string, unknown> | null | undefined): { runId: string; consentId: string } | null {
  const r = recommendation ?? {};
  return typeof r.vigil_run_id === "string" && typeof r.consent_id === "string" && r.vigil_run_id && r.consent_id
    ? { runId: r.vigil_run_id, consentId: r.consent_id } : null;
}

// ── S5: health skills, root cause, Create fix, feedback ─────────────────────────────────────────

export type HealthSkillItem = { skill_key: string; label: string; summary: string; enabled: boolean; version: number | null;
                                name: string | null; services: string[] | "*" | null };
export type HealthSkillModel = { name?: string; version?: string | number; services?: string[] | "*"; skill_key?: string;
                                 investigate?: { repos?: { name?: string; repo?: string; path?: string; service?: string; [k: string]: unknown }[];
                                                 logs?: { source?: string; query?: string; service?: string; [k: string]: unknown }[];
                                                 hosts?: { name?: string; service?: string; kind?: string; mcp_server?: string; secret_ref?: string; [k: string]: unknown }[];
                                                 runbooks?: ({ url?: string; title?: string; service?: string } | string)[];
                                                 owners?: { team?: string; oncall?: string; channel?: string; [k: string]: unknown }[] };
                                 [k: string]: unknown };
export type SkillProposal = { skill_key: string; status: string; decision_id: string; consent_id: string; diff: string; origin: string;
                              live: { ok: boolean; checks?: { sli?: string; signal?: string; returns_data?: boolean; plausible?: boolean; note?: string }[]; error?: string } | null;
                              review: { by?: string; note?: string } | null; document: string;
                              /** Said before approving, e.g. "no SLI returns any data" (#549 re-test). */
                              warnings?: string[] };
/** A Draft with BOSS / import / repo job: the skill-author agent runs on the worker (S5, N-2). */
export type SkillJob = { job_id: string | null; status: "running" | "proposed" | "failed"; agent_run_status?: string;
                         proposal?: SkillProposal; error?: string; problems?: string[];
                         cost?: { tokens?: number; usd?: number; engine?: string; model?: string } };
export const healthSkillJobUrl = (id: string) => `${VIGIL}/health-skills/jobs/${enc(id)}`;
/** The newest Draft with BOSS / import / repo jobs and how each ended (#549 re-test P-2). */
export type RecentSkillJob = { job_id: string; status: "running" | "proposed" | "failed"; agent_run_status?: string;
                               name?: string | null; origin?: string | null; draft?: boolean; error?: string | null;
                               problems?: string[]; consent_id?: string | null; created_at?: string | null };
export const healthSkillJobsUrl = () => `${VIGIL}/health-skills/jobs`;
/** A problem's root-cause card and every attempt, newest first (S5, N-3). */
export type RootCauseAttempt = { status?: string; summary?: string; agent_reason?: string; engine?: string; model?: string;
                                 agent_run_id?: string; agent_run_status?: string; generated_at?: number;
                                 cost?: { tokens?: number; usd?: number } };
export const problemRootCauseUrl = (runId: string, problemId: string, agentRunId = "") =>
  `${VIGIL}/runs/${enc(runId)}/problems/${enc(problemId)}/root-cause${agentRunId ? `?agent_run_id=${enc(agentRunId)}` : ""}`;
export const healthSkillsUrl = () => `${VIGIL}/health-skills`;
export const healthSkillUrl = (key: string) => `${VIGIL}/health-skills/${enc(key)}`;
export const healthSkillDemoUrl = () => `${VIGIL}/health-skills/demo`;
export const healthSkillSchemaUrl = () => `${VIGIL}/health-skills/schema`;

/** A health skill's investigation context for a problem's services: what root cause reads. */
export function skillContextFor(model: HealthSkillModel | null | undefined, services: string[]) {
  const inv = model?.investigate ?? {};
  const mine = (e: { service?: string } | string) => typeof e === "string" || !e.service || e.service === "*" || services.includes(e.service);
  return { repos: (inv.repos ?? []).filter(mine), logs: (inv.logs ?? []).filter(mine), hosts: (inv.hosts ?? []).filter(mine),
           runbooks: (inv.runbooks ?? []).filter(mine), owners: (inv.owners ?? []).filter((o) => mine(o as { service?: string })) };
}


// ── settings: ranges checked in the console before saving; the server's errors said once ───────

export type SettingsProblem = { path: string; label: string; text: string };

function rangeText(v: unknown, lo: number | undefined, hi: number | undefined, unit: string | undefined, integer?: boolean): string | null {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  const u = unit ? ` ${unit}` : "";
  if (!Number.isFinite(n)) return "must be a number";
  if (integer && !Number.isInteger(n)) return "must be a whole number";
  if (lo !== undefined && hi !== undefined && (n < lo || n > hi)) return `must be between ${lo} and ${hi}${u}; it is ${n}`;
  if (lo !== undefined && n < lo) return `must be at least ${lo}${u}; it is ${n}`;
  if (hi !== undefined && n > hi) return `must be at most ${hi}${u}; it is ${n}`;
  return null;
}

/** One knob's range problem (registry lo/hi), or null. Detector params read the detector's doc. */
export function knobProblem(reg: SettingsRegistry | null | undefined, path: string, value: unknown): string | null {
  if (!reg) return null;
  const m = /^detectors\.[^.]+\.([^.]+)\.params\.([^.]+)$/.exec(path);
  if (m) {
    const d = paramDoc(reg, m[1], m[2]);
    return d ? rangeText(value, d.lo, d.hi, d.unit, d.integer) : null;
  }
  const k = knobDoc(reg, path);
  return k ? rangeText(value, k.lo, k.hi, k.unit) : null;
}

/** Every out-of-range value in the edited settings, in words, one per field. */
export function settingsProblems(reg: SettingsRegistry | null | undefined, edited: Record<string, unknown> | null): SettingsProblem[] {
  if (!reg || !edited) return [];
  const out: SettingsProblem[] = [];
  for (const [path, doc] of Object.entries(reg.knobs)) {
    if (doc.lo === undefined && doc.hi === undefined) continue;
    if (path.startsWith("tiers.")) {
      const field = path.slice(6);
      for (const t of Object.keys((edited.tiers as Record<string, unknown>) ?? {})) {
        const p = `tiers.${t}.${field}`;
        const text = knobProblem(reg, p, getIn(edited, p));
        if (text) out.push({ path: p, label: `Priority ${t}: ${doc.label}`, text });
      }
      continue;
    }
    const value = getIn(edited, path);
    if (value && typeof value === "object" && !Array.isArray(value)) {
      // A map knob (parallelism.agent_slots: engine -> runs): each entry is checked on its own.
      for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
        const one = knobProblem(reg, `${path}.${k}`, v);
        if (one) out.push({ path: `${path}.${k}`, label: `${doc.label}: ${k}`, text: one });
      }
      continue;
    }
    const text = knobProblem(reg, path, value);
    if (text) out.push({ path, label: doc.label, text });
  }
  const dets = (edited.detectors ?? {}) as Record<string, Record<string, unknown>>;
  for (const [kind, byDet] of Object.entries(dets)) {
    for (const [det, conf] of Object.entries(byDet ?? {})) {
      const params = ((conf as { params?: Record<string, unknown> })?.params ?? {}) as Record<string, unknown>;
      for (const [p, v] of Object.entries(params)) {
        const path = `detectors.${kind}.${det}.params.${p}`;
        const text = knobProblem(reg, path, v);
        if (text) out.push({ path, label: `${kind} › ${det} › ${p}`, text });
      }
    }
  }
  return out;
}

/** The server's "invalid Vigil settings: - path: why - path: why" as plain lines: each field named
 *  in words, and one detector parameter wrong in many signal kinds said once. */
export function settingsServerErrors(text: string | null | undefined, reg: SettingsRegistry | null | undefined): string[] {
  const raw = String(text ?? "").replace(/^[^:]*invalid Vigil settings:\s*/i, "");
  const parts = raw.split(/(?:^|\s+|\n)-\s+(?=[\w.*[\]]+:\s)/).map((x) => x.trim()).filter(Boolean);
  if (parts.length <= 1 && !/^[\w.[\]]+:\s/.test(parts[0] ?? "")) return raw.trim() ? [raw.trim()] : [];
  const grouped = new Map<string, { label: string; why: string; kinds: Set<string> }>();
  for (const part of parts) {
    const at = part.indexOf(":");
    const path = part.slice(0, at).trim();
    const why = part.slice(at + 1).trim().replace(/\s+/g, " ");
    const m = /^detectors\.([^.]+)\.([^.]+)\.params\.([^.]+)$/.exec(path);
    const label = m ? `${m[2]} › ${m[3]}` : knobDoc(reg, path)?.label ?? path;
    const key = `${label}|${why.replace(/,? got .*$/, "")}`;
    const g = grouped.get(key) ?? { label, why, kinds: new Set<string>() };
    if (m) g.kinds.add(m[1]);
    grouped.set(key, g);
  }
  return [...grouped.values()].map((g) => `${g.label}${g.kinds.size > 1 ? ` (in ${g.kinds.size} signal kinds)` : g.kinds.size === 1 ? ` (${[...g.kinds][0]})` : ""}: ${g.why}`);
}


/** The report versions a run's folder holds (report/vN.html or .json), newest first. */
export function reportVersions(manifest: Pick<VigilManifest, "files"> | null | undefined): number[] {
  const out = new Set<number>();
  for (const f of manifest?.files ?? []) {
    const m = /^report\/v(\d+)\.(html|json)$/.exec(f.path);
    if (m) out.add(Number(m[1]));
  }
  return [...out].sort((a, b) => b - a);
}

export type ReportVersion = { version: number; current: boolean; formats: Record<string, { bytes: number; url: string }> };
export const reportVersionsUrl = (runId: string) => `${VIGIL}/reports/${enc(runId)}/versions`;

// ── the run log (GET /v1/vigil/runs/{run}/log, vigil/runlog.py) and the run's progress ───────────

export type LogLine = { t: number; id: string; step: string; level: "info" | "warn" | "error"; msg: string;
                        region?: string; finding?: string; problem?: string; agent_run?: string; [k: string]: unknown };
/** `cursor`: each writer's last chunk already returned (`nonce.seq,…`), opaque to the console. */
export type LogPage = { run_id: string; status: string; running: boolean; cursor: string; truncated: boolean; lines: LogLine[] };
export const runLogUrl = (runId: string, after = "") => `${VIGIL}/runs/${enc(runId)}/log${after ? `?after=${enc(after)}` : ""}`;
/** The page of lines written before `beforeMs` (newest `limit` of them). */
export const runLogEarlierUrl = (runId: string, beforeMs: number, limit = 500) => `${VIGIL}/runs/${enc(runId)}/log?before=${beforeMs}&limit=${limit}`;

/** New lines into the panel's list: repeats (the API's grace window) dropped by id, time order, capped. */
/** How many lines the live panel keeps in memory; older ones are read on demand (Load earlier). */
export const LOG_KEEP = 2000;
export function mergeLog(prev: LogLine[], incoming: LogLine[], cap = LOG_KEEP): LogLine[] {
  if (!incoming.length) return prev;
  const seen = new Set(prev.map((l) => l.id));
  const fresh = incoming.filter((l) => !seen.has(l.id));
  if (!fresh.length) return prev;
  const all = [...prev, ...fresh].sort((a, b) => a.t - b.t || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  return all.length > cap ? all.slice(all.length - cap) : all;
}

export type LogFilter = { step: string | null; region: string | null; errorsOnly: boolean };
export function filterLog(lines: LogLine[], f: LogFilter): LogLine[] {
  return lines.filter((l) => (!f.step || l.step === f.step) && (!f.region || l.region === f.region)
    && (!f.errorsOnly || l.level === "error" || l.level === "warn"));
}

/** HH:MM:SS in the viewer's own clock. */
export function clockText(ms: number): string {
  const d = new Date(ms);
  return [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":");
}

/** The lines as text, as a console prints them (for Copy). */
export function logText(lines: LogLine[]): string {
  return lines.map((l) => `${clockText(l.t)} ${l.level === "info" ? "" : `${l.level.toUpperCase()} `}${l.msg}`).join("\n");
}

/** A step's error in one line for anyone who can see the run (the class and its first line,
 *  about 200 characters); the full text stays behind run_content:read (review of #545). */
export function errorLine(text: string | null | undefined, limit = 200): string {
  const first = String(text ?? "").split(/\r?\n/).map((x) => x.trim()).find(Boolean) ?? "";
  const one = first.replace(/\s+/g, " ");
  return one.length <= limit ? one : `${one.slice(0, limit - 1)}…`;
}

const STEP_NAMES: Record<string, string> = {
  scope: "Scope", regions: "Regions", collect_region: "Collect + Detect", fan_in: "Peers + Group + Health",
  validate: "Validate", impact: "Impact", render: "Render", publish: "Approve · Publish", root_cause: "Root cause", learn: "Learn",
};
/** The workflow's steps in order (vigil/catalogue.py; "regions" is part of scope, not a step). */
const PROGRESS_ORDER = ["scope", "collect_region", "fan_in", "validate", "impact", "render", "publish", "root_cause", "learn"];

export type RunProgress = {
  index: number; total: number; step: string | null; name: string; doing: string; percent: number;
  elapsedS: number | null; etaText: string | null; state: "running" | "waiting" | "failed" | "done" | "queued";
  problem: { words: string; todo: string } | null;
};

/** Where the run is: step N of 10, what it is doing now (its newest log line), elapsed time, an ETA
 *  where one can be known (Collect: the regions left at the rate so far), and the share of work done.
 *  The share counts finished steps (Collect by its regions) and never reads 100 % until every step is
 *  done: a bar that is full while Root cause still runs said the wrong thing. */
export function runProgress(pv: Pick<PipelineView, "steps" | "lanes" | "workflow_status"> | null, log: LogLine[], now: number): RunProgress {
  const steps = PROGRESS_ORDER.map((id) => pv?.steps.find((s) => s.step_id === id) ?? null);
  const total = PROGRESS_ORDER.length;
  const st = (s: PipelineStep | null) => (s ? stepState(s.status) : "todo");
  const doneN = steps.filter((s) => st(s) === "done").length;
  const curIdx = steps.findIndex((s) => st(s) !== "done");
  const all = curIdx < 0;
  const cur = all ? null : steps[curIdx];
  const id = all ? null : PROGRESS_ORDER[curIdx];
  const lanes = pv?.lanes ?? [];
  const lanesDone = lanes.filter((l) => laneState(l.status) === "done" || laneState(l.status) === "failed").length;
  const collect = steps[PROGRESS_ORDER.indexOf("collect_region")];
  const collectShare = st(collect) === "done" ? 1 : lanes.length ? lanesDone / lanes.length : 0;
  const units = doneN - (st(collect) === "done" ? 1 : 0) + collectShare;
  const percent = all ? 100 : Math.min(99, Math.floor((units / total) * 100));
  const starts = (pv?.steps ?? []).map((s) => (s.started_at ? Date.parse(s.started_at) : NaN)).filter(Number.isFinite);
  const t0 = starts.length ? Math.min(...starts) : NaN;
  const ends = (pv?.steps ?? []).map((s) => (s.completed_at ? Date.parse(s.completed_at) : NaN)).filter(Number.isFinite);
  const elapsedS = Number.isFinite(t0) ? Math.max(0, ((all && ends.length ? Math.max(...ends) : now) - t0) / 1000) : null;
  let etaText: string | null = null;
  if (id === "collect_region" && collect?.started_at && lanesDone >= 2 && lanesDone < lanes.length) {
    // Estimate throughput at the last recorded completion. Wall time spent on the next
    // region reduces the time left. Failed or missing observations cannot establish a pace.
    const finished = new Set(lanes.filter((l) => laneState(l.status) === "done").map((l) => l.region));
    const observations = log.filter((l) => l.step === "collect_region" && l.region && finished.has(l.region)
      && /^collect .+ · \d+ series · \d+ findings/.test(l.msg));
    if (finished.size === lanesDone && new Set(observations.map((l) => l.region)).size === lanesDone) {
      const last = Math.max(...observations.map((l) => l.t));
      const sampleMs = last - Date.parse(collect.started_at);
      const left = (sampleMs / lanesDone * (lanes.length - lanesDone) - (now - last)) / 1000;
      if (Number.isFinite(left) && sampleMs > 0 && left > 0) etaText = `about ${durationText(left)} left in Collect`;
    }
  }
  const mine = id ? log.filter((l) => l.step === id || (id === "collect_region" && l.step === "collect_region")) : log;
  const lastLine = (mine.length ? mine : log)[(mine.length ? mine : log).length - 1];
  const state: RunProgress["state"] = all ? "done" : st(cur) === "failed" ? "failed" : st(cur) === "waiting" ? "waiting"
    : st(cur) === "running" ? "running" : "queued";
  const name = id ? STEP_NAMES[id] ?? id : "Finished";
  let problem: RunProgress["problem"] = null;
  if (state === "failed") {
    problem = { words: `${name} failed${cur?.last_error ? `: ${errorLine(cur.last_error)}` : "."}`,
                todo: "Open the workflow run to retry or skip the step; a region that fails never stops the run on its own." };
  } else if (state === "waiting") {
    problem = id === "publish"
      ? { words: "Waiting for a person to approve the Confluence page.", todo: "Answer it in Approvals; the report is already in Health & Reports." }
      : { words: `${name} is waiting${cur?.last_error ? `: ${errorLine(cur.last_error)}` : "."}`, todo: "It goes on by itself when the wait ends; the workflow run shows why it waits." };
  }
  const doing = state === "done" ? "the run is complete" : mine.length && lastLine ? lastLine.msg
    : state === "running" ? "starting"
    : id === "collect_region" && lanes.length ? `${lanesDone} of ${lanes.length} regions` : state === "queued" ? "waiting to start" : "working";
  return { index: all ? total : curIdx + 1, total, step: id, name, doing, percent, elapsedS, etaText, state, problem };
}


// ── an agent run's turns, readable (re-test after #549: raw JSON tool records) ───────────────────

export type AgentTurn = { step?: number; kind?: string; tool?: string; tool_name?: string; name?: string; status?: string;
                          args?: unknown; preview?: string; result_preview?: string; summary?: string; error?: string;
                          tokens?: number; [k: string]: unknown };
export type TurnView = { n: number; role: string; tool: string | null; args: string; result: string; tokens: number | null;
                         failed: boolean; raw: string };

const ROLE_WORDS: Record<string, string> = { tool_call: "tool", tool_use: "tool", tool_result: "result", assistant: "agent",
  thinking: "agent", answer: "answer", final: "answer", user: "brief", system: "brief" };

/** Arguments as `key: value` pairs, each short; never the whole JSON. */
export function argsText(args: unknown, limit = 140): string {
  if (args === null || args === undefined || args === "") return "";
  let v: unknown = args;
  if (typeof v === "string") { const str = v; try { v = JSON.parse(str); } catch { return str.slice(0, limit); } }
  if (typeof v !== "object" || v === null) return String(v).slice(0, limit);
  const parts = Object.entries(v as Record<string, unknown>).map(([k, x]) => {
    const one = typeof x === "string" ? x : Array.isArray(x) ? `[${x.length}]` : typeof x === "object" && x !== null ? "{…}" : String(x);
    return `${k}: ${one.length > 40 ? `${one.slice(0, 39)}…` : one}`;
  });
  const text = parts.join(" · ");
  return text.length > limit ? `${text.slice(0, limit - 1)}…` : text;
}

/** A tool result in a line: a JSON record says what it holds (its text, its count, its keys). */
export function resultText(preview: unknown, limit = 220): string {
  if (preview === null || preview === undefined || preview === "") return "";
  const s = String(preview).trim();
  let v: unknown = null;
  if (s.startsWith("{") || s.startsWith("[")) { try { v = JSON.parse(s); } catch { v = null; } }
  if (Array.isArray(v)) return `${v.length} item${v.length === 1 ? "" : "s"}`;
  if (v && typeof v === "object") {
    const o = v as Record<string, unknown>;
    for (const k of ["summary", "text", "message", "content", "answer", "result", "error"]) {
      if (typeof o[k] === "string" && (o[k] as string).trim()) return resultText(o[k], limit);
    }
    const lists = Object.entries(o).filter(([, x]) => Array.isArray(x)).map(([k, x]) => `${(x as unknown[]).length} ${k}`);
    if (lists.length) return lists.slice(0, 3).join(" · ");
    return `{ ${Object.keys(o).slice(0, 6).join(", ")}${Object.keys(o).length > 6 ? ", …" : ""} }`;
  }
  const one = s.replace(/\s+/g, " ");
  return one.length > limit ? `${one.slice(0, limit - 1)}…` : one;
}

export function turnView(t: AgentTurn, i: number): TurnView {
  const tool = (t.tool ?? t.tool_name ?? t.name ?? null) as string | null;
  const kind = String(t.kind ?? (tool ? "tool_call" : "assistant"));
  const failed = Boolean(t.error) || /fail|error/i.test(String(t.status ?? ""));
  return { n: typeof t.step === "number" ? t.step : i + 1, role: ROLE_WORDS[kind] ?? kind.replace(/_/g, " "), tool,
           args: argsText(t.args), result: failed && t.error ? resultText(t.error) : resultText(t.summary ?? t.result_preview ?? t.preview),
           tokens: typeof t.tokens === "number" ? t.tokens : null, failed, raw: JSON.stringify(t, null, 2) };
}


// ── P1: Grafana thresholds (Sev2/Sev3), noise profiles, dashboard-first onboarding ────────────────

export type ThresholdSource = { kind: "panel" | "alert_rule" | "person" | string; detail?: string | null; by?: string | null; at?: string | null };
export type SignalThresholds = {
  sev2: number | null; sev3: number | null; direction?: "up_bad" | "down_bad" | string | null;
  /** N of M consecutive points past the line ({n, m}), or a duration in minutes (an alert rule's `for:`). */
  persistence?: { n: number; m: number } | number | null;
  source?: ThresholdSource | null;
  /** The import could not tell which way is bad, or which colour means which severity. */
  needs_review?: boolean;
};

export const NOISE_PROFILES: { key: "strict" | "balanced" | "sensitive"; name: string; rule: string; words: string }[] = [
  { key: "strict", name: "Strict", rule: "4 of 5 points · 25 min · z 5",
    words: "Only long, clear deviations: a breach must hold for 4 of 5 points (25 minutes). Fewest alerts." },
  { key: "balanced", name: "Balanced", rule: "3 of 4 points · 15 min · z 4",
    words: "The default: a breach must hold for 3 of 4 points (15 minutes). One-bucket spikes are ignored." },
  { key: "sensitive", name: "Sensitive", rule: "2 of 3 points · 10 min · z 3",
    words: "Catches shorter deviations: 2 of 3 points (10 minutes). More to review." },
];

export function thresholdWords(t: SignalThresholds | null | undefined, unit?: string | null): string {
  if (!t || (t.sev2 === null && t.sev3 === null) || (t.sev2 === undefined && t.sev3 === undefined)) return "no thresholds";
  const op = t.direction === "down_bad" ? "≤" : "≥";
  const u = unit === "percent" || unit === "percentunit" ? "%" : unit ? ` ${unit}` : "";
  const fmt = (v: number) => (unit === "percentunit" ? `${+(v * 100).toFixed(3)}` : `${+v.toFixed(3)}`);
  return [t.sev2 !== null && t.sev2 !== undefined ? `Sev2 ${op} ${fmt(t.sev2)}${u}` : "",
          t.sev3 !== null && t.sev3 !== undefined ? `Sev3 ${op} ${fmt(t.sev3)}${u}` : ""].filter(Boolean).join(" · ");
}

export function thresholdSourceWords(src: ThresholdSource | null | undefined): string {
  if (!src) return "pack default";
  if (src.kind === "panel") return `the panel's lines${src.detail ? ` (${src.detail})` : ""}`;
  if (src.kind === "alert_rule") return `alert rule${src.detail ? ` "${src.detail}"` : ""}`;
  if (src.kind === "person") return `set by ${src.by ? src.by : "a person"}`;
  return String(src.kind);
}

export function persistenceWords(p: SignalThresholds["persistence"]): string {
  if (p === null || p === undefined) return "pack default";
  if (typeof p === "number") return `${p} min`;
  return `${p.n} of ${p.m} points`;
}

/** The services a dashboard's signals watch: the import's own, else the query's service/app/job label. */
export function servicesOf(signals: SignalDraft[]): string[] {
  const out = new Set<string>();
  for (const s of signals) {
    if (s.service) { out.add(s.service); continue; }
    const m = /\b(?:service|app|job|svc)\s*=~?\s*"([^"$]+)"/.exec(s.query ?? "");
    if (m) out.add(m[1]);
  }
  return [...out].sort();
}

export type Understood = {
  sets: { id: string; name: string; signals: number }[];
  services: string[]; kinds: [string, number][];
  thresholds: { signal: string; text: string; source: string; needs: boolean }[];
  regionVariables: string[]; needsYou: number;
};

/** "Here's what we understood" from the imported dashboards (no model): services, kinds, the
 *  thresholds found with their source, the region variables, and how many things need a person. */
export function understood(sets: SignalSet[]): Understood {
  const signals = sets.flatMap((s) => s.signals ?? []);
  const kinds = new Map<string, number>();
  for (const s of signals) kinds.set(s.kind, (kinds.get(s.kind) ?? 0) + 1);
  const thresholds = signals.map((s) => ({ s, t: thresholdsOf(s) })).filter((x) => x.t).map(({ s, t }) => ({
    signal: s.panel_title || s.title, text: thresholdWords(t, s.unit), source: thresholdSourceWords(t?.source),
    needs: Boolean(t?.needs_review) || !t?.direction,
  }));
  const regionVariables = [...new Set(sets.map((s) => s.region_variable).filter(Boolean) as string[])];
  const needsYou = signals.filter((s) => s.needs_review).length + thresholds.filter((t) => t.needs).length
    + (regionVariables.length ? 0 : 1) + (servicesOf(signals).length ? 0 : 1);
  return { sets: sets.map((s) => ({ id: s.id, name: s.name, signals: s.signal_count ?? (s.signals ?? []).length })),
           services: servicesOf(signals), kinds: [...kinds.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])), thresholds, regionVariables, needsYou };
}

/** One threshold breach in a report (S4: `threshold_breaches`), normalised by `breachesOf`: the
 *  engine writes `sev: 2|3`, `duration_s`, `line`, `direction` and `unit`; `band` and `minutes`
 *  are derived from them. */
export type ThresholdBreach = { signal: string; signal_title?: string | null; service?: string | null; region?: string | null;
                                band: "sev2" | "sev3" | string; start?: string | null; end?: string | null; minutes?: number | null;
                                peak?: number | null; spike?: boolean; kind?: string;
                                sev?: number | string | null; duration_s?: number | null; line?: number | null;
                                direction?: string | null; unit?: string | null };

/** A percentage in words, as the report writes it: one decimal (8.2%), two near 0 or 100 (99.95%). */
function percentText(pct: number): string {
  const places = Math.abs(pct) < 1 || Math.abs(100 - pct) < 1 ? 2 : 1;
  // Half up on the decimal digits (the report's rule, render/breaches.percent_text): 1.25 → 1.3.
  const rounded = Number(`${Math.round(Number(`${pct}e${places}`))}e-${places}`);
  return `${(Number.isFinite(rounded) ? rounded : pct).toFixed(places).replace(/\.?0+$/, "") || "0"}%`;
}

/** A value in its unit, the same rule as the report (`render/breaches.value_text`): Grafana's
 *  `percentunit` (a 0-1 share) and `percent` as a percentage, so 0.0821 reads 8.2%. */
export function valueWords(v: number | null | undefined, unit?: string | null): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  if (unit === "percentunit") return percentText(v * 100);
  if (unit === "percent") return percentText(v);
  const text = Math.abs(v) < 1e6 ? `${+v.toPrecision(4)}` : Math.round(v).toLocaleString("en-US");
  return unit ? `${text} ${unit}` : text;
}

function bandOf(x: Record<string, unknown>): string {
  if (typeof x.band === "string" && x.band) return x.band;
  const sev = x.sev;
  if (typeof sev === "number" && (sev === 2 || sev === 3)) return `sev${sev}`;
  if (typeof sev === "string" && /^(sev)?[23]$/i.test(sev.trim())) return `sev${sev.trim().slice(-1)}`;
  return "sev2";
}

/** One breach record in the console's shape, whatever the engine wrote. */
export function normBreach(raw: Record<string, unknown>, spike = false): ThresholdBreach {
  const b = raw as unknown as ThresholdBreach;
  const minutes = typeof b.minutes === "number" ? b.minutes
    : typeof b.duration_s === "number" ? Math.max(1, Math.round(b.duration_s / 60)) : null;
  return { ...b, band: bandOf(raw), minutes, spike: spike || Boolean(b.spike) || b.kind === "spike" };
}
export type SignalPreview = { signal: string; title: string; state: "green" | "amber" | "red"; worst: string | null;
                              breaches: ThresholdBreach[]; spikesIgnored: number; thresholds: SignalThresholds | null; unit: string | null };

/** The report's threshold breaches, whatever list shape S4 writes (a list, or {breaches, spikes}). */
export function breachesOf(doc: unknown): { breaches: ThresholdBreach[]; spikes: ThresholdBreach[] } {
  const raw = (doc as { threshold_breaches?: unknown } | null)?.threshold_breaches;
  const list = Array.isArray(raw) ? raw : Array.isArray((raw as { breaches?: unknown })?.breaches) ? (raw as { breaches: unknown[] }).breaches : [];
  const extra = Array.isArray((raw as { spikes?: unknown })?.spikes) ? (raw as { spikes: unknown[] }).spikes : [];
  const isObj = (x: unknown): x is Record<string, unknown> => Boolean(x) && typeof x === "object";
  let all = [...list.filter(isObj).map((x) => normBreach(x)), ...extra.filter(isObj).map((x) => normBreach(x, true))];
  if (!all.length) {
    const probs = (doc as { problems?: Record<string, { findings?: Record<string, unknown>[] }[]> } | null)?.problems ?? {};
    all = (["new", "ongoing", "recurring"] as const).flatMap((k) => (Array.isArray(probs[k]) ? probs[k] : []))
      .flatMap((p) => p.findings ?? []).filter((f) => f.kind === "threshold" || f.kind === "spike").map((f) => ({
        signal: String(f.signal ?? ""), region: (f.region as string) ?? null, band: String(f.sev ?? f.band ?? "sev2"),
        start: (f.start as string) ?? null, end: (f.end as string) ?? null,
        minutes: typeof f.start_ts === "number" && typeof f.end_ts === "number" ? Math.round(((f.end_ts as number) - (f.start_ts as number)) / 60) : null,
        peak: typeof f.observed === "number" ? (f.observed as number) : null, kind: String(f.kind),
      }));
  }
  return { breaches: all.filter((b) => !b.spike && b.kind !== "spike"), spikes: all.filter((b) => b.spike || b.kind === "spike") };
}

const STATE_RANK: Record<SignalPreview["state"], number> = { red: 0, amber: 1, green: 2 };

/** Each signal against its own thresholds (wireframe screen 2): red with a Sev2 breach, amber with a
 *  Sev3 one, green otherwise; its breaches longest first, and the one-bucket spikes ignored. */
export function signalPreviews(signals: SignalDraft[], doc: unknown): SignalPreview[] {
  const { breaches, spikes } = breachesOf(doc);
  const key = (b: ThresholdBreach) => b.signal;
  return signals.map((s) => {
    const mine = breaches.filter((b) => key(b) === s.id || b.signal_title === (s.panel_title || s.title))
      .sort((a, b) => (b.minutes ?? 0) - (a.minutes ?? 0));
    const sev2 = mine.some((b) => b.band === "sev2");
    const sev3 = mine.some((b) => b.band === "sev3");
    const state: SignalPreview["state"] = sev2 ? "red" : sev3 ? "amber" : "green";
    return { signal: s.id, title: s.panel_title || s.title, state,
             worst: sev2 ? "Sev2" : sev3 ? "Sev3" : null, breaches: mine,
             spikesIgnored: spikes.filter((b) => key(b) === s.id || b.signal_title === (s.panel_title || s.title)).length,
             thresholds: thresholdsOf(s), unit: s.unit };
  }).sort((a, b) => STATE_RANK[a.state] - STATE_RANK[b.state] || a.title.localeCompare(b.title));
}

export function sevWords(b: ThresholdBreach): string {
  return b.band === "sev2" ? "Sev2" : b.band === "sev3" ? "Sev3" : String(b.band);
}

/** A breach's line in words: "above 5%" (the line it crossed, in the signal's unit). */
export function lineWords(b: ThresholdBreach, unit?: string | null): string {
  if (b.line === null || b.line === undefined) return "";
  const way = b.direction === "down" || b.direction === "down_bad" ? "below" : b.direction === "up" || b.direction === "up_bad" ? "above" : "past";
  return `${way} ${valueWords(b.line, unit ?? b.unit)}`;
}

/** Where, when and how much, without the severity: "eu-central-1 · 12/10 21:40 (40 min, peak 8.2%, above 5%)".
 *  The Health card and the preview both use it, so the two never disagree. */
export function breachDetail(b: ThresholdBreach, unit?: string | null): string {
  const u = unit ?? b.unit ?? null;
  const when = b.start ? `${b.start.slice(5, 10).replace("-", "/")} ${b.start.slice(11, 16)}${b.end ? `–${b.end.slice(11, 16)}` : ""}` : "";
  const extra = [b.minutes ? `${b.minutes} min` : "", b.peak !== null && b.peak !== undefined ? `peak ${valueWords(b.peak, u)}` : "",
                 lineWords(b, u)].filter(Boolean).join(", ");
  return [b.region ?? "", when].filter(Boolean).join(" · ") + (extra ? ` (${extra})` : "");
}

export function breachWords(b: ThresholdBreach, unit?: string | null): string {
  const detail = breachDetail(b, unit);
  return `${sevWords(b)} crossed${detail ? ` · ${detail}` : ""}`;
}


const SOURCE_KIND: Record<string, ThresholdSource["kind"]> = { steps: "panel", legacy: "panel", alert: "alert_rule", manual: "person" };

/** A signal's thresholds in one shape, whichever way S2 wrote them (`threshold`, the flat fields,
 *  or `thresholds`): direction up_bad/down_bad, persistence in minutes, the source as words. */
export function thresholdsOf(s: SignalDraft): SignalThresholds | null {
  // `thresholds` on main is the panel's raw Grafana steps (a list): only an object with a line counts.
  const own = s.thresholds as unknown;
  if (own && typeof own === "object" && !Array.isArray(own)
      && ((own as SignalThresholds).sev2 != null || (own as SignalThresholds).sev3 != null)) return own as SignalThresholds;
  const t = s.threshold ?? null;
  const sev2 = t?.sev2 ?? s.sev2 ?? null;
  const sev3 = t?.sev3 ?? s.sev3 ?? null;
  if (sev2 === null && sev3 === null) return null;
  const dir = t?.direction ?? s.threshold_direction ?? null;
  const secs = t?.persistence_s ?? s.threshold_persistence_s ?? null;
  const src = t?.source ? { kind: SOURCE_KIND[t.source] ?? t.source, detail: t.why ?? null } : null;
  return { sev2, sev3, direction: dir === "up" ? "up_bad" : dir === "down" ? "down_bad" : null,
           persistence: secs === null ? null : Math.round(secs / 60), source: src,
           needs_review: Boolean(t?.conflict) || !dir };
}

/** The PATCH body S2 takes for a signal's thresholds: {threshold: {sev2, sev3, direction up|down,
 *  persistence seconds}} (null clears them). */
export function thresholdPatch(t: { sev2: number | null; sev3: number | null; direction: string | null; minutes: number | null }) {
  if (t.sev2 === null && t.sev3 === null) return { threshold: null };
  return { threshold: { sev2: t.sev2, sev3: t.sev3, direction: t.direction === "down_bad" ? "down" : "up",
                        persistence: t.minutes === null ? null : t.minutes * 60 } };
}
