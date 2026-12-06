/**
 * THE ACCEPTANCE AGENT IN THE CONSOLE (epic BOSSAPP-1213; AA-I BOSSAPP-1224, AA-K BOSSAPP-1226).
 *
 * What the screens read and how they say it. Three surfaces, one vocabulary:
 *   - the run report (W1): verdict first, the five-step check flow, the must-haves with their
 *     proof, the open gaps; the existing report follows under "Details: what was done";
 *   - the decision card (W2): one verdict line, the top gaps, the tickets;
 *   - the findings ledger (W4): every gap and every reviewer finding, deduped, with its ticket.
 *
 * NEVER "PASSED" WHILE ITEMS ARE OPEN (LLD invariant I4). The engine's banner already refuses it
 * (acceptance/report.verdict_banner); every word here comes from that banner's `accepted`, never
 * from the raw verdict.
 *
 * Every reader is tolerant: a missing field reads as nothing, never as a crash.
 */

type R = Record<string, unknown>;
const o = (v: unknown): R => (v && typeof v === "object" && !Array.isArray(v) ? (v as R) : {});
const a = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
const s = (v: unknown, d = ""): string => (typeof v === "string" ? v : typeof v === "number" ? String(v) : d);
const n = (v: unknown, d = 0): number => (typeof v === "number" && Number.isFinite(v) ? v : d);
const enc = encodeURIComponent;

// ── words ───────────────────────────────────────────────────────────────────────────────────

export type ItemStatus = "missing" | "partial" | "unjudged" | "human" | "met";
export type Tone = "red" | "amber" | "green" | "blue" | "violet" | "teal" | "idle";

export const ITEM_WORD: Record<ItemStatus, string> = {
  missing: "Missing", partial: "Partial", unjudged: "Not judged", human: "Needs a person", met: "Met",
};
export const ITEM_TONE: Record<ItemStatus, Tone> = {
  missing: "red", partial: "amber", unjudged: "idle", human: "violet", met: "green",
};
/** What each status means, for the tooltip on its pill. */
export const ITEM_TIP: Record<ItemStatus, string> = {
  missing: "Not delivered: the check ran it and it did not do what the item asks",
  partial: "Part of the item works; the evidence says which part is missing",
  unjudged: "Not judged: no verified proof either way (budget, or the app could not run here)",
  human: "A person must judge this one (taste, tone, a real account)",
  met: "Met, with proof BOSS verified itself (a command it ran, a file in the tree)",
};
const ORDER: Record<ItemStatus, number> = { missing: 0, partial: 1, unjudged: 2, human: 3, met: 4 };
export const toItemStatus = (v: unknown): ItemStatus => {
  const t = s(v).toLowerCase();
  return (t in ORDER ? t : t === "not_judged" ? "unjudged" : "unjudged") as ItemStatus;
};

export type Severity = "blocker" | "major" | "minor" | "nit";
export const SEVERITIES: Severity[] = ["blocker", "major", "minor", "nit"];
export const SEV_TONE: Record<Severity, Tone> = { blocker: "red", major: "amber", minor: "blue", nit: "idle" };
export const SEV_TIP: Record<Severity, string> = {
  blocker: "Blocker: the work does not do what was asked",
  major: "Major: a real problem, gets its own ticket",
  minor: "Minor: polish, batched into one ticket per build",
  nit: "Nit: kept in the ledger only",
};
export const toSeverity = (v: unknown): Severity => {
  const t = s(v).toLowerCase();
  return (SEVERITIES as string[]).includes(t) ? (t as Severity) : "major";
};

export type FindingStatus = "open" | "in_progress" | "fixed" | "waived" | "wont_fix" | "duplicate" | "superseded";
export const FINDING_WORD: Record<FindingStatus, string> = {
  open: "Open", in_progress: "In follow-up", fixed: "Fixed", waived: "Waived", wont_fix: "Won't fix",
  duplicate: "Merged", superseded: "Superseded",
};
export const FINDING_TONE: Record<FindingStatus, Tone> = {
  open: "idle", in_progress: "blue", fixed: "green", waived: "violet", wont_fix: "violet", duplicate: "idle", superseded: "idle",
};
const FINDING_STATUSES = Object.keys(FINDING_WORD) as FindingStatus[];
const toFindingStatus = (v: unknown): FindingStatus =>
  ((FINDING_STATUSES as string[]).includes(s(v)) ? s(v) : "open") as FindingStatus;

