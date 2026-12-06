"use client";

/**
 * THE ACCEPTANCE AGENT'S REPORT, CARD SECTION AND RUN-PAGE FLOW (AA-I, BOSSAPP-1224; wireframes
 * W1 and W2, approved 2026-12-01).
 *
 *   VerdictBanner   "Not accepted · 6 met · 4 partial · 9 missing · 2 need a person", the commit
 *                   it ran at, what it was judged against, and what changed since the last check.
 *   CheckFlow       Contract → Ran it → Verdict → Tickets → Follow-up, as a diagram.
 *   MustHaveTable   missing first, every line with its proof; an E-id opens the command it names.
 *   ExecRecord      one command as BOSS recorded it (exit, duration, output), never the model's prose.
 *   OpenGaps        the ledger rows of this build, whoever found them, with their tickets.
 *   AcceptanceReport   the W1 top block of the run report (the existing report follows it).
 *   RunAcceptanceStrip the same verdict and flow on the run page, one press from the report.
 *   AcceptanceCardSection  the W2 section of a decision card.
 *
 * NEVER "PASSED" WHILE ITEMS ARE OPEN: the words come from the engine's banner (`accepted`), which
 * refuses it (acceptance/report.verdict_banner, invariant I4).
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowRight, ArrowSquareOut, ArrowsClockwise, Check, Clock, CurrencyDollar, FileText, GitPullRequest, Info,
  ListBullets, PaperPlaneTilt, ShieldCheck, Terminal, Ticket, User, Warning, X, type Icon,
} from "@phosphor-icons/react";

import { GatedButton } from "../components/gated";
import { changeHref } from "../lib/repo-links";
import {
  ACC_PATHS, ITEM_TIP, ITEM_TONE, ITEM_WORD, SEV_TIP, SEV_TONE, cardAcceptanceOf, cardLine, durationWords, findingStatusWords,
  FINDING_TONE, costWords, parseCheck, parseCommand, parseRunAcceptance, prNumber, sha7, shortId, verdictTone, verdictWord,
  type AccCheck, type AccCommand, type AccItem, type Banner, type CardAcceptance, type Finding, type FlowNode, type ItemStatus,
  type RunAcceptance, type Ticket as TicketT,
} from "../lib/acceptance";
import { projectHref } from "../lib/project-experience";
import { obsWrite } from "./observability/obs-write";
import { linkTo } from "./agents/live-util";
import "./projects/px.css";
import "./acceptance.css";

// ── small parts ─────────────────────────────────────────────────────────────────────────────

const STATUS_ICON: Record<ItemStatus, Icon> = { missing: X, partial: Info, unjudged: Clock, human: User, met: Check };

export function StatusPill({ status }: { status: ItemStatus }) {
  const I = STATUS_ICON[status];
  return (
    <span className="acc-st" data-tone={ITEM_TONE[status]} title={ITEM_TIP[status]} data-testid={`acc-status-${status}`}>
      <I size={11} weight="bold" aria-hidden />{ITEM_WORD[status]}
    </span>
  );
}

export function TicketChip({ ticket, fallback }: { ticket: TicketT | null; fallback?: string }) {
  if (!ticket) return fallback ? <span className="acc-key" title="Tracked in the findings ledger">{fallback}</span> : <span className="acc-faint">—</span>;
  const body = <><Ticket size={11} weight="bold" aria-hidden />{ticket.key}</>;
  const tip = `${ticket.provider ? `${ticket.provider} ticket` : "Ticket"} ${ticket.key}${ticket.state ? ` · ${ticket.state}` : ""}`;
  return ticket.url
    ? <a className="acc-tk" href={ticket.url} target="_blank" rel="noreferrer noopener" title={`${tip} (opens the tracker)`}>{body}</a>
    : <span className="acc-tk" title={tip}>{body}</span>;
}

export function SeverityTag({ severity }: { severity: Finding["severity"] }) {
  return <span className="acc-sev" data-tone={SEV_TONE[severity]} title={SEV_TIP[severity]}>{severity}</span>;
}

/** The verdict pill: "Not accepted" / "Accepted" / "Not checked". */
export function VerdictPill({ banner, testid }: { banner: Pick<Banner, "accepted" | "verdict">; testid?: string }) {
  const tone = verdictTone(banner);
  const I = banner.accepted ? Check : banner.verdict === "not_run" || banner.verdict === "no_contract" ? Warning : X;
  return (
    <span className="acc-verdict" data-tone={tone} data-testid={testid ?? "acc-verdict-pill"}
          title={banner.accepted ? "Every must-have met with verified proof, and no open blocker or major finding"
            : "Not accepted while a must-have or a blocker or major finding is still open"}>
      <I size={11} weight="bold" aria-hidden />{verdictWord(banner)}
    </span>
  );
}

