/**
 * ONE LIVE CONNECTION FOR THE WHOLE BROWSER, WITH PAYLOADS (BOSSAPP-1510; connection starvation,
 * 2026-12-09).
 *
 * The console used the event stream (BOSSAPP-835) only as a "something changed, re-poll" signal,
 * and the build view, the workflow runs and the meeting room polled every 4-15 s on top of it.
 * The stream now carries the rows themselves — transcript turns and tool calls, a step's state,
 * a meeting's state, a step's own output — each authorized and redacted by the API exactly as its
 * polling read is (engine/boss_engine/services/event_stream.py, LIVE SOURCES). This is the one
 * place the browser holds that stream:
 *
 *   * ONE EventSource for the whole BROWSER, not per tab. The console is served over HTTP/1.1 and
 *     a browser gives a host six connections; a stream per tab (two, while a reopen overlapped
 *     the old connection) let three tabs hold all six, and every other request in every tab
 *     waited forever (measured with lsof, PERF-FINAL-2026-12-09). Now the visible tabs of one
 *     signed-in person elect a LEADER with a Web Lock (`boss.live:<principal>`); the leader opens
 *     the one connection for the union of what every tab asked and fans each row out over a
 *     BroadcastChannel of the same name. When the leader closes or is hidden, the lock passes to
 *     the next waiting tab at once, and it resumes from the last id every tab has seen.
 *   * A HIDDEN TAB HOLDS NO STREAM and asks for nothing; when it is shown again its subscribers
 *     read their snapshot (`resync`) once the stream covers them.
 *   * A REOPEN CLOSES FIRST. A changed union closes the connection, then opens the next one,
 *     resuming with the last id (the event log replays; step and meeting state are re-read on
 *     `ready`). Two connections at once is what starved the pool.
 *   * Every subscriber (the shell's invalidation, a build's cockpit, the runs list, the meeting
 *     room) says which sources and runs it wants; a row reaches only the subscribers who asked.
 *   * `ready` (the server: subscribed and caught up) is when a subscriber reads its snapshot:
 *     nothing written after it is missed, and what came before is in the snapshot.
 *   * `connected()` is what the slow fallback poll asks: true only while the browser's stream is
 *     up AND covers what this tab asked (its project, sources and runs). Otherwise it polls.
 *
 * Without Web Locks or BroadcastChannel each tab is its own leader (one connection per visible
 * tab). Pure: `open`, the channel, the locks and the timers are injected, so it is tested for
 * real with fakes (tests/one-event-stream-per-browser.test.ts).
 */

import type { EventSourceLike } from "./console-refresh";
import { openEventStream, registerStreamHolder } from "./long-lived";
import { onPxScope, pxCacheScope } from "./px-cache";


export type LiveSource = "event" | "turn" | "step" | "meeting" | "output";

/** One row as the stream sends it. Events have no `source` on the wire (they are "event"). */
export type LiveRow = {
  source: LiveSource;
  id: string;
  event_type: string;
  project_id?: string;
  entity_type?: string;
  entity_id?: string;
  created_at?: string;
  data: Record<string, unknown>;
};

/** What a subscriber wants. `runIds` names the runs whose transcript / output it shows. */
export type LiveInterest = {
  sources: readonly LiveSource[];
  runIds?: readonly (string | null | undefined)[];
  /** A finer filter on rows that passed sources and runs. */
  match?: (row: LiveRow) => boolean;
};

export type LiveSubscriber = LiveInterest & {
  onRow?: (row: LiveRow) => void;
  /** Subscribed and caught up (also after a reconnect, and after a resync): read the snapshot. */
  onReady?: (why: "ready" | "resync") => void;
  /** The stream went up or down (the fallback poll follows this). */
  onState?: (connected: boolean) => void;
};