/** The status cell's words: "Fixed · check acc_7f", "Merged into F-3", "In follow-up". */
export function findingStatusWords(f: Pick<Finding, "status" | "resolved_check_id" | "duplicate_of_key">): string {
  if (f.status === "fixed" && f.resolved_check_id) return `Fixed · check ${shortId(f.resolved_check_id)}`;
  if (f.status === "duplicate" && f.duplicate_of_key) return `Merged into ${f.duplicate_of_key}`;
  return FINDING_WORD[f.status];
}

/** "acc_7f3a9c…" → "acc_7f"; "crun_9a1b2c3d" → "crun_9a1…". Ids are kept whole in tooltips. */
export function shortId(id: string, keep = 3): string {
  const i = id.indexOf("_");
  if (i < 0) return id.length > 8 ? `${id.slice(0, 7)}…` : id;
  const tail = id.slice(i + 1);
  return tail.length > keep + 1 ? `${id.slice(0, i + 1)}${tail.slice(0, keep)}…` : id;
}

// ── shapes ──────────────────────────────────────────────────────────────────────────────────

export type Ticket = { provider: string; key: string; url: string; state: string };
export type Finder = { stage: string; label: string; short: string };

export type AccItem = {
  n: number; id: string; text: string; status: ItemStatus; evidence: string; source: string;
  ticket: Ticket | null; finding_key: string; replayed: boolean; flaky: boolean; evidence_refs: string[];
};
export type AccCommand = {
  id: string; cmd: string; kind: string; exit: number | null; status: number | null; duration_ms: number;
  replay: boolean; refused: string; timed_out: boolean; method: string; url: string;
  stdout?: string; stderr?: string;
};
export type Banner = {
  accepted: boolean; verdict: "met" | "not_met" | "not_run" | "no_contract"; headline: string; detail: string; diff_line: string;
  counts: { met: number; partial: number; missing: number; human: number; unjudged: number };
};
export type FlowNode = { key: string; label: string; detail: string; state: "done" | "bad" | "now" | "todo"; run_id?: string };
export type Finding = {
  id: string; key: string; number: number; kind: string; severity: Severity; title: string; body: string;
  status: FindingStatus; contract_item_id: string; seen_count: number; reopened_count: number; finders: Finder[];
  ticket: Ticket | null; followup_run_id: string; followup_status: string; resolved_check_id: string;
  duplicate_of: string; duplicate_of_key: string; pr_url: string; lineage_root_run_id: string;
  waived_by: string; waive_reason: string; created_at: string; updated_at: string; last_seen_at: string;
  path: string; line: number | null;
};
export type AccCheck = {
  id: string; verdict: string; status: string; layer: string; mode: string; head_sha: string; pr_url: string;
  created_at: string; duration_ms: number; cost_usd: number; engine: string; model: string; why: string;
  agent: { role: string; name: string }; banner: Banner;
  contract: { id: string; version: number; items_count: number; sources: { kind: string; ref: string; url: string }[] } | null;
  items: AccItem[]; diff: { newly_met: string[]; regressed: string[]; still_open: string[] }; commands: AccCommand[];
};
export type RunAcceptance = {
  ok: boolean; error: string; run_id: string; project_id: string; check: AccCheck | null;
  pending: { id: string; status: string } | null;
  history: { id: string; verdict: string; layer: string; mode: string; head_sha: string; created_at: string }[];
  flow: FlowNode[]; open_rows: Finding[];
  totals: { tickets_filed: number; merged: number; followup: { run_id: string; status: string } | null };
};

const strs = (v: unknown): string[] => a(v).map((x) => s(x)).filter(Boolean);

export function parseTicket(v: unknown): Ticket | null {
  const t = o(v);
  const key = s(t.key) || s(t.ticket_key);
  if (!key) return null;
  return { provider: s(t.provider), key, url: s(t.url) || s(t.ticket_url), state: s(t.state) };
}

