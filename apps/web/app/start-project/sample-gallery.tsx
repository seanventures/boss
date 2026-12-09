"use client";

/**
 * TRY A SAMPLE — THE GALLERY AND ITS SETUP (BOSSAPP-1592; wireframes H–M, lib/samples.ts).
 *
 *   gallery   H  every sample BOSS ships, Hello world pre-selected (↵ sets it up); a sample you
 *                already have says Open (and, for the gateway sample, ⋯ Reset to start)
 *   confirm   I  what BOSS creates, row by row, and the pre-picked chips (Gateway: stand-in or
 *                yours; Code: this machine; Approver: you; 2nd approver: name one). The banking
 *             M  samples have no repo or gateway: their rows are the Knowledge Graph's own loader
 *   progress  J  the same rows turning done or failed, polled from the server (leaving is safe);
 *             L1 a failed row's fix in place: Use :<port> · Connect your gateway · Finish without
 *   done      K  "<project> is ready": Try it with the partner's bad or corrected file (the one
 *                start door, `sample_input`), the second-approver line, More › the unsafe file
 *   exists    L3 You already have this sample: Open, Reset to start (asks once)
 *
 * Hello world keeps its own one-press path (sample-start.tsx): it builds as it is set up.
 */
import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  ArrowArcLeft, ArrowClockwise, ArrowCounterClockwise, ArrowLeft, ArrowRight, ArrowSquareOut, ArrowUpRight, CaretRight, Check, CheckCircle, CheckSquare, Circle, CircleNotch, Code, Database, Detective, DotsThree, FileText, Fingerprint, Flask, Folder, FolderOpen, GitBranch, Globe, Graph, Hourglass, Info, Laptop, LinkSimple, ListChecks, LockSimple, Play, Plug, PlugsConnected, Robot, RocketLaunch, Scales, TreeStructure, User, UserPlus, Users, Warning, X, XCircle,
} from "@phosphor-icons/react";

import { consoleHref } from "../console-href";
import { useAreaKeydown } from "../../lib/area-keys";
import { GatedButton } from "../../components/gated";
import { useGuardedCall } from "../../components/identity/identity-provider";
import { IdentityError } from "../../lib/identity/api";
import { projectPageHref } from "../../lib/start-project";
import { hostLabel } from "../../lib/host-label";
import {
  expectSteps, fixesOf, isRunning, nameOneHref, newJobId, ownerNeedsOf, progressOf, samplesApi,
  type ConnectOptions, type ConnectPlan, type Fix, type GatewayChoice, type Job, type JobRow, type SampleItem, type SampleList, type TryFile, type TryView,
} from "../../lib/samples";
import { StartRefusal, asReadiness, type PendingRefusal, type Readiness } from "../workflow-readiness-ui";
import { post } from "../workflows/delivery-api";
import { SampleNeeds } from "./sample-start";
import "./add-project.css";
import "./sample-gallery.css";

type View = "gallery" | "confirm" | "progress" | "done" | "exists";

/** Hello world's own path (useSampleStart), handed in by the sheet that owns it. */
export type HelloWorldStart = {
  run: () => void;
  busy: boolean;
  refusal: Readiness | null;
  accepted: string[];
  accept: (keys: string[]) => void;
  /** Hello world's refusal, in words (the owning sheet's error line). */
  error?: string | null;
};

const ICONS: Record<string, React.ComponentType<{ size?: number; weight?: "fill" | "duotone" | "bold" | "regular"; "aria-hidden"?: boolean }>> = {
  code: Code, "plugs-connected": PlugsConnected, database: Database, detective: Detective, scales: Scales,
};
const ROW_ICONS: Record<string, React.ComponentType<{ size?: number; "aria-hidden"?: boolean }>> = {
  project: Folder, repo: GitBranch, workflow: TreeStructure, agents: Robot, gateway: Globe, targets: RocketLaunch,
  approvers: Users, knowledge: Graph, connectors: Plug,
};

/** A refusal in words: the API's message, the step-up cancelled, or the error. */
export function sampleWords(e: unknown): string {
  if (e instanceof IdentityError) {
    if (e.code === "step_up_cancelled") return "Not set up: you cancelled the check.";
    const msg = typeof e.body.message === "string" ? e.body.message
      : typeof (e.body.detail as { message?: unknown } | undefined)?.message === "string"
        ? String((e.body.detail as { message: string }).message) : null;
    return msg ?? e.message;
  }
  return e instanceof Error ? e.message : String(e);
}

/** A console link that leaves the sheet: no `new_project`, no `sample`. */
function leave(href: string): string {
  const [path, query = ""] = href.split("?");
  const p = new URLSearchParams(query);
  p.delete("new_project"); p.delete("sample");
  return `${path || "/"}?${p.toString()}`;
}

function runIdOf(data: unknown): string | null {
  const d = (data ?? {}) as { run?: { id?: string }; id?: string; run_id?: string; workflow_run_id?: string };
  return d.run?.id ?? d.workflow_run_id ?? d.run_id ?? d.id ?? null;
}

/** Connect yours' inputs are complete enough to check: a base URL and an absolute folder. */
export function connectReady(g: GatewayChoice): boolean {
  return /^https?:\/\//.test(g.base_url ?? "") && (g.directory ?? "").startsWith("/");
}

/** Why Connect yours cannot be checked yet, in words (its disabled button's tooltip). */
export function connectMissing(g: GatewayChoice): string | null {
  const missing = [
    /^https?:\/\//.test(g.base_url ?? "") ? null : "a Base URL (http:// or https://)",
    (g.directory ?? "").startsWith("/") ? null : "a Tenant folder (starting with /)",
  ].filter(Boolean);
  return missing.length ? `Fill in ${missing.join(" and ")}` : null;
}

/** WHY SET UP SAMPLE IS HELD for a connected gateway, or null (its disabled button's tooltip).
 *  One rule for the button and the confirm's gateway row (UI re-walk 2 N-9): the gateway must be
 *  filled in, open to this person, and CHECKED (Use this gateway) with no refusal. A refused
 *  plan held only the form, and Set up sample posted the refused gateway into the step-up. */
export function setupHeldBy(g: GatewayChoice, plan: ConnectPlan | null, denied: string | null): string | null {
  if (g.mode !== "connect") return null;
  if (denied) return "Connect yours is not open to you: choose Stand-in to set it up";
  const missing = connectMissing(g);
  if (missing) return `${missing} to set it up`;
  if (!plan) return "Press Use this gateway first: BOSS checks it before setup";
  if (!plan.ok) {
    const why = plan.problems[0] ?? (plan.reload.ok ? "" : plan.reload.words ?? "");
    return `BOSS refused this gateway${why ? `: ${why}` : ""}`;
  }
  return null;
}