/** "6 met · 4 partial · 9 missing · 2 need a person", as pills. */
export function CountPills({ counts }: { counts: Banner["counts"] }) {
  const pills: [ItemStatus, number, string][] = [
    ["met", counts.met, "met"], ["partial", counts.partial, "partial"], ["missing", counts.missing, "missing"],
    ["unjudged", counts.unjudged, "not judged"], ["human", counts.human, counts.human === 1 ? "needs a person" : "need a person"],
  ];
  return (
    <span className="acc-pills" data-testid="acc-counts">
      {pills.filter(([, n]) => n > 0).map(([st, n, w]) => {
        const I = STATUS_ICON[st];
        return <span key={st} className="acc-st" data-tone={ITEM_TONE[st]} title={ITEM_TIP[st]}><I size={11} weight="bold" aria-hidden />{n} {w}</span>;
      })}
    </span>
  );
}

/** The evidence line with its E-ids as presses and its `code` as code. */
function EvidenceText({ text, onRef, openRef }: { text: string; onRef?: (id: string) => void; openRef?: string }) {
  if (!text) return <span className="acc-faint">—</span>;
  const parts = text.split(/(`[^`]+`|\bE\d{1,3}\b)/g).filter(Boolean);
  return (
    <span className="acc-ev">
      {parts.map((p, i) => {
        if (/^E\d{1,3}$/.test(p) && onRef) {
          return (
            <button key={i} type="button" className="acc-eref" aria-expanded={openRef === p} data-testid={`acc-eref-${p}`}
                    title={`Show command ${p} as BOSS recorded it: exit code, time, output`} onClick={() => onRef(p)}>{p}</button>
          );
        }
        if (p.startsWith("`") && p.endsWith("`")) return <code key={i}>{p.slice(1, -1)}</code>;
        return <React.Fragment key={i}>{p}</React.Fragment>;
      })}
    </span>
  );
}

// ── the verdict banner ──────────────────────────────────────────────────────────────────────

export function VerdictBanner({ check }: { check: AccCheck }) {
  const b = check.banner;
  const tone = verdictTone(b);
  const I = b.accepted ? Check : b.verdict === "not_run" || b.verdict === "no_contract" ? Warning : X;
  const sources = check.contract?.sources ?? [];
  const regressed = check.diff.regressed.length;
  const newly = check.diff.newly_met.length;
  return (
    <section className="acc-banner" data-tone={tone} aria-label="Acceptance verdict" data-testid="acc-banner">
      <span className="acc-banner-ico" aria-hidden><I size={24} weight="bold" /></span>
      <div className="acc-banner-main">
        <h3 className="acc-banner-title" data-testid="acc-verdict">{verdictWord(b)}</h3>
        <CountPills counts={b.counts} />
        <p className="acc-line" style={{ margin: 0 }} data-testid="acc-ran-line">
          <span>{check.mode === "static" ? "Read it" : check.mode === "environment" ? "Checked the live environment" : "Ran it"}{check.head_sha ? " at" : ""}</span>
          {check.head_sha ? <code title={check.head_sha}>{sha7(check.head_sha)}</code> : null}
          {sources.length ? <span>against</span> : null}
          {sources.map((src, i) => (
            <React.Fragment key={`${src.kind}-${src.ref}-${i}`}>
              {i ? <span>+</span> : null}
              {src.kind === "ticket" && src.ref
                ? <TicketChip ticket={{ provider: "", key: src.ref, url: src.url, state: "" }} />
                : <span title={src.kind}>{src.ref || src.kind.toUpperCase()}</span>}
            </React.Fragment>
          ))}
          {check.contract ? <span>· contract v{check.contract.version}, {check.contract.items_count} items</span> : null}
          {newly ? <span className="acc-st" data-tone="green" title={check.diff.newly_met.join(", ")}><ArrowsClockwise size={11} weight="bold" aria-hidden />+{newly} met since last check</span> : null}
          {regressed ? <span className="acc-st" data-tone="red" title={`Met before, not now: ${check.diff.regressed.join(", ")}`}><Warning size={11} weight="bold" aria-hidden />{regressed} regressed</span> : null}
        </p>
      </div>
      <div className="acc-banner-facts">
        {check.duration_ms ? <span title="How long the check took"><Clock size={13} aria-hidden />{durationWords(check.duration_ms)}</span> : null}
        {costWords(check.cost_usd) ? <span title="What the check cost (model + sandbox)" data-testid="acc-cost"><CurrencyDollar size={13} aria-hidden />{costWords(check.cost_usd).replace("$", "")}</span> : null}
        <span title={`${check.agent.name}, the ${check.agent.role.replaceAll("_", " ")}`}><ShieldCheck size={13} aria-hidden />{check.agent.name}</span>
      </div>
    </section>
  );
}

// ── the flow ────────────────────────────────────────────────────────────────────────────────

const FLOW_ICON: Record<string, Icon> = { contract: FileText, ran: Terminal, verdict: ShieldCheck, tickets: Ticket, followup: ArrowsClockwise };

/** Contract → Ran it → Verdict → Tickets → Follow-up: who did what, as a picture. */
export function CheckFlow({ flow, testid = "acc-flow", onRan }: { flow: FlowNode[]; testid?: string; onRan?: () => void }) {
  if (!flow.length) return null;
  return (
    <ol className="acc-flow" aria-label="How the check went" data-testid={testid}>
      {flow.map((f) => {
        const I = f.key === "verdict" ? (f.state === "bad" ? X : f.state === "done" ? Check : ShieldCheck) : FLOW_ICON[f.key] ?? Info;
        return (
          <li key={f.key} className="acc-flow-n" data-key={f.key} data-state={f.state} data-testid={`${testid}-${f.key}`}>
            <span className="acc-flow-ico" aria-hidden><I size={15} weight="bold" /></span>
            <span className="acc-flow-l">{f.label}</span>
            {f.key === "followup" && f.run_id ? (
              <a className="acc-flow-d" href={linkTo({ area: "code_tasks", run: f.run_id })} title={`Open the follow-up build ${f.run_id}`}>{f.detail}</a>
            ) : f.key === "ran" && onRan ? (
              <button type="button" className="acc-flow-open acc-flow-d" onClick={onRan} title="Every command the check ran, with its exit code">{f.detail}</button>
            ) : <span className="acc-flow-d">{f.detail}</span>}
          </li>
        );
      })}
    </ol>
  );
}

// ── the exec record ─────────────────────────────────────────────────────────────────────────

function commandHead(c: AccCommand): string {
  const bits = [c.kind === "http" ? `HTTP ${c.status ?? "—"}` : `exit ${c.exit ?? "—"}`];
  if (c.duration_ms) bits.push(c.duration_ms < 1000 ? `${c.duration_ms} ms` : `${(c.duration_ms / 1000).toFixed(1)} s`);
  if (c.replay) bits.push("replayed");
  if (c.timed_out) bits.push("timed out");
  if (c.refused) bits.push(`refused: ${c.refused}`);
  return bits.join(" · ");
}

/** One command, as BOSS recorded it in the sandbox (the authority evidence is verified against). */
export function ExecRecord({ checkId, commandId, summary, onClose }: {
  checkId: string; commandId: string; summary?: AccCommand; onClose: () => void;
}) {
  const [cmd, setCmd] = useState<AccCommand | null>(null);
  const [failed, setFailed] = useState("");
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    let alive = true;
    setCmd(null); setFailed("");
    (async () => {
      try {
        const r = await fetch(ACC_PATHS.check(checkId, commandId), { cache: "no-store" });
        const body = await r.json() as Record<string, unknown>;
        if (!alive) return;
        const one = body.command ? parseCommand(body.command)
          : (parseCheck(body.check)?.commands ?? []).find((c) => c.id === commandId) ?? null;
        if (one) setCmd(one); else setFailed(r.ok ? "BOSS has no record of this command." : `BOSS answered ${r.status}.`);
      } catch { if (alive) setFailed("The record could not be read."); }
    })();
    return () => { alive = false; };
  }, [checkId, commandId]);
  useEffect(() => { ref.current?.scrollIntoView?.({ block: "nearest" }); }, [commandId]);
  const c = cmd ?? summary ?? null;
  const out = [cmd?.stdout ?? "", cmd?.stderr ? `[stderr]\n${cmd.stderr}` : ""].filter(Boolean).join("\n");
  return (
    <div className="acc-exec" ref={ref} role="region" aria-label={`Command ${commandId}`} data-testid="acc-exec">
      <div className="acc-exec-h">
        <Terminal size={14} aria-hidden />
        <b>{commandId}{c ? ` ${c.kind === "http" ? `${c.method || "GET"} ${c.url}` : c.cmd}` : ""}</b>
        {c ? <span>{commandHead(c)}</span> : null}
        <span className="acc-end">
          <button type="button" className="px-icon-btn" onClick={onClose} aria-label="Close the command" title="Close" data-testid="acc-exec-close">
            <X size={14} weight="bold" />
          </button>
        </span>
      </div>
      {failed ? <p className="acc-said" data-tone="red">{failed}</p> : (
        <pre data-testid="acc-exec-out">{c && c.kind !== "http" ? `$ ${c.cmd}\n` : ""}{cmd ? (out || "(no output)") : "Reading the record…"}</pre>
      )}
    </div>
  );
}

/** Every command of the check, in order: what "Ran it · 17 commands" means. */
function CommandList({ commands, onOpen }: { commands: AccCommand[]; onOpen: (id: string) => void }) {
  return (
    <div className="acc-exec" data-testid="acc-commands">
      <div className="acc-exec-h"><Terminal size={14} aria-hidden /><b>Commands</b><span>{commands.length} recorded</span></div>
      <ul className="acc-exec-list">
        {commands.map((c) => (
          <li key={c.id}>
            <button type="button" className="acc-eref" onClick={() => onOpen(c.id)} title={`Show ${c.id}'s output`}>{c.id}</button>
            <code title={c.kind === "http" ? `${c.method} ${c.url}` : c.cmd}>{c.kind === "http" ? `${c.method || "GET"} ${c.url}` : c.cmd}</code>
            <span className="acc-faint">{commandHead(c)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

// ── must-haves ──────────────────────────────────────────────────────────────────────────────

/** Rows shown before "Show all": every open item, then up to two met ones. */
export function visibleItems(items: AccItem[], all: boolean): AccItem[] {
  if (all || items.length <= 10) return items;
  const open = items.filter((i) => i.status !== "met");
  return [...open, ...items.filter((i) => i.status === "met").slice(0, 2)];
}

export function MustHaveTable({ check, compact = false, limit, onMore, testid = "acc-musthaves", showCommands = 0 }: {
  check: Pick<AccCheck, "id" | "items" | "commands">; compact?: boolean; limit?: number; onMore?: () => void; testid?: string;
  /** Bumped by "Ran it · N commands" on the flow: opens the command list. */
  showCommands?: number;
}) {
  const [all, setAll] = useState(false);
  const [openRef, setOpenRef] = useState("");
  const [listOpen, setListOpen] = useState(false);
  useEffect(() => { if (showCommands) setListOpen(true); }, [showCommands]);
  const known = useMemo(() => new Set(check.commands.map((c) => c.id)), [check.commands]);
  const rows = limit ? check.items.slice(0, limit) : visibleItems(check.items, all);
  const hidden = check.items.length - rows.length;
  const onRef = compact ? undefined : (id: string) => setOpenRef((cur) => (cur === id ? "" : id));
  return (
    <div data-testid={testid}>
      <table className="acc-mh">
        <thead>
          <tr><th scope="col">#</th><th scope="col">Must-have</th><th scope="col">Status</th>{compact ? null : <th scope="col">Evidence</th>}<th scope="col">Ticket</th></tr>
        </thead>
        <tbody>
          {rows.map((i) => (
            <tr key={i.id} data-status={i.status} data-testid={`${testid}-row`}>
              <td>{i.id}</td>
              <td data-col="text">{i.text}{i.flaky ? <span className="acc-faint" title="Passed once and failed once: counted partial"> (flaky)</span> : null}</td>
              <td data-col="status"><StatusPill status={i.status} />{i.replayed ? <span className="acc-faint" title="Proved again by replaying the last check's command, no model asked"> replayed</span> : null}</td>
              {compact ? null : (
                <td data-col="evidence">
                  <EvidenceText text={i.evidence} openRef={openRef}
                                onRef={onRef && known.size ? (id) => { if (known.has(id)) onRef(id); } : undefined} />
                </td>
              )}
              <td data-col="ticket"><TicketChip ticket={i.ticket} fallback={i.status === "met" ? "" : i.finding_key} /></td>
            </tr>
          ))}
        </tbody>
      </table>
      {openRef ? (
        <ExecRecord checkId={check.id} commandId={openRef} summary={check.commands.find((c) => c.id === openRef)}
                    onClose={() => setOpenRef("")} />
      ) : null}
      {listOpen && !compact ? <CommandList commands={check.commands} onOpen={(id) => setOpenRef(id)} /> : null}
      {hidden > 0 ? (
        <div className="acc-more">
          <span>+ {hidden} more</span>
          {limit ? (onMore ? <button type="button" className="px-btn" data-kind="ghost" data-size="s" onClick={onMore} data-testid={`${testid}-open-report`}
                                     title="The whole list, with the proof for each line"><ArrowRight size={11} aria-hidden /> open the report</button> : null)
            : <button type="button" className="px-btn" data-kind="ghost" data-size="s" onClick={() => setAll(true)} data-testid={`${testid}-all`}
                      title="Show every must-have, met ones too"><ListBullets size={12} aria-hidden /> Show all {check.items.length}</button>}
        </div>
      ) : all ? (
        <div className="acc-more">
          <button type="button" className="px-btn" data-kind="ghost" data-size="s" onClick={() => setAll(false)} data-testid={`${testid}-fewer`}
                  title="Back to the open items first"><ListBullets size={12} aria-hidden /> Show fewer</button>
        </div>
      ) : null}
      {!compact && check.commands.length ? (
        <div className="acc-more">
          <button type="button" className="px-btn" data-kind="ghost" data-size="s" aria-expanded={listOpen}
                  onClick={() => setListOpen((v) => !v)} data-testid={`${testid}-commands`}
                  title="Every command the check ran, in order, with exit codes">
            <Terminal size={12} aria-hidden /> {listOpen ? "Hide commands" : `All ${check.commands.length} commands`}
          </button>
        </div>
      ) : null}
    </div>
  );
}

// ── open gaps ───────────────────────────────────────────────────────────────────────────────

export function findersWords(f: Finding): string {
  const by = f.finders.map((x) => x.label).join(" + ") || "BOSS";
  return `${by} · seen ${f.seen_count ? `${f.seen_count}×` : "—"}`;
}

/** The open gaps the report lists before "+N more in the ledger": most severe first. */
const GAPS_SHOWN = 8;

export function OpenGaps({ rows, projectId, prUrl }: { rows: Finding[]; projectId: string; prUrl?: string }) {
  return (
    <section className="acc-card" aria-labelledby="acc-gaps-h" data-testid="acc-gaps">
      <div className="acc-card-h">
        <h3 id="acc-gaps-h">Open gaps &amp; tickets</h3><span className="acc-sub">every finding is tracked, whoever found it</span>
        <span className="acc-end">
          <a className="px-btn" data-kind="ghost" data-size="s" href={projectHref(projectId, { tab: "findings", ...(prUrl ? { fpr: prUrl } : {}) })}
             data-testid="acc-gaps-ledger" title="Every finding of this project, with filters, waivers and tickets">
            Findings ledger <ArrowRight size={11} aria-hidden />
          </a>
        </span>
      </div>
      {rows.length ? (
        <ul className="acc-gaps">
          {rows.slice(0, GAPS_SHOWN).map((f) => (
            <li key={f.id} className="acc-gap" data-testid="acc-gap">
              <SeverityTag severity={f.severity} />
              <span className="acc-key">{f.key}</span>
              <span className="acc-gap-t">{f.title}</span>
              <span className="acc-gap-by" title={f.finders.map((x) => x.label).join(", ")}>{findersWords(f)}</span>
              <TicketChip ticket={f.ticket} />
              <span className="acc-st" data-tone={FINDING_TONE[f.status]}>{findingStatusWords(f)}</span>
            </li>
          ))}
        </ul>
      ) : <p className="acc-said" data-tone="green" style={{ margin: 0 }}>No open gaps: nothing waiting on a fix.</p>}
      {rows.length > GAPS_SHOWN ? (
        <p className="acc-more" data-testid="acc-gaps-more">+ {rows.length - GAPS_SHOWN} more open in the findings ledger</p>
      ) : null}
    </section>
  );
}

// ── reading the run's acceptance ────────────────────────────────────────────────────────────

export function useRunAcceptance(runId: string): { data: RunAcceptance | null; refresh: () => void } {
  const [data, setData] = useState<RunAcceptance | null>(null);
  const [tick, setTick] = useState(0);
  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const r = await fetch(ACC_PATHS.run(runId), { cache: "no-store" });
        if (!r.ok) { if (alive) setData(null); return; }
        const parsed = parseRunAcceptance(await r.json());
        if (alive) setData(parsed);
      } catch { /* an acceptance block that breaks the report it sits in is worse than none */ }
    })();
    return () => { alive = false; };
  }, [runId, tick]);
  // A check that is still running is asked again until it lands.
  useEffect(() => {
    if (!data?.pending) return undefined;
    const t = setTimeout(() => setTick((x) => x + 1), 8000);
    return () => clearTimeout(t);
  }, [data]);
  return { data, refresh: useCallback(() => setTick((x) => x + 1), []) };
}