export function parseBanner(v: unknown): Banner {
  const b = o(v);
  const c = o(b.counts);
  const verdict = s(b.verdict);
  return {
    accepted: b.accepted === true,
    // NO VERDICT IS NOT CHECKED, never "Not accepted" (a skipped Acceptance step read "Not
    // accepted · 4 P1"): only a check that judged the work says not_met.
    // NO CONTRACT is its own verdict (engine report.verdict_banner): "Couldn't check: no contract".
    verdict: verdict === "met" || verdict === "not_met" || verdict === "no_contract" ? verdict : "not_run",
    headline: s(b.headline), detail: s(b.detail), diff_line: s(b.diff_line),
    counts: { met: n(c.met), partial: n(c.partial), missing: n(c.missing), human: n(c.human), unjudged: n(c.unjudged) },
  };
}

/** E-ids an evidence line names (E4, E12), kept only when the check ran such a command. */
export function evidenceRefs(text: string, known?: Set<string>): string[] {
  const out: string[] = [];
  for (const m of text.matchAll(/\bE(\d{1,3})\b/g)) {
    const id = `E${m[1]}`;
    if ((!known || known.has(id)) && !out.includes(id)) out.push(id);
  }
  return out;
}

export function parseItem(v: unknown, i = 0, known?: Set<string>): AccItem {
  const r = o(v);
  const evidence = s(r.evidence);
  const refs = strs(r.evidence_refs);
  return {
    n: n(r.n, i + 1), id: s(r.id) || `AC-${n(r.n, i + 1)}`, text: s(r.text), status: toItemStatus(r.status),
    evidence, source: s(r.source), ticket: parseTicket(r.ticket), finding_key: s(r.finding_key),
    replayed: r.replayed === true, flaky: r.flaky === true,
    evidence_refs: (refs.length ? refs : evidenceRefs(evidence)).filter((x) => !known || known.has(x)),
  };
}

export function parseCommand(v: unknown): AccCommand {
  const c = o(v);
  return {
    id: s(c.id), cmd: s(c.cmd), kind: s(c.kind) || "exec",
    exit: typeof c.exit === "number" ? c.exit : null, status: typeof c.status === "number" ? c.status : null,
    duration_ms: n(c.duration_ms), replay: c.replay === true, refused: s(c.refused), timed_out: c.timed_out === true,
    method: s(c.method), url: s(c.url),
    ...(typeof c.stdout === "string" ? { stdout: c.stdout } : {}),
    ...(typeof c.stderr === "string" ? { stderr: c.stderr } : {}),
  };
}

const PROTOCOL = /^[\s>*\-•`]*(?:\d+[.)]\s*)?\**\s*(?:FINDING|ISSUE|GAP)\s*:?\s*\**\s*(?:(?:BLOCKER|CRITICAL|HIGH|MAJOR|MEDIUM|MINOR|LOW|NIT|INFO|SECURITY)\b\s*)?(?:\**\s*`?[\w./-]+:\d+`?\**\s*)?/i;
const SUMMARY = /^Must-haves:\s*(\d+) met(?:,\s*(\d+) partial)?(?:,\s*(\d+) missing)?/i;

/**
 * A finding's title as a person reads it (the engine's ledger.title_of, for rows written before
 * it): never the reviewer's protocol prefix, severity token or file anchor ("FINDING: HIGH
 * Makefile:40"), and never a gate's count line ("Must-haves: 0 met, 0 partial, 30 missing").
 * Falls back to the body's own words when the title was only the prefix.
 */
const GAP_TITLE = /^(?:AC-\d+|Must-have \d+)\s+(missing|partial|not judged|needs a person|unjudged)\s*:\s*/i;

export function findingTitle(title: string, body = ""): string {
  const clean = (t: string): string => {
    let w = t.replace(/\s+/g, " ").replace(/\[?\s*same\s+as\s+F-\d+\s*\]?/i, "").replace(/\s*\[\s*new\s*\]\s*$/i, "").trim();
    const m = PROTOCOL.exec(w);
    if (m && m[0].trim().replace(/[*`]/g, "")) w = w.slice(m[0].length).replace(/^[\s—–:-]+/, "").trim();
    const sum = SUMMARY.exec(w);
    if (sum) {
      const [met, partial, missing] = [Number(sum[1]) || 0, Number(sum[2]) || 0, Number(sum[3]) || 0];
      const total = met + partial + missing;
      return total ? `${partial + missing} of ${total} must-haves not met` : "Must-haves not checked";
    }
    // A GAP'S ITEM ID IS ITS OWN COLUMN ("AC-3 missing: gwlint CLI …" → "Missing: gwlint CLI …").
    const gap = GAP_TITLE.exec(w);
    if (gap) w = `${gap[1]}: ${w.slice(gap[0].length).trim()}`;
    let head = w.split(/\s+[—–]\s+|\s+--\s+/)[0].trim();
    if (head.length > 140) head = head.split(/(?<=[.!?])\s/)[0] ?? head;
    return head ? head[0].toUpperCase() + head.slice(1) : head;
  };
  return clean(title) || clean(body) || title;
}