export type LiveHub = {
  subscribe(sub: LiveSubscriber): () => void;
  /** The shell's project: rows of this project only (the API authorizes each one anyway). */
  setProject(projectId: string | null): void;
  /** Whether this tab is shown (a hidden tab holds no stream and asks for nothing). */
  setVisible(visible: boolean): void;
  /** Who is signed in: tabs share the stream only with tabs of the same person. */
  setScope(scope: string | null): void;
  /** The starved-navigation safety net: let go of the stream for a while (lib/long-lived.ts). */
  setSuspended(suspended: boolean): void;
  /** The person may read the org's activity: open the org's stream from the start, so a project
   *  switch never reopens it (rows are filtered per tab). A refusal still narrows. */
  preferOrg(yes: boolean): void;
  connected(): boolean;
  /** The URL this tab's connection has open; null when another tab leads, or none is open. */
  url(): string | null;
  /** Whether this tab leads (holds the browser's one connection). */
  leading(): boolean;
  /** An EventSourceLike of the EVENTS only, for the shell's invalidation
   *  (createEventSubscription): it never sees a transcript row. */
  eventsSource(): EventSourceLike;
  close(): void;
};

type Timer = unknown;

/** What BroadcastChannel is to the hub (the browser's, or a test's fake bus). */
export type ChannelLike = {
  postMessage(message: unknown): void;
  onmessage: ((event: { data: unknown }) => void) | null;
  close(): void;
};

/** What navigator.locks is to the hub: `request` holds the lock while `grant`'s promise is open. */
export type LocksLike = {
  request(name: string, options: { signal?: AbortSignal }, grant: () => Promise<void>): Promise<unknown>;
};

/** Sharing one connection across this browser's tabs. */
export type LiveShare = {
  channel(name: string): ChannelLike;
  locks: LocksLike;
  /** This tab's id (unique in the browser). */
  tab: string;
};

export type LiveHubOptions = {
  /** Open the stream at `url` (the console: lib/long-lived.ts openEventStream); null when there is none. */
  open: ((url: string) => EventSourceLike) | null;
  setTimer?: (fn: () => void, ms: number) => Timer;
  clearTimer?: (t: Timer) => void;
  /** A repeating timer (the followers' heartbeat); returns its stop. */
  every?: (fn: () => void, ms: number) => () => void;
  now?: () => number;
  /** Batch subscribe/unsubscribe bursts into one reopen. */
  settleMs?: number;
  /** Share the connection with the browser's other tabs; null: this tab is its own leader. */
  share?: LiveShare | null;
  /** Who is signed in now (the channel and the lock are theirs). */
  scope?: string | null;
  /** Whether the tab is shown now. */
  visible?: boolean;
};

export const LIVE_MAX_RUNS = 8;
/** How often a subscriber polls while the stream is down. */
export const LIVE_FALLBACK_MS = 15_000;
/** Sources the API streams for named runs only. */
const RUN_SCOPED: ReadonlySet<LiveSource> = new Set<LiveSource>(["turn", "output"]);
/** A new leader waits this long for the other tabs to say what they want before it opens. */
export const LIVE_LEAD_SETTLE_MS = 150;
/** A follower says what it wants this often; the leader forgets a tab silent for 3 beats. */
export const LIVE_HEARTBEAT_MS = 20_000;
/** A union across projects streams the org; if the API refuses that, it narrows to one project. */
export const LIVE_ORG_READY_MS = 10_000;
const ORDER: readonly LiveSource[] = ["event", "turn", "step", "meeting", "output"];

/** The stream URL for these sources and runs (same origin: app/api/events/stream proxies it).
 *  Events only and no cursor is exactly the shell's URL of before (lib/console-refresh.ts). */
export function liveUrl(projectId: string | null, sources: ReadonlySet<LiveSource>,
                        runIds: readonly string[], lastEventId?: string | null): string {
  const q = new URLSearchParams();
  if (projectId) q.set("project_id", projectId);
  const only = [...sources].length === 1 && sources.has("event");
  if (!only) q.set("sources", ORDER.filter((s) => sources.has(s)).join(","));
  const runs = [...runIds].sort();
  if (!only && runs.length) q.set("run_id", runs.join(","));
  if (lastEventId) q.set("last_event_id", only ? eventPart(lastEventId) : lastEventId);
  const s = q.toString();
  return `/api/events/stream${s ? `?${s}` : ""}`;
}