/** "Check again": a new check of the same head (replays first, so unchanged items cost nothing). */
export function RecheckButton({ runId, projectId, pending, onStarted }: {
  runId: string; projectId: string; pending?: boolean; onStarted: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState<{ text: string; tone: "red" | "green" } | null>(null);
  const go = async () => {
    setBusy(true); setSaid(null);
    const r = await obsWrite<Record<string, unknown>>(ACC_PATHS.recheck(runId), {}, { scope: `acc:recheck:${runId}`, label: "Check again" });
    setBusy(false);
    if (!r.ok) { setSaid({ text: r.error || "The check could not start.", tone: "red" }); return; }
    setSaid({ text: r.body?.existing ? "A check is already running." : "Checking again: replays the last commands first.", tone: "green" });
    onStarted();
  };
  return (
    <>
      <GatedButton permission="workflow_run:control" projectId={projectId} className="px-btn" disabled={busy || pending}
                   onClick={() => void go()} data-testid="acc-recheck"
                   title="Check this build again against the same list: unchanged items are proved by replaying their commands, no model asked">
        <ArrowsClockwise size={14} weight="bold" aria-hidden />{pending ? "Checking…" : busy ? "Starting…" : "Check again"}
      </GatedButton>
      {said ? <span className="acc-said" data-tone={said.tone} role="status" data-testid="acc-recheck-said">{said.text}</span> : null}
    </>
  );
}

function PrLink({ url }: { url: string }) {
  if (!url) return null;
  const num = prNumber(url);
  return (
    <a className="px-btn" href={changeHref(url)} data-testid="acc-open-pr" title="The pull request this check judged">
      <GitPullRequest size={14} weight="bold" aria-hidden />Open PR{num ? ` #${num}` : ""}
    </a>
  );
}

/** W1: the top of the run report: verdict, flow, must-haves, open gaps. */
export function AcceptanceReport({ runId, projectId }: { runId: string; projectId: string }) {
  const { data, refresh } = useRunAcceptance(runId);
  const [showCommands, setShowCommands] = useState(0);
  const tableRef = useRef<HTMLElement>(null);
  if (!data?.check) {
    return data?.pending ? (
      <div className="acc" data-testid="acc-report-pending"><p className="acc-said">The acceptance check is running; the verdict appears here when it lands.</p></div>
    ) : null;
  }
  const check = data.check;
  return (
    <div className="acc" data-testid="acc-report">
      <div className="acc-actions">
        <RecheckButton runId={runId} projectId={projectId} pending={!!data.pending} onStarted={refresh} />
        <PrLink url={check.pr_url} />
      </div>
      <VerdictBanner check={check} />
      <CheckFlow flow={data.flow} onRan={check.commands.length ? () => {
        setShowCommands((x) => x + 1);
        tableRef.current?.scrollIntoView?.({ block: "start", behavior: "smooth" });
      } : undefined} />
      <section className="acc-card" aria-labelledby="acc-mh-h" ref={tableRef}>
        <div className="acc-card-h"><h3 id="acc-mh-h">Must-haves</h3><span className="acc-sub">missing first · every line has proof</span></div>
        {check.items.length ? <MustHaveTable check={check} showCommands={showCommands} /> : (
          <p className="acc-said" style={{ margin: 0 }}>{check.why || "This work had no must-haves to check."}</p>
        )}
      </section>
      <OpenGaps rows={data.open_rows} projectId={projectId} prUrl={check.pr_url} />
    </div>
  );
}

/** The run page: the verdict and the flow, one press from the report and the ledger. */
export function RunAcceptanceStrip({ runId, projectId, onOpenReport }: { runId: string; projectId: string; onOpenReport?: () => void }) {
  const { data } = useRunAcceptance(runId);
  if (!data?.check && !data?.pending) return null;
  const check = data.check;
  return (
    <section className="acc acc-strip" aria-label="Acceptance" data-testid="acc-strip">
      <div className="acc-strip-h">
        <ShieldCheck size={16} weight="duotone" aria-hidden />
        <b>Acceptance</b>
        {check ? <VerdictPill banner={check.banner} testid="acc-strip-verdict" /> : <span className="acc-st" data-tone="teal">Checking…</span>}
        {check ? <CountPills counts={check.banner.counts} /> : null}
        {check?.head_sha ? <span className="acc-faint acc-mono" title={check.head_sha}>at {sha7(check.head_sha)}</span> : null}
        <span className="acc-end">
          {onOpenReport ? (
            <button type="button" className="px-btn" data-size="s" onClick={onOpenReport} data-testid="acc-strip-report"
                    title="The run report, verdict first, every must-have with its proof"><FileText size={12} aria-hidden /> Report</button>
          ) : null}
          <a className="px-btn" data-size="s" href={projectHref(projectId, { tab: "findings", ...(check?.pr_url ? { fpr: check.pr_url } : {}) })}
             data-testid="acc-strip-ledger" title="Every finding of this build, deduped, with its ticket"><ListBullets size={12} aria-hidden /> Findings</a>
        </span>
      </div>
      {data.flow.length ? <CheckFlow flow={data.flow} testid="acc-strip-flow" /> : null}
    </section>
  );
}

// ── the decision card (W2) ──────────────────────────────────────────────────────────────────

/** Send back: the open findings go to one follow-up build, and the step checks again when it lands. */
function SendBackButton({ decisionId, projectId, onDone }: { decisionId: string; projectId: string; onDone?: () => void }) {
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState<{ text: string; tone: "red" | "green" } | null>(null);
  const go = async () => {
    setBusy(true); setSaid(null);
    const r = await obsWrite<Record<string, unknown>>(ACC_PATHS.sendBack(decisionId), {}, { scope: `acc:send-back:${decisionId}`, label: "Send back" });
    setBusy(false);
    if (!r.ok) { setSaid({ text: r.error || "It could not be sent back.", tone: "red" }); return; }
    const fu = typeof r.body?.followup_run_id === "string" ? r.body.followup_run_id : "";
    setSaid({ text: `Sent back${fu ? `: follow-up ${shortId(fu)} is fixing the open items` : ""}. The step checks again when it lands.`, tone: "green" });
    onDone?.();
  };
  return (
    <span className="acc-pills">
      <GatedButton permission="decision:approve" projectId={projectId} className="px-btn" data-kind="primary" disabled={busy}
                   onClick={() => void go()} data-testid="acc-send-back"
                   title="Start one follow-up build carrying every open finding (verbatim, with proof); this step checks again when it lands">
        <PaperPlaneTilt size={14} weight="bold" aria-hidden />{busy ? "Sending…" : "Send back"}
      </GatedButton>
      {said ? <span className="acc-said" data-tone={said.tone} role="status" data-testid="acc-send-back-said">{said.text}</span> : null}
    </span>
  );
}

/** W2: one verdict line, the top gaps, the tickets. Send back sits here; Accept and Stop are the card's. */
export function AcceptanceCardSection({ recommendation, decisionId, projectId, open = true, runHref }: {
  recommendation: Record<string, unknown>; decisionId?: string; projectId: string; open?: boolean; runHref?: string;
}) {
  const c: CardAcceptance | null = cardAcceptanceOf(recommendation);
  if (!c) return null;
  const opts = recommendation.decision_options && typeof recommendation.decision_options === "object"
    ? recommendation.decision_options as Record<string, unknown> : null;
  const options = Array.isArray(opts?.options) ? (opts!.options as unknown[]).map(String) : [];
  const line = cardLine(c);
  const tickets = c.openTickets.filter((t) => t.ticket);
  const rounds = typeof recommendation.auto_rounds_done === "number" ? recommendation.auto_rounds_done : 0;
  const profile = typeof recommendation.profile === "string" ? recommendation.profile : "";
  const reportHref = runHref || (c.workflowRunId ? linkTo({ area: "delivery_workflows", wfr: c.workflowRunId }) : "");
  // "A FOLLOW-UP IS QUEUED; THE RUN DID NOT WAIT" only when both are true (video 2: it was said
  // on a production card that was itself the run waiting, with no follow-up anywhere).
  const followUp = c.openTickets.find((t) => t.followupRunId)?.followupRunId
    || (typeof recommendation.followup_run_id === "string" ? recommendation.followup_run_id : "");
  const labelled = !c.accepted && !options.length && c.verdict !== "not_run" && Boolean(followUp)
    && !c.summary.needsAck;
  const asCheck = { id: c.checkId, items: c.items, commands: [] as AccCommand[] };
  return (
    <section className="acc acc-cardsec" aria-label="Acceptance" data-testid="acc-card">
      <div className="acc-cardsec-h">
        <ShieldCheck size={16} weight="duotone" aria-hidden />
        <p data-testid="acc-card-line"><b>{line.lead}</b>{line.rest}</p>
        <VerdictPill banner={c} testid="acc-card-verdict" />
      </div>
      {labelled ? (
        <p className="acc-lean" data-testid="acc-card-lean">
          <span className="acc-st" data-tone="amber"><Warning size={11} weight="bold" aria-hidden />acceptance: not met</span>
          <span className="acc-st" data-tone="idle">draft</span>
          <span>{c.prUrl ? "The PR opened" : "The work went on"}{c.openTickets.length ? `, ${c.openTickets.length} ticket${c.openTickets.length === 1 ? " was" : "s were"} filed` : ""} and a follow-up is queued. Nothing was lost; the run did not wait.</span>
        </p>
      ) : null}
      {c.accepted ? (
        <details>
          <summary data-testid="acc-card-musthaves">Must-haves <span className="acc-faint">{c.counts.met} met</span></summary>
          <MustHaveTable check={asCheck} compact testid="acc-card-table" />
        </details>
      ) : open && c.items.length ? (
        <MustHaveTable check={asCheck} compact limit={5} testid="acc-card-table"
                       onMore={reportHref ? () => { window.location.href = reportHref; } : undefined} />
      ) : null}
      {!c.accepted && (tickets.length || rounds) ? (
        <p className="acc-lean" data-testid="acc-card-tickets">
          <Ticket size={13} aria-hidden />
          <span>{tickets.length ? `${tickets.length} ticket${tickets.length === 1 ? "" : "s"} filed` : "Tracked in the findings ledger"}</span>
          {c.sourceTicket ? <><span>under</span><TicketChip ticket={c.sourceTicket} /></> : null}
          {rounds ? <span>· follow-up already ran {rounds === 1 ? "once" : `${rounds} times`}</span> : null}
          {profile ? <span className="acc-faint">· {profile}</span> : null}
        </p>
      ) : null}
      {decisionId && options.includes("send_back") ? (
        <div className="acc-pills"><SendBackButton decisionId={decisionId} projectId={projectId} />
          {reportHref ? <a className="px-btn" href={reportHref} data-testid="acc-card-report" title="The run report, verdict first">
            <ArrowSquareOut size={13} aria-hidden /> Report</a> : null}
        </div>
      ) : null}
    </section>
  );
}

export type { RunAcceptance };