export function parseFinding(v: unknown): Finding {
  const f = o(v);
  const number = n(f.number);
  return {
    id: s(f.id), key: s(f.key) || (number ? `F-${number}` : ""), number, kind: s(f.kind), severity: toSeverity(f.severity),
    title: findingTitle(s(f.title), s(f.body)), body: s(f.body), status: toFindingStatus(f.status), contract_item_id: s(f.contract_item_id),
    seen_count: n(f.seen_count, 1), reopened_count: n(f.reopened_count),
    finders: a(f.finders).map(o).map((x) => ({ stage: s(x.stage), label: s(x.label) || s(x.stage), short: s(x.short) || s(x.stage).slice(0, 2).toUpperCase() }))
      .filter((x) => x.stage || x.label),
    ticket: parseTicket(f.ticket), followup_run_id: s(f.followup_run_id), followup_status: s(f.followup_status),
    resolved_check_id: s(f.resolved_check_id), duplicate_of: s(f.duplicate_of), duplicate_of_key: s(f.duplicate_of_key),
    pr_url: s(f.pr_url), lineage_root_run_id: s(f.lineage_root_run_id), waived_by: s(f.waived_by), waive_reason: s(f.waive_reason),
    created_at: s(f.created_at), updated_at: s(f.updated_at), last_seen_at: s(f.last_seen_at),
    path: s(f.path), line: typeof f.line === "number" ? f.line : null,
  };
}

export function parseCheck(v: unknown): AccCheck | null {
  const c = o(v);
  if (!s(c.id)) return null;
  const commands = a(c.commands).map(parseCommand).filter((x) => x.id);
  const known = new Set(commands.map((x) => x.id));
  const contract = o(c.contract);
  const agent = o(c.agent);
  const diff = o(c.diff);
  const items = a(c.items).map((x, i) => parseItem(x, i, known.size ? known : undefined))
    .sort((x, y) => ORDER[x.status] - ORDER[y.status] || x.n - y.n);
  return {
    id: s(c.id), verdict: s(c.verdict), status: s(c.status) || "completed", layer: s(c.layer), mode: s(c.mode),
    head_sha: s(c.head_sha), pr_url: s(c.pr_url), created_at: s(c.created_at), duration_ms: n(c.duration_ms),
    cost_usd: n(c.cost_usd), engine: s(c.engine), model: s(c.model), why: s(c.why),
    agent: { role: s(agent.role) || "acceptance_agent", name: s(agent.name) || "Acceptance Agent" },
    banner: parseBanner(c.banner),
    contract: s(contract.id) || n(contract.items_count) ? {
      id: s(contract.id), version: n(contract.version, 1), items_count: n(contract.items_count, items.length),
      sources: a(contract.sources).map(o).map((x) => ({ kind: s(x.kind), ref: s(x.ref), url: s(x.url) })),
    } : null,
    items, commands,
    diff: { newly_met: strs(diff.newly_met), regressed: strs(diff.regressed), still_open: strs(diff.still_open) },
  };
}