/** A live cursor's event id (`c1:<event>|<turn>|<output>`), for an events-only reconnect. */
function eventPart(id: string): string {
  return id.startsWith("c1:") ? id.slice(3).split("|")[0] : id;
}

/** The row a message carries, or null when it is not one. */
export function parseRow(raw: string): LiveRow | null {
  let w: unknown;
  try { w = JSON.parse(raw); } catch { return null; }
  if (!w || typeof w !== "object") return null;
  const o = w as Record<string, unknown>;
  if (typeof o.id !== "string" || typeof o.event_type !== "string") return null;
  const source = (typeof o.source === "string" ? o.source : "event") as LiveSource;
  if (!ORDER.includes(source)) return null;
  return { ...(o as unknown as LiveRow), source,
           data: o.data && typeof o.data === "object" ? o.data as Record<string, unknown> : {} };
}

/** The run a live row belongs to (the API puts it in data.run_id). */
export function rowRun(row: LiveRow): string | null {
  const r = row.data.run_id;
  return typeof r === "string" && r ? r : null;
}

function wants(sub: LiveSubscriber, row: LiveRow): boolean {
  if (!sub.sources.includes(row.source)) return false;
  if (row.source !== "event" && sub.runIds?.length) {
    const run = rowRun(row);
    if (!run || !sub.runIds.includes(run)) return false;
  }
  return sub.match ? sub.match(row) : true;
}


/** What one tab asks the stream for (null: nothing — hidden, suspended, or no subscriber). */
type Want = { project: string | null; sources: LiveSource[]; runs: string[] };

/** What the browser's connection streams now (the leader says it to every tab). */
type Cover = Want;

type Wire =
  | { t: "want"; from: string; want: Want | null }
  | { t: "lead"; from: string }
  | { t: "row"; from: string; data: string; id: string | null; p: string | null }
  | { t: "ready"; from: string; why: "ready" | "resync" }
  | { t: "state"; from: string; up: boolean; cover: Cover | null };

const sameWant = (a: Want | null, b: Want | null): boolean =>
  a === b || (!!a && !!b && a.project === b.project
    && a.sources.join(",") === b.sources.join(",") && a.runs.join(",") === b.runs.join(","));

/** Whether the connection that streams `cover` gives this tab everything it asked. */
function covers(cover: Cover | null, want: Want | null): boolean {
  if (!cover || !want) return false;
  if (cover.project !== null && cover.project !== want.project) return false;
  if (!want.sources.every((s) => cover.sources.includes(s))) return false;
  if (want.sources.some((s) => RUN_SCOPED.has(s)) && !want.runs.every((r) => cover.runs.includes(r))) return false;
  return true;
}

/** The one URL for everything the visible tabs asked. Tabs on different projects share the org
 *  stream (rows are filtered per tab); if the API refuses the org, the most-asked project wins. */
function unionOf(all: Want[], narrow: boolean, preferred: string | null, org = false): Cover | null {
  if (!all.length) return null;
  const sources = new Set<LiveSource>();
  const runs: string[] = [];
  const projects = new Map<string | null, number>();
  for (const w of all) {
    for (const s of w.sources) sources.add(s);
    if (w.sources.some((s) => RUN_SCOPED.has(s))) for (const r of w.runs) if (!runs.includes(r)) runs.push(r);
    projects.set(w.project, (projects.get(w.project) ?? 0) + 1);
  }
  if (!runs.length) for (const k of RUN_SCOPED) sources.delete(k);
  if (!sources.size) return null;
  let project: string | null = null;
  if (projects.size === 1 && !(org && !narrow)) project = [...projects.keys()][0];
  else if (narrow) {
    let best = -1;
    for (const [p, n] of projects) {
      if (p === null) continue;
      if (n > best || (n === best && p === preferred)) { best = n; project = p; }
    }
  }
  return { project, sources: ORDER.filter((s) => sources.has(s)), runs: runs.slice(-LIVE_MAX_RUNS).sort() };
}

