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
  source: string | null;
  last_seen_at: string | null;
  updated_at: string | null;
};

export type GroupRule =
  | { kind: "regex"; pattern: string }
  | { kind: "label"; label: string; equals?: string; in?: string[] }
  | { kind: "top_traffic"; n: number }
  | { kind: "status"; in: RegionStatus[] };

export type VigilGroup = {
  name: string;
  tier: number | null;
  restricted: boolean;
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

export type DiscoverResult = { added: string[]; seen: number; invalid: number; rules: { changed: number; regions: string[] } };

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
export type EngineOption = { engine: string; label: string; working: boolean; models: string[] };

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
export const setupUrl = (projectId: string) => `/v1/setup?project_id=${enc(projectId)}`;

// ── words ──────────────────────────────────────────────────────────────────────────────────────

export const TIER_WORDS = ["Critical", "High", "Standard", "Low"] as const;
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

/** How many live regions each group holds: the chips' counts ("Big-6 (6)"). */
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

/** The registry's explanation of an org knob (`tier_overrides.0.sensitivity` → the tier one). */
export function knobDoc(reg: SettingsRegistry | null | undefined, path: string): KnobDoc | null {
  if (!reg) return null;
  return reg.knobs[path] ?? reg.knobs[path.replace(/^tier_overrides\.\d+\./, "tier_overrides.")] ?? null;
}

/** The registry's explanation of a detector parameter, under the store's name or S2's. */
export function paramDoc(reg: SettingsRegistry | null | undefined, detector: string, name: string): ParamDoc | null {
  if (!reg) return null;
  const det = reg.detectors[detector];
  if (!det) return null;
  return det.params[name] ?? det.params[reg.aliases[detector]?.[name] ?? ""] ?? null;
}

/** Engines BOSS can route to, from GET /v1/setup (routing.sources). Null-model entries dropped. */
export function enginesFromSetup(setup: unknown): EngineOption[] {
  const sources = (getIn(setup, "routing.sources") ?? []) as { engine?: string; label?: string; working?: boolean; models?: (string | null)[] }[];
  if (!Array.isArray(sources)) return [];
  const by = new Map<string, EngineOption>();
  for (const s of sources) {
    if (!s?.engine) continue;
    const cur = by.get(s.engine) ?? { engine: s.engine, label: s.label || s.engine, working: false, models: [] };
    cur.working = cur.working || Boolean(s.working);
    for (const m of s.models ?? []) if (m && !cur.models.includes(m)) cur.models.push(m);
    by.set(s.engine, cur);
  }
  return [...by.values()];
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
export function ruleMatches(rule: GroupRule | null, regions: Pick<VigilRegion, "key" | "labels" | "status" | "traffic_weight">[]): string[] {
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
    const name = group ?? `Tier ${r.tier}`;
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