export function parseRunAcceptance(raw: unknown): RunAcceptance {
  const r = o(raw);
  const totals = o(r.totals);
  const fu = o(totals.followup);
  const pending = o(r.pending);
  return {
    ok: r.ok !== false, error: s(r.error) || s(r.detail), run_id: s(r.run_id), project_id: s(r.project_id),
    check: parseCheck(r.check),
    pending: s(pending.id) ? { id: s(pending.id), status: s(pending.status) } : null,
    history: a(r.history).map(o).map((h) => ({ id: s(h.id), verdict: s(h.verdict), layer: s(h.layer), mode: s(h.mode), head_sha: s(h.head_sha), created_at: s(h.created_at) })),
    flow: a(r.flow).map(o).map((f) => ({
      key: s(f.key), label: s(f.label), detail: s(f.detail),
      state: (["done", "bad", "now", "todo"].includes(s(f.state)) ? s(f.state) : "todo") as FlowNode["state"],
      ...(s(f.run_id) ? { run_id: s(f.run_id) } : {}),
    })).filter((f) => f.key),
    open_rows: a(r.open_rows).map(parseFinding).filter((f) => f.id),
    totals: {
      tickets_filed: n(totals.tickets_filed), merged: n(totals.merged),
      followup: s(fu.run_id) ? { run_id: s(fu.run_id), status: s(fu.status) } : null,
    },
  };
}

export type FindingsPage = {
  ok: boolean; error: string;
  counts: { open: number; in_followup: number; fixed: number; waived: number; merged: number; total: number };
  total: number; items: Finding[]; prs: { pr_url: string; number: number; lineage: string; label: string }[];
  finders: Finder[]; unfiled_gaps: number;
};
export function parseFindingsPage(raw: unknown): FindingsPage {
  const r = o(raw);
  const c = o(r.counts);
  return {
    ok: r.ok !== false, error: s(r.error) || s(r.detail),
    counts: { open: n(c.open), in_followup: n(c.in_followup), fixed: n(c.fixed), waived: n(c.waived), merged: n(c.merged), total: n(c.total) },
    total: n(r.total), items: a(r.items).map(parseFinding).filter((f) => f.id),
    prs: a(r.prs).map(o).map((p) => ({ pr_url: s(p.pr_url), number: n(p.number), lineage: s(p.lineage), label: s(p.label) || (n(p.number) ? `PR #${n(p.number)}` : "PR") }))
      .filter((p) => p.pr_url || p.lineage),
    finders: a(r.finders).map(o).map((x) => ({ stage: s(x.stage), label: s(x.label) || s(x.stage), short: s(x.short) })).filter((x) => x.stage),
    unfiled_gaps: n(r.unfiled_gaps),
  };
}

export type LifeStep = { key: string; label: string; detail: string; state: "done" | "now" | "todo"; at: string };
export type FindingDetail = {
  ok: boolean; error: string; finding: Finding | null;
  observations: { stage: string; label: string; status_seen: string; run_id: string; check_id: string; at: string }[];
  life: LifeStep[];
};
export function parseFindingDetail(raw: unknown): FindingDetail {
  const r = o(raw);
  const f = parseFinding(r.finding);
  return {
    ok: r.ok !== false, error: s(r.error) || s(r.detail), finding: f.id ? f : null,
    observations: a(r.observations).map(o).map((x) => ({ stage: s(x.stage), label: s(x.label) || s(x.stage), status_seen: s(x.status_seen), run_id: s(x.run_id), check_id: s(x.check_id), at: s(x.at) })),
    life: a(r.life).map(o).map((x) => ({
      key: s(x.key), label: s(x.label), detail: s(x.detail), at: s(x.at),
      state: (["done", "now", "todo"].includes(s(x.state)) ? s(x.state) : "todo") as LifeStep["state"],
    })).filter((x) => x.key),
  };
}

// ── the decision card's section (W2) ────────────────────────────────────────────────────────

/**
 * ONE ACCEPTANCE VERDICT FOR EVERY PLACE A CARD SAYS IT (video 2): the header said "Not accepted ·
 * 1 open finding", the checkbox "I've read the 0 gaps" and the Details "0 of 0 must-haves open".
 * Every surface reads this, from the card's `recommendation.acceptance` — the engine's notice
 * (acceptance_notice: words, gaps, open, findings, must_haves) or its full card payload
 * (report.card_payload: counts, items, headline). Null when the card has none.
 */
