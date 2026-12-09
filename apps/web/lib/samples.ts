/**
 * SAMPLE PROJECTS FROM THE CONSOLE (BOSSAPP-1592; wireframes G–M): the API's shapes, its calls,
 * and the pure rules the gallery draws by.
 *
 *   GET  /v1/samples                              the gallery (and the "BOSS samples" switch)
 *   POST /v1/samples/{key}/setup                  set it up; the rows run on the server
 *   GET  /v1/samples/{key}/setup                  the rows now (live, or read from what exists)
 *   POST /v1/samples/{key}/setup/rows/{row}/retry a failed row's fix
 *   GET  /v1/samples/{key}/try                    the Done screen: partner files, approvers
 *   POST /v1/samples/{key}/reset                  Reset to start
 *
 * Try it is the one start door: POST /v1/delivery-workflows/start with `sample_input`.
 */
import { enc, idGet, idPost } from "./identity/api";

export type SampleKind = "app" | "gateway" | "data";

export type SampleItem = {
  key: string;
  title: string;
  line: string;
  minutes: number;
  icon: string;
  kind: SampleKind;
  order: number;
  project_name: string;
  project_type: string;
  open_tab: string | null;
  creates: { kind: string; label: string; detail: string }[];
  rows: { key: string; label: string; detail: string }[];
  existing: { project_id: string; name: string; runs: number; created_at: string | null } | null;
  setup: { state: JobState | null; done: number | null; total: number | null; job_id: string | null } | null;
};

/** A sample on the way (wireframe H's fifth card): shown greyed, "Coming soon", never set up. */
export type SoonSample = { key: string; title: string; line: string; icon: string };

export type SampleList = { enabled: boolean; items: SampleItem[];
  /** Kept apart from `items`, so nothing that offers samples to set up (Presets) lists one. */
  soon?: SoonSample[] };

export type JobState = "running" | "done" | "partial" | "failed";
export type RowState = "waiting" | "running" | "done" | "failed" | "skipped" | "owner";
export type Fix = { choice: "retry" | "port" | "connect" | "skip" | "standin"; label: string; port?: number; environment?: string; hint?: string };
export type JobRow = { key: string; label: string; detail: string; state: RowState; line: string; error: string; fixes: Fix[];
                       /** What only an Owner may turn on (the pack's skills and agent grants). */
                       needs?: string[] };
export type Job = {
  id: string | null; sample_key: string; project_id: string | null; project_name: string | null;
  state: JobState; done: number; total: number; failed: number; rows: JobRow[];
  started_at?: string | null; finished_at?: string | null; live: boolean;
};

export type GatewayChoice = {
  mode: "standin" | "connect" | "none";
  base_url?: string; reload_path?: string; health_path?: string; directory?: string;
  /** A verified Fleet host the folder is on; none = a folder on the install machine. */
  host_id?: string;
};

export type ConnectPlan = {
  ok: boolean; problems: string[]; base_url: string; health_url: string; directory: string;
  host_id: string | null; host_address: string | null;
  reload: { url: string | null; ok: boolean; line: string | null; words?: string };
};
export type ConnectOptions = { folders: string[]; hosts: { id: string; name: string; address: string }[]; plan?: ConnectPlan };

export type TryFile = { key: "partner-bad" | "partner-corrected" | "partner-unsafe"; label: string; title: string; line: string; expect: string[]; more: boolean };
export type Approvals = { waiver: boolean; needed: number; needs_second: boolean; others: string[]; words: string; who?: string | null; href: string; seat: string };
export type TryView = {
  sample_key: string; project_id: string; project_name: string; runs: number; kind: SampleKind;
  open_tab: string | null; ready: boolean; reason: string; workflow_key: string | null; files: TryFile[];
  gateway?: Record<string, { url: string; port: number; running: boolean } | null>;
  targets?: Record<string, string | null>;
  approvals?: Approvals;
};
export type ResetResult = { ok: boolean; project_id: string; repo: string; removed: string[]; gateways: string[]; kept: string[] };