function Flow({ steps, testid }: { steps: string[]; testid?: string }) {
  return (
    <span className="smp-flow" data-testid={testid}>
      {expectSteps(steps).map((s, i) => (
        <React.Fragment key={`${s.label}-${i}`}>
          {i ? <CaretRight size={10} aria-hidden /> : null}
          <span className="smp-step" data-you={s.you || undefined}>{s.label}</span>
        </React.Fragment>
      ))}
    </span>
  );
}

export function SampleGallery({ list, homeId, initialKey = null, onClose, onBack, go, helloWorld, pollMs = 1000, soon }: {
  list: SampleList;
  homeId: string;
  /** A deep link's sample (`?sample=`): its confirm (or, if set up, its state) opens directly. */
  initialKey?: string | null;
  onClose: () => void;
  /** Back to Add a project. */
  onBack?: () => void;
  go: (href: string) => void;
  helloWorld: HelloWorldStart;
  pollMs?: number;
  /** A "Coming soon" sample that a knowledge-graph preset already covers (Regulatory): its card
   *  offers that preset, so the old capability stays one press away (parity 2026-12-08). */
  soon?: { keys: string[]; open: (key: string) => void };
}) {
  const titleId = useId();
  const guarded = useGuardedCall();
  const items = useMemo(() => [...list.items].sort((a, b) => a.order - b.order), [list.items]);
  const byKey = useCallback((k: string | null) => items.find((i) => i.key === k) ?? null, [items]);
  const [selected, setSelected] = useState<string>(() => (byKey(initialKey) ? initialKey! : (items[0]?.key ?? "hello-world")));
  const [view, setView] = useState<View>("gallery");
  const [job, setJob] = useState<Job | null>(null);
  const [tried, setTried] = useState<TryView | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [gateway, setGateway] = useState<GatewayChoice>({ mode: "standin" });
  const [connectOpen, setConnectOpen] = useState(false);
  const [connectChoices, setConnectChoices] = useState<ConnectOptions | null>(null);
  const [connectPlan, setConnectPlan] = useState<ConnectPlan | null>(null);
  /** Connect yours refused for this person (403): who can, in words; the form stays disabled. */
  const [connectDenied, setConnectDenied] = useState<string | null>(null);
  /** Connect yours could not be read or checked (not a refusal): said in the form, in place. */
  const [connectError, setConnectError] = useState<string | null>(null);
  /** The org's vacant approval seats: name the person ("me") or leave them ("keep"). */
  const [seats, setSeats] = useState<"me" | "keep">("me");
  const [resetAsk, setResetAsk] = useState(false);
  const [more, setMore] = useState(false);
  const [refusal, setRefusal] = useState<PendingRefusal | null>(null);
  const item = byKey(selected);
  /** Set up sample held for the gateway (setupHeldBy): said as its tooltip and in the gateway row. */
  const heldBy = item?.kind === "gateway" ? setupHeldBy(gateway, connectPlan, connectDenied) : null;
  // The sample project being set up (once it exists): Connect yours reads its hosts there.
  const sampleProjectId = job?.project_id ?? item?.existing?.project_id ?? null;
  // Connect your gateway's folders and Fleet hosts, read once the form opens.
  useEffect(() => {
    if (!connectOpen || !item || connectChoices) return;
    let alive = true;
    samplesApi.connectOptions(item.key, sampleProjectId).then((o) => { if (alive) { setConnectChoices(o); setConnectDenied(null); setConnectError(null); } })
      .catch((e) => {
        if (!alive) return;
        setConnectChoices({ folders: [], hosts: [] });
        if (e instanceof IdentityError && e.status === 403) setConnectDenied(sampleWords(e));
        else setConnectError(`Could not read where your gateway's files may go: ${sampleWords(e)}`);
      });
    return () => { alive = false; };
  }, [connectOpen, item, sampleProjectId, connectChoices]);

  // ── reading the server's state (persistence: the server is the record) ────────────────────
  const loadTry = useCallback(async (key: string) => {
    try {
      const t = await samplesApi.tryView(key);
      setTried(t);
      return t;
    } catch (e) {
      setError(sampleWords(e));
      return null;
    }
  }, []);

  const showDone = useCallback(async (key: string) => {
    setView("done");
    await loadTry(key);
  }, [loadTry]);

  /** The setup's rows as they stand (live, or read from what exists), to fix one in place. */
  const showSetup = useCallback(async (key: string) => {
    setError(null);
    try {
      setJob(await samplesApi.status(key));
      setView("progress");
    } catch (e) {
      setError(sampleWords(e));
    }
  }, []);

  /** Open a sample at whatever state it is in now: running → progress, set up → exists, else confirm. */
  const openSample = useCallback(async (key: string) => {
    const it = byKey(key);
    if (!it) return;
    setSelected(key); setError(null); setNote(null); setResetAsk(false); setRefusal(null);
    if (it.kind === "app") { setView("gallery"); return; }
    if (it.setup?.state === "running" || (it.existing && it.setup?.state && it.setup.state !== "done")) {
      try {
        const j = await samplesApi.status(key);
        setJob(j);
        setView(j.state === "done" ? "exists" : "progress");
        return;
      } catch (e) {
        if (!(e instanceof IdentityError && e.status === 404)) setError(sampleWords(e));
      }
    }
    setView(it.existing ? "exists" : "confirm");
  }, [byKey]);

  // A deep link opens its sample at once.
  const opened = useRef(false);
  useEffect(() => {
    if (opened.current || !initialKey || !byKey(initialKey)) return;
    opened.current = true;
    void openSample(initialKey);
  }, [initialKey, byKey, openSample]);

  // ── polling while the setup runs on the server ─────────────────────────────────────────────
  // Only a setup the server ACCEPTED is polled (the POST answered with its job): never while
  // the step-up is still open, and never again once the server says it has no such setup.
  const running = view === "progress" && isRunning(job);
  useEffect(() => {
    if (!running || !item) return undefined;
    let alive = true;
    let h = 0;
    const stop = () => { alive = false; window.clearInterval(h); };
    const tick = async () => {
      try {
        const j = await samplesApi.status(item.key);
        if (alive && j) setJob(j);
      } catch (e) {
        if (!alive) return;
        if (e instanceof IdentityError && e.status === 404) {
          // The server no longer has it (a restart before anything was made): stop asking.
          stop();
          setJob(null);
          setError("This setup is not on the server any more. Set it up again.");
          setView(item.existing ? "exists" : "confirm");
        }
        /* anything else: the next tick asks again */
      }
    };
    h = window.setInterval(() => void tick(), pollMs);
    return stop;
  }, [running, item, pollMs]);

  // A setup that finished cleanly WHILE WATCHED goes to Done by itself; rows opened to fix one
  // (See setup, Set up the gateway) stay open.
  const watched = useRef(false);
  useEffect(() => {
    if (view !== "progress") { watched.current = false; return; }
    if (isRunning(job)) { watched.current = true; return; }
    if (watched.current && job && job.state === "done" && item) { watched.current = false; void showDone(item.key); }
  }, [view, job, item, showDone]);

  // ── the presses ────────────────────────────────────────────────────────────────────────────
  const setUp = async () => {
    // ⌘↵ reaches here too: a held setup (a refused or unchecked gateway) is never posted.
    if (!item || busy || heldBy) return;
    if (item.kind === "app") { helloWorld.run(); return; }
    setBusy("setup"); setError(null);
    // The confirm stays up (its button spinning) while the person confirms it's them; progress
    // shows only once the server accepted the setup. A cancelled check leaves nothing to poll.
    try {
      const body = { setup_id: newJobId(), ...(item.kind === "gateway" ? { gateway, approvers: seats } : {}) };
      const j = await guarded(`Set up the ${item.title} sample.`, () => samplesApi.setup(item.key, body));
      setJob(j);
      // Accepted and already done (a quick sample, or `wait`): straight to Done; else the rows.
      if (j.state === "done") void showDone(item.key);
      else setView("progress");
    } catch (e) {
      setError(sampleWords(e));
    } finally {
      setBusy(null);
    }
  };

  const fix = async (row: JobRow, f: Fix, connect?: GatewayChoice) => {
    if (!item || busy) return;
    setBusy(`fix-${row.key}`); setError(null);
    try {
      const body: { choice: Fix["choice"]; port?: number; gateway?: GatewayChoice } = { choice: f.choice };
      if (f.choice === "port" && f.port) body.port = f.port;
      if (f.choice === "connect" && connect) body.gateway = { ...connect, mode: "connect" };
      const j = await guarded(`Fix the ${row.label} row.`, () => samplesApi.retry(item.key, row.key, body));
      setJob(j);
      setConnectOpen(false);
    } catch (e) {
      setError(sampleWords(e));
    } finally {
      setBusy(null);
    }
  };

  const tryIt = async (file: TryFile) => {
    if (!tried || busy || !tried.workflow_key) return;
    setBusy(file.key); setError(null); setRefusal(null);
    const start = async (startAnyway: string[] = []) => {
      const r = await post("start", {
        project_id: tried.project_id, workflow_key: tried.workflow_key, sample_input: file.key,
        dedupe_key: `sample:${tried.project_id}:${file.key}:${Date.now().toString(36)}`,
        ...(startAnyway.length ? { start_anyway: startAnyway } : {}),
      });
      const readiness = r.ok ? null : asReadiness(r.readiness);
      if (readiness) {
        setRefusal({ label: file.title, message: String(r.error ?? ""), readiness, retry: (keys) => start(keys) });
        setBusy(null);
        return;
      }
      if (!r.ok) { setError(typeof r.error === "string" && r.error ? r.error : `${file.title} did not start.`); setBusy(null); return; }
      const runId = runIdOf(r.data);
      go(leave(consoleHref({ area: "delivery_workflows", project_id: tried.project_id, ...(runId ? { wfr: runId } : {}) })));
    };
    await start();
  };

  const reset = async () => {
    if (!item || busy) return;
    if (!resetAsk) { setResetAsk(true); return; }
    setBusy("reset"); setError(null); setNote(null);
    try {
      const r = await guarded(`Reset the ${item.title} sample.`, () => samplesApi.reset(item.key));
      setNote(`Put back as shipped: the repo${r.removed.length ? `, ${r.removed.length} deployed file${r.removed.length === 1 ? "" : "s"} removed` : ""}${r.gateways.length ? `, the stand-in restarted` : ""}. Runs stay in history.`);
      setResetAsk(false);
    } catch (e) {
      setError(sampleWords(e));
    } finally {
      setBusy(null);
    }
  };

  const projectHref = (pid: string, it: SampleItem | null) => leave(
    it?.kind === "data" ? knowledgeHref(pid, homeId) : projectPageHref(pid, homeId));

  // ── keys: Esc closes; ↵ sets up the selected card; ⌘↵ the confirm ──────────────────────────
  const setUpRef = useRef(setUp);
  setUpRef.current = setUp;
  useAreaKeydown((e) => {
    if (e.defaultPrevented) return;
    const typing = (e.target as HTMLElement | null)?.closest?.("input, textarea, select");
    if (e.key === "Escape" && !busy) { onClose(); return; }
    if (e.key !== "Enter" || typing) return;
    if (view === "gallery" && !e.metaKey && !e.ctrlKey && item) {
      e.preventDefault();
      if (item.existing && item.kind !== "app") void openSample(item.key);
      else if (item.existing) go(projectHref(item.existing.project_id, item));
      else if (item.kind === "app") helloWorld.run();
      else setView("confirm");
    } else if (view === "confirm" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault(); void setUpRef.current();
    }
  }, { target: "document" });

  // ── the views ──────────────────────────────────────────────────────────────────────────────
  const Icon = (item && ICONS[item.icon]) || Flask;
  const title = view === "gallery" || !item ? "Try a sample"
    : `${item.title} · sample`;

  const gallery = (
    <div className="smp-gal" data-testid="smp-gallery" role="listbox" aria-label="Samples">
      {items.map((it) => {
        const I = ICONS[it.icon] || Flask;
        const on = it.key === selected;
        const settingUp = it.setup?.state === "running";
        return (
          <div key={it.key} className="smp-card" role="option" aria-selected={on} data-on={on || undefined}
               data-testid={`smp-card-${it.key}`} onClick={() => setSelected(it.key)}>
            <div className="smp-row">
              <span className="smp-ico" aria-hidden><I size={16} weight="duotone" /></span>
              <span className="npx-spacer" />
              <span className="npx-tag" data-tone="grey">{it.minutes} min</span>
            </div>
            <b className="smp-nm">{it.title}</b>
            <p className="smp-ln">{it.line}</p>
            <div className="smp-cr">
              {it.creates.map((c) => (
                <span key={c.kind + c.label} className="npx-chip" title={c.detail} data-testid={`smp-creates-${it.key}-${c.kind}`}>{c.label}</span>
              ))}
            </div>
            <div className="smp-acts">
              {it.existing ? (
                <>
                  <button type="button" className="npx-btn" data-kind="primary" data-size="s" data-testid={`smp-open-${it.key}`}
                          title={`Open ${it.existing.name}`}
                          onClick={(e) => { e.stopPropagation(); go(projectHref(it.existing!.project_id, it)); }}>
                    <ArrowUpRight size={13} aria-hidden /> Open</button>
                  {it.kind === "gateway" ? (
                    <button type="button" className="npx-btn" data-kind="ghost" data-size="s" data-testid={`smp-more-${it.key}`}
                            aria-label="Reset to start" title="Reset to start · puts the repo, targets and data back"
                            onClick={(e) => { e.stopPropagation(); void openSample(it.key); }}>
                      <DotsThree size={14} aria-hidden /></button>
                  ) : null}
                  {settingUp ? (
                    <button type="button" className="npx-btn" data-size="s" data-testid={`smp-progress-${it.key}`} title="Show the setup's rows"
                            onClick={(e) => { e.stopPropagation(); void openSample(it.key); }}>
                      <CircleNotch size={13} className="npx-spin" aria-hidden /> Setting up {it.setup?.done ?? 0}/{it.setup?.total ?? it.rows.length}</button>
                  ) : <span className="npx-tag" data-tone="green">You have it</span>}
                </>
              ) : (
                <GatedButton permission="project:create" className="npx-btn" data-kind={on ? "primary" : undefined} data-size="s"
                             data-testid={`smp-setup-${it.key}`} disabled={!!busy || helloWorld.busy}
                             title={it.kind === "app" ? "Creates Hello World and starts building it" : "See what it creates, then set it up"}
                             onClick={(e) => {
                               e.stopPropagation(); setSelected(it.key);
                               if (it.kind === "app") helloWorld.run(); else { setError(null); setView("confirm"); }
                             }}>
                  {on ? <Play size={12} weight="fill" aria-hidden /> : <CaretRight size={12} aria-hidden />}
                  {it.kind === "app" && helloWorld.busy ? "Starting…" : "Set up"}
                </GatedButton>
              )}
            </div>
          </div>
        );
      })}
      {(list.soon ?? []).map((it) => {
        const I = ICONS[it.icon] || Flask;
        return (
          <div key={it.key} className="smp-card" role="option" aria-selected={false} aria-disabled="true" data-soon
               data-testid={`smp-card-${it.key}`} title={`${it.title} · coming soon`}>
            <div className="smp-row">
              <span className="smp-ico" aria-hidden><I size={16} weight="duotone" /></span>
              <span className="npx-spacer" />
              <span className="npx-tag" data-tone="grey" data-testid={`smp-soon-${it.key}`}><Hourglass size={12} aria-hidden /> Coming soon</span>
            </div>
            <b className="smp-nm">{it.title}</b>
            <p className="smp-ln">{it.line}</p>
            {soon?.keys.includes(it.key) ? (
              <div className="smp-acts">
                <GatedButton permission="project:create" className="npx-btn" data-size="s" data-testid={`smp-soon-preset-${it.key}`}
                             disabled={!!busy} title="Until its one-click sample ships: a knowledge-graph project, opened on its Documents, where its sample loads"
                             onClick={(e) => { e.stopPropagation(); soon.open(it.key); }}>
                  <Graph size={12} aria-hidden /> Start from the preset</GatedButton>
              </div>
            ) : null}
          </div>
        );
      })}
    </div>
  );

  const confirmRows = item ? (
    <div className="smp-adds" data-testid="smp-confirm-rows">
      {item.rows.map((r) => {
        const RI = ROW_ICONS[r.key] || Circle;
        const approvers = r.key === "approvers";
        return (
          <div key={r.key} className="smp-add" data-state={approvers ? "warn" : "ok"} data-testid={`smp-confirm-${r.key}`}>
            <span className="smp-hico" aria-hidden><RI size={14} /></span>
            <span className="smp-k">{r.label}</span>
            <span className="smp-v" title={r.detail}>{r.key === "gateway" && gateway.mode === "connect"
              ? `Your gateway${gateway.base_url ? ` at ${gateway.base_url}` : ""} · BOSS checks it answers`
              : r.key === "gateway" && gateway.mode === "none" ? "None for now · Try it waits until a gateway exists"
              : r.key === "approvers" && seats === "keep" ? "Seats left as they are · name approvers in Identity › Approval seats" : r.detail}</span>
            {r.key === "gateway" && heldBy ? (
              <span className="npx-tag" data-tone="amber" data-testid="smp-confirm-gateway-held" title={heldBy}>
                {connectPlan && !connectPlan.ok ? "Refused" : "Not checked"}</span>
            ) : (
              <span className="npx-tag" data-tone={approvers ? "amber" : "blue"}>{approvers ? "Production needs a 2nd" : "New"}</span>
            )}
          </div>
        );
      })}
    </div>
  ) : null;

  /** Check the person's gateway the way the setup will (folder, host, reload allowlist), then
   *  hand it on; a plan that is not ok stays in the form with what to change. */
  const checkConnect = async (onSubmit: (g: GatewayChoice) => void) => {
    if (!item) return;
    const g: GatewayChoice = { mode: "connect", base_url: gateway.base_url, reload_path: gateway.reload_path || undefined,
                               health_path: gateway.health_path || undefined, directory: gateway.directory || undefined,
                               host_id: gateway.host_id || undefined };
    setError(null); setConnectError(null);
    try {
      const got = await samplesApi.connectOptions(item.key, sampleProjectId, g);
      setConnectPlan(got.plan ?? null);
      if (got.plan && !got.plan.ok) return;
      onSubmit(g);
    } catch (e) {
      // Said IN the form, next to the button pressed: never only at the foot of the sheet.
      if (e instanceof IdentityError && e.status === 403) setConnectDenied(sampleWords(e));
      else setConnectError(sampleWords(e));
    }
  };

  const connectForm = (onSubmit: (g: GatewayChoice) => void, testid: string, submitLabel: string) => {
    const off = !!connectDenied;
    const missing = connectMissing(gateway);
    const goTitle = connectDenied ?? missing ?? "BOSS checks the folder, the host and the reload URL first; at setup it checks the health path answers";
    return (
    <div className="smp-connect" data-testid={testid} data-denied={off || undefined}>
      {connectDenied ? (
        <p className="smp-connect-note smp-amber-t" role="status" data-testid={`${testid}-denied`}>
          <LockSimple size={13} aria-hidden /> {connectDenied}</p>
      ) : null}
      <label title="Your gateway's address, as BOSS's machine reaches it"><span>Base URL</span>
        <input className="input" data-testid={`${testid}-base`} disabled={off} placeholder="https://192.0.2.40" value={gateway.base_url ?? ""}
               onChange={(e) => { setConnectPlan(null); setGateway((g) => ({ ...g, base_url: e.target.value })); }} /></label>
      <label title="Called after each deploy; leave empty if your gateway reloads by itself"><span>Reload path</span>
        <input className="input" data-testid={`${testid}-reload`} disabled={off} placeholder="/-/reload" value={gateway.reload_path ?? ""}
               onChange={(e) => { setConnectPlan(null); setGateway((g) => ({ ...g, reload_path: e.target.value })); }} /></label>
      <label title="Checked after each deploy; must answer 200"><span>Health path</span>
        <input className="input" data-testid={`${testid}-health`} disabled={off} placeholder="/readyz" value={gateway.health_path ?? ""}
               onChange={(e) => { setConnectPlan(null); setGateway((g) => ({ ...g, health_path: e.target.value })); }} /></label>
      <label title="Where your gateway reads its tenant files; BOSS writes them here. On this machine, a folder the install mounted for config targets (BOSS_CONFIG_TARGET_DIRS)"><span>Tenant folder</span>
        <input className="input" data-testid={`${testid}-dir`} disabled={off} list={`${testid}-dirs`} placeholder="/srv/gateway/tenants" value={gateway.directory ?? ""}
               onChange={(e) => { setConnectPlan(null); setGateway((g) => ({ ...g, directory: e.target.value })); }} />
        <datalist id={`${testid}-dirs`}>{(connectChoices?.folders ?? []).map((f) => <option key={f} value={`${f}/`} />)}</datalist></label>
      <label title="The machine that folder is on: this one, or a verified host in Infra › Fleet"><span>On</span>
        <select className="input" data-testid={`${testid}-host`} disabled={off} value={gateway.host_id ?? ""}
                onChange={(e) => { setConnectPlan(null); setGateway((g) => ({ ...g, host_id: e.target.value || undefined })); }}>
          <option value="">This machine</option>
          {(connectChoices?.hosts ?? []).map((h) => <option key={h.id} value={h.id}>{hostLabel(h, " · ")}</option>)}
        </select></label>
      {connectPlan && !connectPlan.ok ? (
        <div className="smp-connect-plan smp-amber-t" role="alert" data-testid={`${testid}-plan`}>
          {connectPlan.problems.map((p) => <p key={p}><Warning size={12} aria-hidden /> {p}</p>)}
          {!connectPlan.reload.ok && connectPlan.reload.line ? (
            <p><Warning size={12} aria-hidden /> {connectPlan.reload.words} <code data-testid={`${testid}-line`}>{connectPlan.reload.line}</code></p>
          ) : null}
        </div>
      ) : null}
      {connectError ? (
        <p className="smp-connect-note smp-amber-t" role="alert" data-testid={`${testid}-error`}><Warning size={12} aria-hidden /> {connectError}</p>
      ) : null}
      {!off && missing ? <p className="smp-connect-note smp-meta" data-testid={`${testid}-missing`}><Info size={12} aria-hidden /> {missing}</p> : null}
      {/* The wrapper carries the tooltip too: a disabled button shows none in some browsers. */}
      <span className="smp-connect-go" title={goTitle}>
        <button type="button" className="npx-btn" data-kind="primary" data-size="s" data-testid={`${testid}-go`}
                disabled={off || !!missing || !!busy} title={goTitle} onClick={() => void checkConnect(onSubmit)}>
          <LinkSimple size={13} aria-hidden /> {submitLabel}</button>
      </span>
    </div>
    );
  };

  const confirm = item ? (
    <div className="smp-two" data-testid="smp-confirm" data-kind={item.kind}>
      <div className="smp-col">
        <span className="smp-lbl">BOSS creates</span>
        {confirmRows}
      </div>
      <div className="smp-col">
        <span className="smp-lbl">Settings</span>
        <div className="smp-chips">
          {item.kind === "gateway" ? (
            <>
              <span className="smp-cchip" title="Where staging and production deploy">
                <span className="smp-ck">Gateway</span>
                <button type="button" className="npx-chip" aria-pressed={gateway.mode === "standin"} data-testid="smp-gw-standin"
                        title="A stand-in Northgate gateway on this host, on ports BOSS picks"
                        onClick={() => { setGateway({ mode: "standin" }); setConnectOpen(false); }}><Globe size={12} aria-hidden /> Stand-in (bundled)</button>
                <button type="button" className="npx-chip" aria-pressed={gateway.mode === "connect"} data-testid="smp-gw-connect"
                        data-denied={connectDenied ? true : undefined}
                        title={connectDenied ?? "Your gateway: a base URL, reload and health paths; BOSS checks it answers"}
                        onClick={() => { setGateway((g) => ({ ...g, mode: "connect" })); setConnectOpen(true); }}><LinkSimple size={12} aria-hidden /> Connect yours</button>
              </span>
              {gateway.mode === "connect" && connectOpen ? connectForm((g) => { setGateway(g); setConnectOpen(false); }, "smp-gw-form", "Use this gateway") : null}
              <span className="smp-cchip" title="The repo is committed on this machine; push to GitHub later, from the project">
                <span className="smp-ck">Code</span><b><Laptop size={12} aria-hidden /> This machine</b></span>
              <span className="smp-cchip" data-testid="smp-chip-approver"
                    title="Org-wide: you become the organization's CEO and CAO approver where a seat is vacant. Seats someone holds are kept.">
                <span className="smp-ck">Approver (org-wide)</span>
                <button type="button" className="npx-chip" aria-pressed={seats === "me"} data-testid="smp-approver-me"
                        title="You take the organization's CEO and CAO seats where one is vacant"
                        onClick={() => setSeats("me")}><User size={12} aria-hidden /> You</button>
                <button type="button" className="npx-chip" aria-pressed={seats === "keep"} data-testid="smp-approver-keep"
                        title="Leave every approval seat as it is; name approvers later in Identity › Approval seats"
                        onClick={() => setSeats("keep")}><LockSimple size={12} aria-hidden /> Leave as is</button></span>
              <a className="smp-cchip smp-amber" href={nameOneHref(null)} data-testid="smp-name-one-confirm"
                 title="Optional now · production waits for a person who did not start the run">
                <span className="smp-ck">2nd approver</span><b>Not named</b><UserPlus size={12} aria-hidden /></a>
            </>
          ) : (
            <span className="smp-cchip" title="Synthetic: no real people or accounts">
              <span className="smp-ck">Data</span><b><Database size={12} aria-hidden /> Sample (synthetic)</b></span>
          )}
        </div>
        <div className="smp-ro"><Info size={14} aria-hidden />
          <span>{item.kind === "gateway" ? "Partner files ship with the sample. You try them on the next screen."
            : "One button: the project, the Knowledge Graph sample, its connectors and workflows."}</span></div>
        <div className="smp-ro" data-testid="smp-confirm-stepup"><Fingerprint size={14} aria-hidden />
          <span>Creating a project asks you to confirm it's you first (passkey or second factor).</span></div>
      </div>
    </div>
  ) : null;

  const prog = job ? progressOf(job) : null;
  const failedRows = job?.rows.filter((r) => r.state === "failed").length ?? 0;
  const progress = job && item ? (
    <div className="smp-progress" data-testid="smp-progress" data-state={job.state}>
      <div className="smp-row smp-wrap">
        <span className="smp-hl">{failedRows ? "Setup needs one choice" : job.state === "running" ? `Setting up ${job.project_name || item.project_name}` : `${job.project_name || item.project_name}`}</span>
        <span className="npx-spacer" />
        <span className="smp-meta" data-testid="smp-count">{prog!.words}</span>
      </div>
      <div className="smp-bar" aria-hidden data-failed={failedRows || undefined}><i style={{ width: `${prog!.percent}%` }} /></div>
      <div className="smp-adds">
        {job.rows.map((r) => {
          const RI = r.state === "running" ? CircleNotch : (ROW_ICONS[r.key] || Circle);
          return (
            <div key={r.key} className="smp-add" data-state={r.state} data-testid={`smp-row-${r.key}`}>
              <span className="smp-hico" aria-hidden><RI size={14} className={r.state === "running" ? "npx-spin" : undefined} /></span>
              <span className="smp-k">{r.label}</span>
              <span className="smp-v" title={r.detail} data-testid={`smp-row-line-${r.key}`}>{r.error || r.line || r.detail}</span>
              {r.needs?.length ? (
                <span className="smp-meta smp-amber-t" data-testid={`smp-row-needs-${r.key}`}
                      title="Only an Owner may turn these on (skill:manage and agent_ability:assign)">
                  <UserPlus size={12} aria-hidden /> An Owner turns on: {r.needs.join(", ")}</span>
              ) : null}
              <span className="smp-st">
                {r.state === "done" ? <span className="npx-tag" data-tone="green"><Check size={11} aria-hidden /> Done</span>
                  : r.state === "running" ? <span className="npx-tag" data-tone="blue"><CircleNotch size={11} className="npx-spin" aria-hidden /> Running</span>
                  : r.state === "failed" ? <span className="npx-tag smp-red"><XCircle size={11} aria-hidden /> Failed</span>
                  : r.state === "owner" ? <span className="npx-tag" data-tone="amber" title={r.line}>Owner sets this</span>
                  : r.state === "skipped" ? <span className="npx-tag" data-tone="grey">Skipped</span>
                  : <span className="npx-tag" data-tone="grey">Waiting</span>}
              </span>
              {fixesOf(r).length ? (
                <div className="smp-fix" data-testid={`smp-fixes-${r.key}`}>
                  {fixesOf(r).map((f) => {
                    const FI = f.choice === "port" ? ArrowClockwise : f.choice === "standin" ? Play : f.choice === "connect" ? LinkSimple : f.choice === "skip" ? ArrowRight : ArrowClockwise;
                    return (
                      <button key={f.choice} type="button" className="npx-btn" data-size="s" data-kind={f.choice === "port" || f.choice === "standin" || (f.choice === "retry" && !r.fixes.some((x) => x.choice === "port")) ? "primary" : f.choice === "skip" ? "ghost" : undefined}
                              data-testid={`smp-fix-${r.key}-${f.choice}`} title={f.hint || f.label} disabled={!!busy}
                              onClick={() => (f.choice === "connect" ? setConnectOpen((o) => !o) : void fix(r, f))}>
                        <FI size={13} aria-hidden /> {f.label}</button>
                    );
                  })}
                  {connectOpen && r.fixes.some((f) => f.choice === "connect")
                    ? connectForm((g) => void fix(r, { choice: "connect", label: "Connect your gateway" }, g), "smp-fix-form", "Check and connect") : null}
                </div>
              ) : null}
            </div>
          );
        })}
      </div>
      {job.state !== "running" && job.state !== "done" && job.project_id ? (
        <p className="smp-meta" data-testid="smp-partial">
          The other rows are done.{" "}
          <button type="button" className="npx-flink" data-testid="smp-to-done" title="See what you can try now"
                  onClick={() => void showDone(item.key)}><ArrowRight size={12} aria-hidden /> Continue to Try it</button>
        </p>
      ) : null}
    </div>
  ) : null;

  const approvals = tried?.approvals;
  const files = tried?.files ?? [];
  const done = item ? (
    <div className="smp-done" data-testid="smp-done">
      <div className="smp-done-h">
        <span className="smp-big" aria-hidden><Check size={20} weight="bold" /></span>
        <div>
          <div className="smp-hl" data-testid="smp-done-title">{(tried?.project_name || job?.project_name || item.project_name)} is ready</div>
          <p className="smp-sub2">{item.kind === "gateway" ? "Repo, workflow, agents, staging + production on the gateway."
            : "The Knowledge Graph sample, its connectors and workflows. Try it from the project's Documents."}</p>
        </div>
      </div>
      {item.kind === "gateway" ? (
        <>
          <span className="smp-lbl">Try it</span>
          <div className="smp-tries">
            {files.filter((f) => !f.more).map((f) => (
              <div key={f.key} className="smp-try" data-testid={`smp-try-${f.key}`}>
                <div className="smp-nm">{f.key === "partner-bad" ? <FileText size={15} aria-hidden /> : <CheckSquare size={15} aria-hidden />} {f.title}</div>
                <p className="smp-ln">{f.line}</p>
                <div className="smp-row smp-wrap"><span className="smp-lbl">Expect</span><Flow steps={f.expect} testid={`smp-expect-${f.key}`} /></div>
                <GatedButton permission="workflow_run:start" className="npx-primary" data-testid={`smp-try-go-${f.key}`}
                             disabled={!tried?.ready || !!busy} title={tried?.ready ? `Starts Onboard a config file with this file attached` : tried?.reason}
                             onClick={() => void tryIt(f)}>
                  {busy === f.key ? <CircleNotch size={15} className="npx-spin" aria-hidden /> : <Play size={14} weight="fill" aria-hidden />} {f.label}</GatedButton>
              </div>
            ))}
          </div>
          {!tried?.ready && tried?.reason ? (
            <p className="smp-meta" data-testid="smp-try-why"><Warning size={12} aria-hidden /> {tried.reason}{" "}
              <button type="button" className="npx-flink" data-testid="smp-try-fix" title="The setup's rows, with the gateway's fixes"
                      disabled={!!busy} onClick={() => void showSetup(item.key)}><Globe size={12} aria-hidden /> Set up the gateway</button></p>
          ) : null}
          {refusal ? <StartRefusal refusal={refusal} projectId={tried?.project_id} onDismiss={() => setRefusal(null)} /> : null}
          {ownerNeedsOf(job).length ? (
            <div className="smp-warnline" data-testid="smp-done-owner-needs">
              <UserPlus size={15} aria-hidden />
              <span><b>An Owner turns on the rest.</b> {ownerNeedsOf(job).join(", ")}: only an Owner may (skill:manage and agent_ability:assign).</span>
            </div>
          ) : null}
          {approvals?.needs_second ? (
            <div className="smp-warnline" data-testid="smp-second-approver">
              <UserPlus size={15} aria-hidden />
              <span className="smp-tx"><b>Production needs {approvals.needed > 1 ? `${approvals.needed} more approvers` : "a second approver"}.</b> {approvals.words}</span>
              <a className="npx-btn" data-size="s" href={nameOneHref(approvals)} data-testid="smp-name-one" title="Identity › Approval seats · cao">
                <UserPlus size={13} aria-hidden /> Name one</a>
            </div>
          ) : null}
          <div className="smp-links">
            <a className="npx-btn" data-size="s" href={tried ? projectHref(tried.project_id, item) : "#"} data-testid="smp-open-project"
               onClick={(e) => { e.preventDefault(); if (tried) go(projectHref(tried.project_id, item)); }} title="The project's page">
              <ArrowUpRight size={13} aria-hidden /> Open project</a>
            <a className="npx-btn" data-kind="ghost" data-size="s" data-testid="smp-open-workflow" title="Onboard a config file in Workflows"
               href={tried ? leave(consoleHref({ area: "delivery_workflows", project_id: tried.project_id })) : "#"}>
              <TreeStructure size={13} aria-hidden /> Workflow</a>
            <a className="npx-btn" data-kind="ghost" data-size="s" data-testid="smp-open-gateway" title="Staging and production targets in Infra"
               href={tried ? leave(consoleHref({ area: "infra", project_id: tried.project_id })) : "#"}>
              <Globe size={13} aria-hidden /> Gateway</a>
            <span className="smp-more-wrap">
              <button type="button" className="npx-btn" data-kind="ghost" data-size="s" data-testid="smp-more" aria-expanded={more}
                      title="More: the unsafe file (a finding only a person may close)" onClick={() => setMore((m) => !m)}>
                <DotsThree size={14} aria-hidden /> More</button>
              {more ? (
                <div className="smp-menu" role="menu" data-testid="smp-more-menu">
                  {files.filter((f) => f.more).map((f) => (
                    <GatedButton key={f.key} permission="workflow_run:start" role="menuitem" className="npx-btn" data-kind="ghost" data-size="s"
                                 data-testid={`smp-try-go-${f.key}`} disabled={!tried?.ready || !!busy} title={tried?.ready ? f.line : tried?.reason}
                                 onClick={() => { setMore(false); void tryIt(f); }}>
                      <Warning size={13} aria-hidden /> {f.label}</GatedButton>
                  ))}
                </div>
              ) : null}
            </span>
          </div>
        </>
      ) : (
        <div className="smp-links">
          <button type="button" className="npx-primary" data-testid="smp-open-project" title="The project's Documents, where you try the sample"
                  onClick={() => go(projectHref((tried?.project_id || job?.project_id)!, item))} disabled={!(tried?.project_id || job?.project_id)}>
            <ArrowUpRight size={14} aria-hidden /> Open project</button>
        </div>
      )}
    </div>
  ) : null;

  const exists = item?.existing ? (
    <div className="smp-done" data-testid="smp-exists">
      <div className="smp-done-h">
        <span className="smp-big smp-big-acc" aria-hidden><FolderOpen size={20} /></span>
        <div>
          <div className="smp-hl">You already have this sample</div>
          <p className="smp-sub2">{item.existing.name} · {item.existing.runs} run{item.existing.runs === 1 ? "" : "s"}</p>
        </div>
      </div>
      {item.kind === "gateway" ? (
        <div className="smp-ro" data-testid="smp-reset-note"><Info size={14} aria-hidden />
          <span>Reset puts the repo and the stand-in gateway's files back as shipped. Runs, targets, workflow and agents stay.</span></div>
      ) : null}
      {item.kind === "gateway" ? (
        <p className="smp-meta" data-testid="smp-exists-links">
          <button type="button" className="npx-flink" data-testid="smp-exists-try" title="The partner's files, one press each"
                  disabled={!!busy} onClick={() => void showDone(item.key)}><Play size={12} aria-hidden /> Try it</button>{" · "}
          <button type="button" className="npx-flink" data-testid="smp-exists-setup" title="What was set up, row by row, with any fix"
                  disabled={!!busy} onClick={() => void showSetup(item.key)}><ListChecks size={12} aria-hidden /> See setup</button>
        </p>
      ) : null}
      {resetAsk ? <p className="smp-meta smp-amber-t" data-testid="smp-reset-ask">Press Reset again to put it back as shipped.</p> : null}
      {note ? <p className="smp-meta" data-testid="smp-note">{note}</p> : null}
    </div>
  ) : null;

  const foot = (
    <div className="npx-foot">
      {view === "gallery" ? (
        <>
          <span className="npx-faint">Samples stay on this machine · reset any time</span>
          <span className="npx-spacer" />
          {item && !item.existing ? (
            <GatedButton permission="project:create" className="npx-primary" data-testid="smp-primary" disabled={!!busy || helloWorld.busy}
                         title={item.kind === "app" ? "Creates Hello World and starts building it (↵)" : "See what it creates (↵)"}
                         onClick={() => { if (item.kind === "app") helloWorld.run(); else setView("confirm"); }}>
              <Play size={14} weight="fill" aria-hidden />{item.kind === "app" && helloWorld.busy ? "Starting…" : `Set up ${item.title}`}<span className="npx-kbd2" aria-hidden>↵</span>
            </GatedButton>
          ) : item?.existing ? (
            <button type="button" className="npx-primary" data-testid="smp-primary" title={`Open ${item.existing.name} (↵)`}
                    onClick={() => (item.kind === "app" ? go(projectHref(item.existing!.project_id, item)) : void openSample(item.key))}>
              <ArrowUpRight size={14} aria-hidden /> Open {item.title}</button>
          ) : null}
        </>
      ) : view === "confirm" && item ? (
        <>
          <span className="npx-faint">About {item.minutes} min · nothing leaves this machine</span>
          <span className="npx-spacer" />
          <button type="button" className="npx-btn" data-kind="ghost" data-testid="smp-back" title="Back to the samples" onClick={() => setView("gallery")}>
            <ArrowLeft size={13} aria-hidden /> Back</button>
          <GatedButton permission="project:create" className="npx-primary" data-testid="smp-setup-go" disabled={!!busy || !!heldBy}
                       title={heldBy ?? "Creates everything listed · asks you to confirm it's you first (⌘↵)"} onClick={() => void setUp()}>
            {busy === "setup" ? <CircleNotch size={15} className="npx-spin" aria-hidden /> : <Play size={14} weight="fill" aria-hidden />} {busy === "setup" ? "Starting…" : "Set up sample"}<span className="npx-kbd2" aria-hidden>⌘↵</span>
          </GatedButton>
        </>
      ) : view === "progress" ? (
        <>
          <span className="npx-faint">Runs on the server · come back any time</span>
          <span className="npx-spacer" />
          <button type="button" className="npx-btn" data-testid="smp-keep-working" title="Close; the setup carries on" onClick={onClose}>
            <ArrowSquareOut size={13} aria-hidden /> Keep working</button>
        </>
      ) : view === "exists" && item ? (
        <>
          <span className="npx-spacer" />
          {item.kind === "gateway" ? (
            <>
              <GatedButton permission="project:create" className="npx-btn" data-kind={resetAsk ? "primary" : undefined} data-testid="smp-reset"
                           disabled={!!busy} title="Asks once · puts back the repo and the stand-in gateway's files"
                           onClick={() => void reset()}>
                {busy === "reset" ? <CircleNotch size={13} className="npx-spin" aria-hidden /> : <ArrowCounterClockwise size={13} aria-hidden />} {resetAsk ? "Reset now" : "Reset to start"}</GatedButton>
              <button type="button" className="npx-btn" data-testid="smp-to-try" title="Try it with the partner's files"
                      onClick={() => void showDone(item.key)}><Play size={13} aria-hidden /> Try it</button>
            </>
          ) : null}
          <button type="button" className="npx-primary" data-testid="smp-open" title={`Open ${item.existing?.name ?? ""}`}
                  onClick={() => go(projectHref(item.existing!.project_id, item))}><ArrowUpRight size={14} aria-hidden /> Open</button>
        </>
      ) : (
        <>
          <span className="npx-spacer" />
          <button type="button" className="npx-btn" data-testid="smp-finish" title="Close" onClick={onClose}><CheckCircle size={13} aria-hidden /> Done</button>
        </>
      )}
    </div>
  );

  const sheet = (
    <div className="bx-np-backdrop npx-backdrop" data-testid="smp-backdrop"
         onPointerDown={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <div className="npx-sheet smp-sheet" role="dialog" aria-modal="true" aria-labelledby={titleId} data-testid="sample-gallery" data-view={view}>
        <div className="npx-head">
          {view === "gallery"
            ? (onBack ? <button type="button" className="npx-back" data-testid="smp-back-add" title="Back to Add a project" aria-label="Back to Add a project" onClick={onBack}><ArrowArcLeft size={15} aria-hidden /></button>
              : <span className="npx-hico" aria-hidden><Flask size={17} weight="duotone" /></span>)
            : <button type="button" className="npx-back" data-testid="smp-to-gallery" title="All samples" aria-label="All samples" disabled={!!busy} onClick={() => { setView("gallery"); setError(null); }}><ArrowLeft size={15} weight="bold" aria-hidden /></button>}
          {view !== "gallery" ? <span className="smp-ico" aria-hidden><Icon size={15} weight="duotone" /></span> : null}
          <h2 id={titleId}>{title}</h2>
          {view === "gallery" ? <span className="npx-tag" data-tone="grey">{items.length} samples · Community</span> : null}
          <span className="npx-spacer" />
          <button type="button" className="npx-x" aria-label="Close" title="Close (Esc)" data-testid="smp-close" disabled={!!busy && busy !== "setup"} onClick={onClose}><X size={16} weight="bold" aria-hidden /></button>
        </div>
        <div className="npx-body smp-body">
          {view === "gallery" ? gallery : null}
          {view === "gallery" && item?.kind === "app" ? (
            <SampleNeeds refusal={helloWorld.refusal} accepted={helloWorld.accepted} onAccept={helloWorld.accept} testid="smp-hello-readiness" />
          ) : null}
          {view === "confirm" ? confirm : null}
          {view === "progress" ? progress : null}
          {view === "done" ? done : null}
          {view === "exists" ? exists : null}
          {error || (view === "gallery" && helloWorld.error) ? <p className="bx-np-error" role="alert" data-testid="smp-error">{error || helloWorld.error}</p> : null}
        </div>
        {foot}
      </div>
    </div>
  );
  return typeof document === "undefined" ? sheet : createPortal(sheet, document.body);
}

/** A data sample's project, opened on its Knowledge › Documents (where its Try it lives). */
function knowledgeHref(projectId: string, homeId: string): string {
  const p = new URLSearchParams(typeof window === "undefined" ? "" : window.location.search);
  for (const k of ["new_project", "sample", "task", "run", "build", "kg_node", "kg_scan", "kg_sub"]) p.delete(k);
  if (projectId === homeId) p.delete("project_id"); else p.set("project_id", projectId);
  p.set("area", "knowledge");
  p.set("kg_tab", "documents");
  return `/?${p.toString()}`;
}

/** The gallery's list, read once per sheet: null while loading, `false` when it can't be read
 *  (the sheet then keeps its one-press Hello world). */
export function useSampleList(projectId?: string): SampleList | null | false {
  const [list, setList] = useState<SampleList | null | false>(null);
  useEffect(() => {
    const ctl = new AbortController();
    samplesApi.list(ctl.signal, projectId).then((l) => setList(l && Array.isArray(l.items) ? l : false))
      .catch(() => { if (!ctl.signal.aborted) setList(false); });
    return () => ctl.abort();
  }, [projectId]);
  return list;
}