export type AcceptanceVerdict = {
  words: string; verdict: Banner["verdict"]; accepted: boolean; needsAck: boolean;
  /** Must-haves not met (missing, partial, not judged, need a person). */
  gaps: number;
  /** Open findings the verdict counts when every must-have is met. */
  findings: number;
  /** What a person acknowledges: the gaps, else the open findings. */
  open: number;
  met: number; total: number; workflowRunId: string;
};
const FINDINGS_RE = /(\d+) open findings?/;
export function acceptanceVerdict(rawValue: unknown): AcceptanceVerdict | null {
  const raw = o(rawValue);
  const words0 = s(raw.words);
  if (!words0 && !s(raw.verdict) && !s(raw.check_id)) return null;
  const banner = parseBanner(raw);
  const c = banner.counts;
  const counted = c.met + c.partial + c.missing + c.human + c.unjudged;
  const must = o(raw.must_haves);
  const items = a(raw.items);
  const total = n(must.total, 0) || n(raw.items_total, 0) || counted || items.length;
  const met = Object.keys(must).length ? n(must.met) : c.met;
  const accepted = banner.accepted || raw.met === true;
  const gaps = accepted ? 0 : typeof raw.gaps === "number" ? raw.gaps : c.partial + c.missing + c.human + c.unjudged;
  const said = FINDINGS_RE.exec(words0) ?? FINDINGS_RE.exec(banner.headline);
  const findings = accepted || gaps ? 0 : typeof raw.findings === "number" ? raw.findings : said ? Number(said[1]) : 0;
  const open = typeof raw.open === "number" ? raw.open : gaps || findings;
  const verdict = raw.met === true ? "met" : banner.verdict;
  const words = words0 || (accepted ? "Accepted" : verdict === "no_contract" ? "Couldn't check: no contract"
    : verdict === "not_run" ? "Not checked"
    : `Not accepted${gaps ? ` · ${gaps} gap${gaps === 1 ? "" : "s"}` : findings ? ` · ${findings} open finding${findings === 1 ? "" : "s"}` : ""}`);
  return { words, verdict, accepted, needsAck: raw.needs_ack === true, gaps, findings, open, met, total,
           workflowRunId: s(raw.workflow_run_id) };
}

/** "11 of 11 must-haves met · 1 open finding (a person decides)": the verdict as one phrase,
 *  never "0 of 0" (a card without its must-haves listed says only what it does know). */
export function verdictSummary(v: AcceptanceVerdict): string {
  if (v.accepted) return v.total ? `All ${v.total} must-haves met` : "Accepted";
  if (v.verdict === "no_contract") return "Couldn't check: no contract";
  if (v.verdict === "not_run") return "Must-haves not checked";
  const parts: string[] = [];
  if (v.total) parts.push(`${v.met} of ${v.total} must-haves met`);
  if (v.findings) parts.push(`${v.findings} open finding${v.findings === 1 ? "" : "s"} (a person decides)`);
  else if (v.gaps && !v.total) parts.push(`${v.gaps} gap${v.gaps === 1 ? "" : "s"}`);
  return parts.join(" · ") || v.words;
}

export type CardAcceptance = {
  verdict: Banner["verdict"]; accepted: boolean; headline: string; detail: string; counts: Banner["counts"];
  /** The same verdict the card's header reads (acceptanceVerdict). */
  summary: AcceptanceVerdict;
  items: AccItem[]; itemsTotal: number; checkId: string; layer: string; mode: string; headSha: string;
  durationMs: number; costUsd: number; agentName: string; sourceTicket: Ticket | null;
  openTickets: { findingKey: string; severity: Severity; title: string; ticket: Ticket | null; followupRunId: string }[];
  workflowRunId: string; prUrl: string; reportArtifactId: string;
};

/**
 * The card's acceptance record, when it is the v2 record of an acceptance CHECK (the engine's
 * acceptance/report.card_payload: it carries `check_id` or `layer`). An older card (#136's static
 * must-have table only) answers null and keeps the older table.
 */