export const samplesApi = {
  /** `projectId`: the project open now, through which the org's "BOSS samples" switch is read. */
  list: (signal?: AbortSignal, projectId?: string) =>
    idGet<SampleList>(projectId ? `/v1/samples?project_id=${enc(projectId)}` : "/v1/samples", { signal }),
  setup: (key: string, body: { setup_id?: string; gateway?: GatewayChoice; approvers?: "me" | "keep" } = {}) =>
    idPost<Job>(`/v1/samples/${enc(key)}/setup`, body),
  status: (key: string, signal?: AbortSignal) => idGet<Job>(`/v1/samples/${enc(key)}/setup`, { signal }),
  retry: (key: string, row: string, body: { choice: Fix["choice"]; port?: number; gateway?: GatewayChoice }) =>
    idPost<Job>(`/v1/samples/${enc(key)}/setup/rows/${enc(row)}/retry`, body),
  tryView: (key: string, signal?: AbortSignal) => idGet<TryView>(`/v1/samples/${enc(key)}/try`, { signal }),
  reset: (key: string) => idPost<ResetResult>(`/v1/samples/${enc(key)}/reset`, {}),
  /** Connect your gateway's choices, and — with a base URL — the plan checked before saving. */
  /** `projectId`: the SAMPLE project being set up, once it exists (never the project open now). */
  connectOptions: (key: string, projectId: string | null, g: GatewayChoice | null = null) => {
    const q = new URLSearchParams(projectId ? { project_id: projectId } : {});
    if (g?.base_url) {
      for (const k of ["base_url", "reload_path", "health_path", "directory", "host_id"] as const) {
        const v = g[k];
        if (v) q.set(k, v);
      }
    }
    const qs = q.toString();
    return idGet<ConnectOptions>(`/v1/samples/${enc(key)}/connect-options${qs ? `?${qs}` : ""}`);
  },
};

// ── pure rules ────────────────────────────────────────────────────────────────────────────────

/** The gallery's columns at a width: 5 at 1600, 3 at 1280, 2 at 768, 1 at 400. */
export function galleryColumns(width: number): number {
  if (width >= 1500) return 5;
  if (width >= 1100) return 3;
  if (width >= 640) return 2;
  return 1;
}

/** "4 of 7" and the bar's percent. Done, skipped and owner rows count as settled. */
export function progressOf(job: Pick<Job, "rows">): { done: number; total: number; percent: number; words: string } {
  const total = job.rows.length;
  const done = job.rows.filter((r) => r.state === "done" || r.state === "skipped" || r.state === "owner").length;
  const failed = job.rows.filter((r) => r.state === "failed").length;
  const words = `${done} of ${total}${failed ? ` · ${failed} failed` : ""}`;
  return { done, total, percent: total ? Math.round((done / total) * 100) : 0, words };
}

/** The fixes a row offers, in the wireframe's order (L1): a free port first, then connect, then
 *  finish without; a row with none offers Retry. */
export function fixesOf(row: JobRow): Fix[] {
  // A failed row always offers something (Retry at least); a skipped or waiting one only the
  // fixes the server names (a gateway finished without: Start the stand-in, Connect yours).
  if (row.state === "running" || row.state === "done" || row.state === "owner") return [];
  if (row.state !== "failed" && !row.fixes?.length) return [];
  const order: Fix["choice"][] = ["port", "standin", "retry", "connect", "skip"];
  const fixes = row.fixes?.length ? [...row.fixes] : [{ choice: "retry", label: "Retry" } as Fix];
  return fixes.sort((a, b) => order.indexOf(a.choice) - order.indexOf(b.choice));
}

/** An Expect line's steps: "!Production" is a step where a person comes in. */
export function expectSteps(expect: string[]): { label: string; you: boolean }[] {
  return expect.map((s) => (s.startsWith("!") ? { label: s.slice(1), you: true } : { label: s, you: false }));
}

/** Whether the setup is still going (poll), or settled. */
export const isRunning = (job: Job | null | undefined) => job?.state === "running";

/** A client-made setup id, so the console can read the rows before the POST answers. */
export function newJobId(): string {
  const rnd = typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID().replace(/-/g, "").slice(0, 16)
    : Math.random().toString(16).slice(2, 18).padEnd(16, "0");
  return `smp_${rnd}`;
}

/** The deep link a pack card or the command palette opens a sample's confirm with. */
export function sampleHref(key: string): string {
  return `/?new_project=sample&sample=${encodeURIComponent(key)}`;
}

/** Open a sample's confirm from anywhere in the console (a Library pack card, the palette): the
 *  same `?new_project=sample&sample=<key>` as sampleHref, pushed onto the page you are on, and
 *  the Add-a-project host told (it reads the address on popstate). */
export function openSampleSetup(key: string): void {
  try {
    const url = new URL(window.location.href);
    url.searchParams.set("new_project", "sample");
    url.searchParams.set("sample", key);
    window.history.pushState(null, "", url.toString());
    window.dispatchEvent(new PopStateEvent("popstate"));
  } catch { /* non-browser */ }
}

/** The sample a deep link names (`?sample=`), when the gallery opens. */
export function sampleFromUrl(): string | null {
  try { return new URL(window.location.href).searchParams.get("sample"); } catch { return null; }
}

/** The seat screen, opened on the seat a second approver goes in. */
export function nameOneHref(a?: Pick<Approvals, "href" | "seat"> | null): string {
  return `${a?.href || "/identity/seats"}?seat=${encodeURIComponent(a?.seat || "cao")}`;
}

/** Everything the setup left for an Owner to turn on, once each (the rows' `needs`). */
export function ownerNeedsOf(job: Pick<Job, "rows"> | null | undefined): string[] {
  return [...new Set((job?.rows ?? []).flatMap((r) => r.needs ?? []))];
}