/** What `cover` streams and `want` asks, together: sources joined, the runs asked first. */
function grown(cover: Cover, want: Cover): Cover {
  // A connection reopened to grow takes every project-wide source at once (events, step state,
  // meetings): the next area that shows steps or a meeting is not another reopen. Only runs grow
  // one by one (the API streams a transcript for named runs only).
  const sources = new Set<LiveSource>([...cover.sources, ...want.sources, ...GROW_SOURCES]);
  const runs = [...want.runs];
  for (const r of cover.runs) if (!runs.includes(r) && runs.length < LIVE_MAX_RUNS) runs.push(r);
  return { project: want.project, sources: ORDER.filter((s) => sources.has(s)), runs: runs.sort() };
}

const GROW_SOURCES: readonly LiveSource[] = ["event", "step", "meeting"];
/** A tab that briefly asks for nothing (an area's subscribers unmount before the next mounts, a
 *  project switch re-subscribes the shell) keeps its connection this long before letting it go. */
export const LIVE_IDLE_CLOSE_MS = 3_000;

/** Why the browser's connection opened (window.__bossStream, for the measurement harness). */
function logStream(reason: string, url: string | null): void {
  try {
    if (typeof window === "undefined") return;
    const w = window as unknown as { __bossStream?: { at: number; reason: string; url: string | null }[] };
    const list = w.__bossStream ?? (w.__bossStream = []);
    list.push({ at: Date.now(), reason, url: url ? url.replace(/last_event_id=[^&]*/, "last_event_id=…") : null });
    if (list.length > 200) list.shift();
  } catch { /* diagnostics only */ }
}