export function cardAcceptanceOf(recommendation: unknown): CardAcceptance | null {
  const raw = o(o(recommendation).acceptance);
  if (!s(raw.check_id) && !s(raw.layer)) return null;
  const items = a(raw.items).map((x, i) => parseItem(x, i)).filter((i) => i.text)
    .sort((x, y) => ORDER[x.status] - ORDER[y.status] || x.n - y.n);
  const banner = parseBanner(raw);
  const summary = acceptanceVerdict(raw)!;
  return {
    verdict: summary.verdict, accepted: summary.accepted, headline: banner.headline, detail: banner.detail,
    counts: { ...banner.counts, met: banner.counts.met || summary.met }, summary,
    items, itemsTotal: n(raw.items_total, items.length) || summary.total, checkId: s(raw.check_id), layer: s(raw.layer), mode: s(raw.mode),
    headSha: s(raw.head_sha), durationMs: n(raw.duration_ms), costUsd: n(raw.cost_usd),
    agentName: s(raw.agent_name) || "Acceptance Agent", sourceTicket: parseTicket(raw.source_ticket),
    openTickets: a(raw.open_tickets).map(o).map((t) => ({
      findingKey: s(t.finding_key), severity: toSeverity(t.severity), title: s(t.title),
      ticket: parseTicket({ key: t.ticket_key, url: t.ticket_url }), followupRunId: s(t.followup_run_id),
    })),
    workflowRunId: s(raw.workflow_run_id), prUrl: s(raw.pr_url), reportArtifactId: s(raw.report_artifact_id),
  };
}

// ── sentences ───────────────────────────────────────────────────────────────────────────────

/** "Not accepted" / "Accepted" / "Not checked" / "Couldn't check: no contract": the banner's
 *  own word (the engine's report.verdict_words), never the raw verdict. */
export function verdictWord(b: Pick<Banner, "accepted" | "verdict">): string {
  if (b.accepted) return "Accepted";
  if (b.verdict === "no_contract") return "Couldn't check: no contract";
  return b.verdict === "not_run" ? "Not checked" : "Not accepted";
}
export function verdictTone(b: Pick<Banner, "accepted" | "verdict">): Tone {
  return b.accepted ? "green" : b.verdict === "not_run" || b.verdict === "no_contract" ? "amber" : "red";
}

/** "11 min", "45 s", "1 h 4 min". */
export function durationWords(ms: number): string {
  if (!ms || ms < 0) return "";
  const sec = Math.round(ms / 1000);
  if (sec < 60) return `${sec} s`;
  const min = Math.round(sec / 60);
  if (min < 60) return `${min} min`;
  return `${Math.floor(min / 60)} h${min % 60 ? ` ${min % 60} min` : ""}`;
}
export const money = (usd: number): string => `$${(usd || 0).toFixed(2)}`;
/** A check's cost as people read it ("$0.42", "<$0.01"), or "" when it cost nothing: a raw
 *  "0.00" is never shown. */
export function costWords(usd: number | null | undefined): string {
  const v = Number(usd) || 0;
  if (v <= 0) return "";
  return v < 0.01 ? "<$0.01" : money(v);
}
export const sha7 = (sha: string): string => sha.slice(0, 7);

/** The card's one line: "9 of 21 must-haves missing, 4 partial. Assay ran it at 92f7785 (11 min, $0.92)." */
export function cardLine(c: CardAcceptance): { lead: string; rest: string } {
  const total = c.itemsTotal || c.items.length;
  const { missing, partial, human, met, unjudged } = c.counts;
  let lead: string;
  if (c.accepted) lead = `All ${total} must-haves met`;
  else if (c.verdict === "no_contract") lead = "Couldn't check: no contract";
  else if (c.verdict === "not_run") lead = "Must-haves not checked";
  else if (missing && total) lead = `${missing} of ${total} must-haves missing`;
  else if (partial && total) lead = `${partial} of ${total} must-haves partial`;
  // Nothing missing or partial: the one verdict's own phrase (never "0 of 0 must-haves open"
  // beside "Not accepted" — the open finding is what holds it).
  else lead = verdictSummary({ ...c.summary, met, total });
  const bits: string[] = [];
  if (!c.accepted && missing && partial) bits.push(`${partial} partial`);
  if (unjudged) bits.push(`${unjudged} not judged`);
  if (human) bits.push(c.accepted ? `${human} confirmed by a person` : `${human} need a person`);
  const took = [durationWords(c.durationMs), costWords(c.costUsd)].filter(Boolean).join(", ");
  const ran = `${c.agentName} ran it${c.headSha ? ` at ${sha7(c.headSha)}` : ""}${took ? ` (${took})` : ""}.`;
  return { lead, rest: `${bits.length ? `, ${bits.join(", ")}` : c.accepted ? " with proof" : ""}. ${ran}` };
}