export function createLiveHub(options: LiveHubOptions): LiveHub {
  const setTimer = options.setTimer ?? ((fn, ms) => setTimeout(fn, ms));
  const clearTimer = options.clearTimer ?? ((t) => clearTimeout(t as ReturnType<typeof setTimeout>));
  // The heartbeat posts a message to the other tabs; it never reads anything from the server.
  const every = options.every ?? ((fn, ms) => {
    let t: ReturnType<typeof setTimeout> | null = null;
    const next = () => { t = setTimeout(() => { fn(); next(); }, ms); };
    next();
    return () => { if (t) clearTimeout(t); t = null; };
  });
  const now = options.now ?? (() => Date.now());
  const settleMs = options.settleMs ?? 30;
  const share = options.share ?? null;
  const tab = share?.tab ?? "solo";
  const subs = new Set<LiveSubscriber>();
  let project: string | null = null;
  let visible = options.visible ?? true;
  let suspended = false;
  let scope: string | null = options.scope ?? null;
  let closed = false;

  // ── What this tab sees (leader or follower) ─────────────────────────────────────────────────
  let cover: Cover | null = null;     // what the browser's connection streams
  let coverUp = false;                // and whether it is up (said `ready`, no error since)
  let upSeen = false;                 // what this tab's subscribers were last told
  let owedResync = false;             // hidden while rows went by: read the snapshot when covered
  let lastId: string | null = null;
  let lastIdProject: string | null = null;

  // ROWS ARE DELIVERED ONCE. A resumed connection replays from its cursor, and a new leader
  // resumes from the last id every tab saw: a row already given to the subscribers is not again.
  const delivered = new Set<string>();
  const order: string[] = [];
  const firstTime = (row: LiveRow): boolean => {
    const key = `${row.source}:${row.id}`;
    if (delivered.has(key)) return false;
    delivered.add(key);
    order.push(key);
    if (order.length > 512) delivered.delete(order.shift()!);
    return true;
  };

  const mine = (): Want | null => {
    if (closed || !visible || suspended || !subs.size || !options.open) return null;
    const sources = new Set<LiveSource>();
    const runs: string[] = [];
    for (const s of subs) {
      for (const k of s.sources) sources.add(k);
      if (s.sources.some((k) => RUN_SCOPED.has(k))) {
        for (const r of s.runIds ?? []) if (r && !runs.includes(r)) runs.push(r);
      }
    }
    // A run-scoped source with no run to stream for asks the API for nothing it would send.
    if (!runs.length) for (const k of RUN_SCOPED) sources.delete(k);
    if (!sources.size) return null;
    return { project, sources: ORDER.filter((s) => sources.has(s)), runs: runs.slice(-LIVE_MAX_RUNS).sort() };
  };

  const refreshUp = () => {
    if (!visible) return;   // a hidden tab is told nothing (its fallback poll does not run hidden)
    const next = coverUp && covers(cover, mine());
    if (next !== upSeen) {
      upSeen = next;
      for (const s of [...subs]) s.onState?.(next);
    }
    if (next && owedResync) {
      owedResync = false;
      for (const s of [...subs]) s.onReady?.("resync");
    }
  };

  const receive = (data: string, id: string | null, p: string | null) => {
    if (!visible) return;
    if (id) { lastId = id; lastIdProject = p; }
    const row = parseRow(data);
    if (!row) return;
    // Another tab's project, on a shared org stream: not this tab's to show.
    if (project && row.project_id && row.project_id !== project) return;
    if (!firstTime(row)) return;
    for (const s of [...subs]) if (wants(s, row)) s.onRow?.(row);
  };

  const readyHere = (why: "ready" | "resync") => {
    refreshUp();
    if (!visible || !upSeen) return;
    for (const s of [...subs]) s.onReady?.(why);
  };

  // ── The channel (one per signed-in person) ──────────────────────────────────────────────────
  let channel: ChannelLike | null = null;
  const room = () => `boss.live:${scope ?? "anonymous"}`;
  const post = (msg: Wire) => { try { channel?.postMessage(msg); } catch { /* the channel closed */ } };

  // ── Leading: the one connection ─────────────────────────────────────────────────────────────
  let role: "idle" | "waiting" | "leader" = share ? "idle" : "leader";
  const others = new Map<string, { want: Want; at: number }>();
  let source: EventSourceLike | null = null;
  let openUrl: string | null = null;
  let pending: Timer | null = null;
  let narrow = false;
  // ONE STREAM ACROSS PROJECT SWITCHES (release re-measure, 2026-12-09: 36 reconnects in 7 min,
  // one per project change). Once the person has moved between projects, the connection is the
  // org's, filtered per tab (receive), and a later switch changes the filter, not the
  // connection. If the API will not stream the org to this person (no `ready`, or an error
  // before it), it narrows to the project as before.
  let orgWide = false;
  let orgTimer: Timer | null = null;
  let releaseLock: (() => void) | null = null;
  let abortLock: AbortController | null = null;

  const announce = () => { if (role === "leader") post({ t: "state", from: tab, up: coverUp, cover }); };

  const closeSource = () => {
    if (orgTimer !== null) { clearTimer(orgTimer); orgTimer = null; }
    if (!source) return;
    source.onmessage = null; source.onerror = null; source.close();
    source = null;
    openUrl = null;
  };

  let idleSince = 0;
  const reconcile = (force = false, why = "") => {
    pending = null;
    if (closed || role !== "leader") return;
    for (const [id, o] of others) if (now() - o.at > 3 * LIVE_HEARTBEAT_MS) others.delete(id);
    const all = [mine(), ...[...others.values()].map((o) => o.want)].filter((w): w is Want => !!w);
    const projects = new Set(all.map((w) => w.project));
    // The union moved from one project to another (this tab's switch, or another tab's): org-wide
    // from now on, so the next switch keeps the connection.
    const only = projects.size === 1 ? [...projects][0] : undefined;
    if (cover?.project && only && only !== cover.project) orgWide = true;
    if (projects.size <= 1 && !orgWide) narrow = false;
    let want = unionOf(all, narrow, project, orgWide);
    // ASKED FOR NOTHING, FOR A MOMENT (an area's subscribers unmount before the next mounts): the
    // connection stays LIVE_IDLE_CLOSE_MS before it goes — unless hidden or let go on purpose.
    if (!want && source && !force && visible && !suspended && !closed) {
      if (!idleSince) idleSince = now();
      if (now() - idleSince < LIVE_IDLE_CLOSE_MS) { schedule(LIVE_IDLE_CLOSE_MS); return; }
    }
    idleSince = 0;
    // Nobody here or in another tab asks for anything: the leader lets the lock go too.
    if (!want && share && role === "leader") { resign(); return; }
    // THE CONNECTION ONLY GROWS (1.4.1-pre: 29 connections in ~6 min, most living 1-3 s). Every
    // area move changed what the tabs asked for (Command Center's step rows, a build's runs) and
    // each change reopened the stream. Now a connection that already streams everything asked
    // stays (the rows nobody asked for are dropped per tab, in receive); one that does not is
    // reopened for what it streamed AND what is asked, so moving back is not another reopen. It
    // shrinks to the exact union only when it is renewed anyway (the server's `bye`).
    if (!force && want && source && cover && covers(cover, want)) { announce(); refreshUp(); return; }
    if (!force && want && cover && source && cover.project === want.project) want = grown(cover, want);
    const url = want ? liveUrl(want.project, new Set(want.sources), want.runs) : null;
    if (url === openUrl && !force) { announce(); refreshUp(); return; }
    logStream(why || (!source ? "open" : !want ? "nothing asked" : cover && cover.project !== want.project
      ? "project" : "grow"), url);
    // A REOPEN CLOSES FIRST: two connections at once is what starved the pool.
    closeSource();
    coverUp = false;
    cover = want;
    if (!url || !want || !options.open) {
      cover = null;
      announce(); refreshUp();
      return;
    }
    // RESUME WHERE THE LAST CONNECTION WAS: its last id (a cursor, or an event id) rides the URL,
    // since a new EventSource cannot send Last-Event-ID itself. Another project's means nothing.
    const resume = lastId && lastIdProject === want.project ? lastId : null;
    const full = resume ? `${url}${url.includes("?") ? "&" : "?"}last_event_id=${encodeURIComponent(
      url.includes("sources=") ? resume : eventPart(resume))}` : url;
    let es: EventSourceLike;
    try { es = options.open(full); } catch { cover = null; announce(); refreshUp(); return; }
    source = es;
    openUrl = url;
    const p = want.project;
    es.onmessage = (msg) => {
      if (source !== es) return;
      const id = msg.lastEventId || null;
      post({ t: "row", from: tab, data: msg.data, id, p });
      receive(msg.data, id, p);
    };
    es.addEventListener("ready", () => {
      if (source !== es) return;
      if (orgTimer !== null) { clearTimer(orgTimer); orgTimer = null; }
      coverUp = true;
      announce();
      post({ t: "ready", from: tab, why: "ready" });
      readyHere("ready");
    });
    es.addEventListener("resync", () => {
      if (source !== es) return;
      post({ t: "ready", from: tab, why: "resync" });
      readyHere("resync");
    });
    // The server ends a stream at its max_seconds and says so first: the next one opens now.
    es.addEventListener("bye", () => { if (source === es) reconcile(true, "bye"); });
    // EventSource reconnects by itself (with Last-Event-ID); until it says `ready` again the
    // subscribers poll slowly.
    const askedOrg = want.project === null && (orgWide || projects.size > 1);
    es.onerror = () => {
      // The org refused before it ever came up: narrow at once, not after LIVE_ORG_READY_MS.
      if (source === es && !coverUp && askedOrg && !narrow) { narrow = true; reconcile(true, "org refused"); return; }
      if (source === es) logStream("error (the browser reconnects)", openUrl);
      if (source !== es || !coverUp) return;
      coverUp = false;
      announce(); refreshUp();
    };
    // The org stream across projects: if it never comes up, the API refused it here; narrow.
    if (askedOrg) {
      orgTimer = setTimer(() => {
        orgTimer = null;
        if (source === es && !coverUp) { narrow = true; reconcile(true); }
      }, LIVE_ORG_READY_MS);
    }
    announce(); refreshUp();
  };

  const schedule = (ms = settleMs) => {
    if (pending !== null || closed) return;
    pending = setTimer(() => reconcile(), ms);
  };

  const resign = () => {
    if (role !== "leader") return;
    if (pending !== null) { clearTimer(pending); pending = null; }
    closeSource();
    coverUp = false;
    cover = null;
    post({ t: "state", from: tab, up: false, cover: null });
    others.clear();
    role = "idle";
    const release = releaseLock;
    releaseLock = null;
    release?.();
  };

  const requestLock = () => {
    if (!share || role !== "idle" || closed) return;
    role = "waiting";
    const ac = typeof AbortController === "function" ? new AbortController() : null;
    abortLock = ac;
    const name = room();
    const grant = () => new Promise<void>((release) => {
      if (closed || role !== "waiting" || abortLock !== ac || room() !== name) { release(); return; }
      abortLock = null;
      releaseLock = release;
      role = "leader";
      others.clear();
      post({ t: "lead", from: tab });
      // The other tabs answer `lead` with what they want: wait a moment for them, then open.
      schedule(LIVE_LEAD_SETTLE_MS);
    });
    try {
      share.locks.request(name, ac ? { signal: ac.signal } : {}, grant).catch(() => {
        if (abortLock === ac) { abortLock = null; if (role === "waiting") role = "idle"; }
      });
    } catch {
      abortLock = null;
      role = "idle";
    }
  };

  const stopWaiting = () => {
    if (role !== "waiting") return;
    const ac = abortLock;
    abortLock = null;
    role = "idle";
    try { ac?.abort(); } catch { /* already granted or gone */ }
  };

  let posted: Want | null = null;
  const postWant = (w: Want | null, again = false) => {
    if (!share || role === "leader") return;
    if (!again && sameWant(posted, w)) return;
    posted = w;
    post({ t: "want", from: tab, want: w });
  };

  const onWire = (msg: Wire) => {
    if (!msg || typeof msg !== "object" || msg.from === tab || closed) return;
    switch (msg.t) {
      case "want":
        if (role !== "leader") return;
        if (msg.want) others.set(msg.from, { want: msg.want, at: now() });
        else others.delete(msg.from);
        schedule();
        return;
      case "lead":
        if (role === "leader") return;
        postWant(mine(), true);
        return;
      case "row":
        if (role === "leader") return;
        receive(msg.data, msg.id, msg.p);
        return;
      case "ready":
        if (role === "leader") return;
        readyHere(msg.why);
        return;
      case "state":
        if (role === "leader") return;
        cover = msg.cover;
        coverUp = msg.up;
        refreshUp();
        return;
      default:
    }
  };

  const join = () => {
    if (!share || channel || closed) return;
    try {
      channel = share.channel(room());
      channel.onmessage = (ev) => onWire(ev.data as Wire);
    } catch { channel = null; }
  };

  const leave = () => {
    if (!share) return;
    postWant(null);
    stopWaiting();
    resign();
    try { if (channel) { channel.onmessage = null; channel.close(); } } catch { /* gone */ }
    channel = null;
    posted = null;
    cover = null;
    coverUp = false;
  };

  // A follower says what it wants now and then: a leader forgets a tab that went quiet (closed
  // without a word), so its runs stop riding the connection.
  let stopBeat: (() => void) | null = null;
  const beat = () => {
    if (stopBeat || !share) return;
    stopBeat = every(() => {
      if (closed) return;
      if (role === "leader") schedule();
      else if (posted) postWant(posted, true);
    }, LIVE_HEARTBEAT_MS);
  };

  /** Everything follows from what this tab wants now. */
  const sync = () => {
    if (closed) return;
    const w = mine();
    if (!share) { schedule(); refreshUp(); return; }
    if (w) { join(); beat(); }
    postWant(w);
    if (w && role === "idle") requestLock();
    if (!w) {
      // Asked for nothing only for a moment, still shown: the leader keeps the lock and the
      // connection LIVE_IDLE_CLOSE_MS (reconcile decides then); hidden or let go: at once.
      if (role === "leader" && visible && !suspended) { schedule(); refreshUp(); return; }
      stopWaiting(); resign();
    }
    if (role === "leader") schedule();
    refreshUp();
  };

  const hub: LiveHub = {
    subscribe(sub) {
      subs.add(sub);
      if (upSeen) sub.onState?.(true);
      sync();
      return () => { subs.delete(sub); sync(); };
    },
    setProject(projectId) {
      if (projectId === project) return;
      project = projectId;
      sync();
    },
    setVisible(next) {
      if (next === visible) return;
      if (!next && subs.size) owedResync = true;
      visible = next;
      sync();
    },
    setScope(next) {
      if (next === scope) return;
      // ANOTHER PERSON: nothing of the last one's stream stays — not the channel, not the cursor.
      leave();
      scope = next;
      orgWide = false; narrow = false;
      lastId = null; lastIdProject = null;
      delivered.clear(); order.length = 0;
      if (upSeen && visible) { upSeen = false; for (const s of [...subs]) s.onState?.(false); }
      sync();
    },
    preferOrg(yes) {
      if (narrow || orgWide === yes) return;
      orgWide = yes;
      sync();
    },
    setSuspended(next) {
      if (next === suspended) return;
      suspended = next;
      if (next && subs.size) owedResync = true;
      sync();
    },
    connected: () => upSeen,
    url: () => openUrl,
    leading: () => role === "leader" && source !== null,
    eventsSource() {
      const fake: EventSourceLike & { _listeners: Map<string, ((ev: { data: string }) => void)[]> } = {
        onmessage: null,
        onerror: null,
        _listeners: new Map(),
        addEventListener(type, listener) {
          const list = fake._listeners.get(type) ?? [];
          list.push(listener);
          fake._listeners.set(type, list);
        },
        close() { off(); },
      };
      const off = hub.subscribe({
        sources: ["event"],
        onRow: (row) => fake.onmessage?.({ data: JSON.stringify(row), lastEventId: row.id }),
        onReady: (why) => { if (why === "resync") for (const l of fake._listeners.get("resync") ?? []) l({ data: "{}" }); },
      });
      return fake;
    },
    close() {
      if (closed) return;
      leave();
      closed = true;
      if (pending !== null) { clearTimer(pending); pending = null; }
      stopBeat?.(); stopBeat = null;
      subs.clear();
      closeSource();
      cover = null;
      coverUp = false;
    },
  };
  return hub;
}

let shared: LiveHub | null = null;

function newTabId(): string {
  try {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") return crypto.randomUUID();
  } catch { /* not a secure context */ }
  return `tab-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

/** The browser's sharing, when it has both Web Locks and BroadcastChannel. */
function browserShare(): LiveShare | null {
  if (typeof window === "undefined" || typeof window.BroadcastChannel !== "function") return null;
  const locks = (typeof navigator !== "undefined" ? (navigator as Navigator & { locks?: LocksLike }).locks : undefined);
  if (!locks || typeof locks.request !== "function") return null;
  return {
    channel: (name) => new window.BroadcastChannel(name) as unknown as ChannelLike,
    locks,
    tab: newTabId(),
  };
}

/** The console's hub (one per tab; one connection per browser). Without EventSource (an old
 *  browser, a test) it never connects, and every subscriber keeps its fallback poll. */
export function liveHub(): LiveHub {
  if (shared) return shared;
  const can = typeof window !== "undefined" && typeof window.EventSource === "function";
  const shown = () => typeof document === "undefined" || document.visibilityState !== "hidden";
  const hub = createLiveHub({
    open: can ? openEventStream : null,
    share: can ? browserShare() : null,
    scope: pxCacheScope(),
    visible: shown(),
  });
  shared = hub;
  if (typeof document !== "undefined" && typeof window !== "undefined") {
    document.addEventListener("visibilitychange", () => hub.setVisible(shown()));
    // Leaving (or into the back-forward cache): let the lock and the connection go now.
    window.addEventListener("pagehide", () => hub.setVisible(false));
    window.addEventListener("pageshow", () => hub.setVisible(shown()));
  }
  // Set during the identity provider's render: act on it after the render, not inside it.
  onPxScope((next) => { queueMicrotask(() => hub.setScope(next)); });
  registerStreamHolder({
    held: () => (hub.leading() ? 1 : 0),
    release: () => hub.setSuspended(true),
    resume: () => hub.setSuspended(false),
  });
  return hub;
}

/** Tests: forget the page's hub. */
export function resetLiveHubForTests(): void {
  shared?.close();
  shared = null;
}