// ── paths (the /v1 proxy forwards them; read-routes gates the reads) ────────────────────────

export type FindingsFilter = {
  status?: string; severity?: string; pr?: string; lineage?: string; kind?: string; finder?: string; q?: string;
  limit?: number; offset?: number;
};
export const ACC_PATHS = {
  run: (runId: string) => `/v1/workflow-runs/${enc(runId)}/acceptance`,
  recheck: (runId: string) => `/v1/workflow-runs/${enc(runId)}/acceptance/recheck`,
  check: (checkId: string, command?: string) => `/v1/acceptance-checks/${enc(checkId)}${command ? `?command=${enc(command)}` : ""}`,
  sendBack: (decisionId: string) => `/v1/decisions/${enc(decisionId)}/acceptance/send-back`,
  findings: (projectId: string, f: FindingsFilter = {}) => {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(f)) if (v !== undefined && v !== "" && v !== null) q.set(k, String(v));
    const qs = q.toString();
    return `/v1/projects/${enc(projectId)}/findings${qs ? `?${qs}` : ""}`;
  },
  finding: (id: string) => `/v1/findings/${enc(id)}`,
  file: (id: string) => `/v1/findings/${enc(id)}/file`,
  fileOpen: (projectId: string) => `/v1/projects/${enc(projectId)}/findings/file-open`,
};

/** "https://github.com/o/r/pull/12" → 12; a local change set → 0. */
export function prNumber(url: string): number {
  const m = /\/pull\/(\d+)/.exec(url) ?? /\/merge_requests\/(\d+)/.exec(url);
  return m ? Number(m[1]) : 0;
}

/**
 * A ledger row's body, as a person reads it. The engine writes it for the builder and the ticket
 * ("THE REQUIREMENT (word for word): … WHAT IS WRONG: … ALSO REPORTED (stage, SEV) path: …",
 * acceptance/ledger.py); the console shows the same words under plain labels, never the caps.
 */
export type FindingBody = { requirement: string; wrong: string; also: { by: string; text: string }[]; text: string };
const STAGE_WORD: Record<string, string> = {
  acceptance_step: "Acceptance", acceptance_check: "Inner check", review_code: "Code review",
  security_check: "Security", consistency_check: "Consistency", readiness: "Readiness",
};
export function parseFindingBody(body: string): FindingBody {
  const src = (body || "").replace(/\r/g, "");
  // Rows merged in carry their own words after ALSO REPORTED: split those off first.
  const also = /ALSO REPORTED \(([a-z_]+), ([A-Z]+)\)([^:\n]*):/g;
  const marks = [...src.matchAll(also)];
  const head = marks.length ? src.slice(0, marks[0].index) : src;
  const out: FindingBody = { requirement: "", wrong: "", also: [], text: "" };
  const req = /THE REQUIREMENT \(word for word\):([\s\S]*?)(?=WHAT IS WRONG:|$)/.exec(head);
  const wrong = /WHAT IS WRONG:([\s\S]*)$/.exec(head);
  out.requirement = req ? req[1].trim() : "";
  out.wrong = wrong ? wrong[1].trim() : "";
  if (!req && !wrong) out.text = head.trim();
  marks.forEach((m, i) => {
    const chunk = src.slice((m.index ?? 0) + m[0].length, i + 1 < marks.length ? marks[i + 1].index : src.length).trim();
    const where = (m[3] || "").trim();
    const inner = parseFindingBody(chunk);
    out.also.push({ by: `${STAGE_WORD[m[1]] ?? m[1]} · ${m[2].toLowerCase()}${where ? ` · ${where}` : ""}`,
                    text: inner.requirement || inner.text || chunk });
  });
  return out;
}
