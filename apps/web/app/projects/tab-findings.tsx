"use client";

/**
 * FINDINGS: THE LEDGER, NOTHING IS LOST (AA-K, BOSSAPP-1226; wireframe W4, approved 2026-12-01).
 *
 *   Findings                                                           [File 2 open gaps]
 *   Open 11 · In follow-up 6 · Fixed (proven) 23 · Waived 2            (tiles filter the list)
 *   [PR #1 ▾] [Open + in follow-up ▾] [All finders ▾] [≥ minor ▾]        [Search findings]
 *   SEVERITY  #   FINDING                         ITEM   FOUND BY  SEEN  TICKET  STATUS
 *   F-3 · life of a finding: Found → Merged → Filed → Follow-up → Proven fixed
 *                            [Waive with reason] [Open NG-31]
 *
 * Every gap and every reviewer finding of the project, deduped (engine acceptance/ledger.py),
 * with its ticket. A row closes only when a check PROVES it fixed, or when a person waives it with
 * a reason (recorded, audited). Filing a ticket and waiving are the same services the MCP tools
 * call (one agent path).
 */
import { formatDateTime } from "../../lib/datetime";
import React, { useEffect, useMemo, useState } from "react";
import {
  ArrowSquareOut, ArrowsClockwise, CaretDown, CheckCircle, Funnel, GitBranch, MagnifyingGlass, Robot, ShieldCheck, Stack,
  Ticket, User, Warning, WarningCircle, X, type Icon,
} from "@phosphor-icons/react";

import { GatedButton } from "../../components/gated";
import {
  ACC_PATHS, FINDING_TONE, findingStatusWords, parseFindingBody, parseFindingDetail, parseFindingsPage, shortId,
  type Finding, type FindingDetail, type FindingsPage, type LifeStep,
} from "../../lib/acceptance";
import { usePxRead } from "../../lib/project-experience";
import { notifyChanged } from "../changed";
import { linkTo } from "../agents/live-util";
import { obsWrite } from "../observability/obs-write";
import { SeverityTag, TicketChip } from "../acceptance-report";
import { Failed, Loading } from "./kit";
import type { PxCtx } from "./project-page";
import "../acceptance.css";
import { replaceUrl } from "../../lib/url-write";

type Status = "live" | "open" | "in_followup" | "fixed" | "waived" | "merged" | "all";
const STATUS_WORDS: Record<Status, string> = {
  live: "Open + in follow-up", open: "Open", in_followup: "In follow-up", fixed: "Fixed (proven)", waived: "Waived",
  merged: "Merged", all: "Every status",
};
const SEVERITY_WORDS: Record<string, string> = { nit: "Every severity", minor: "≥ minor", major: "≥ major", blocker: "Blockers" };

const TILES: { key: Status; label: string; icon: Icon; tone: string; count: (p: FindingsPage) => number; tip: string }[] = [
  { key: "open", label: "Open", icon: Warning, tone: "red", count: (p) => p.counts.open, tip: "Open: nobody is fixing these yet" },
  { key: "in_followup", label: "In follow-up", icon: ArrowsClockwise, tone: "blue", count: (p) => p.counts.in_followup, tip: "A follow-up build is fixing these now" },
  { key: "fixed", label: "Fixed (proven)", icon: CheckCircle, tone: "green", count: (p) => p.counts.fixed, tip: "Closed only when a later check proved them fixed" },
  { key: "waived", label: "Waived", icon: User, tone: "violet", count: (p) => p.counts.waived, tip: "A person waived these, with a reason on record" },
];

/** The URL's own params for this tab: `fpr` (a pull request), `finding` (the open row). */
function readParam(k: string): string {
  try { return new URLSearchParams(window.location.search).get(k) ?? ""; } catch { return ""; }
}
function writeParam(k: string, v: string): void {
  try {
    const url = new URL(window.location.href);
    if (v) url.searchParams.set(k, v); else url.searchParams.delete(k);
    replaceUrl(url.toString());
  } catch { /* non-browser */ }
}

function FilterSelect({ icon: I, label, value, set, options, testid, tip, isSet }: {
  icon: Icon; label: string; value: string; set: (v: string) => void; options: [string, string][]; testid: string; tip: string; isSet: boolean;
}) {
  return (
    <label className="acc-filter" data-set={isSet || undefined} title={tip}>
      <I size={12} weight="bold" aria-hidden />
      <span className="px-sr">{label}</span>
      <select value={value} onChange={(e) => set(e.target.value)} data-testid={testid} aria-label={label}>
        {options.map(([v, w]) => <option key={v} value={v}>{w}</option>)}
      </select>
      <CaretDown size={10} weight="bold" className="acc-caret" aria-hidden />
    </label>
  );
}

function FindersCell({ f }: { f: Finding }) {
  if (!f.finders.length) return <span className="acc-faint">—</span>;
  return (
    <span className="acc-finders" title={`Found by ${f.finders.map((x) => x.label).join(" + ")}`}>
      {f.finders.map((x) => (
        <span key={x.stage} className="acc-finder" data-stage={x.stage} aria-label={x.label}>
          {x.stage === "acceptance_step" ? <ShieldCheck size={12} weight="bold" aria-hidden /> : x.short}
        </span>
      ))}
    </span>
  );
}

/** The row's words under plain labels: the requirement, what is wrong, who else saw it. */
function FindingWords({ body }: { body: string }) {
  const b = parseFindingBody(body);
  const rows: [string, string][] = [
    ...(b.requirement ? [["Requirement", b.requirement] as [string, string]] : []),
    ...(b.wrong ? [["What is wrong", b.wrong] as [string, string]] : []),
    ...(b.text && !b.requirement ? [["Details", b.text] as [string, string]] : []),
    ...b.also.map((x): [string, string] => [`Also found by ${x.by}`, x.text]),
  ];
  if (!rows.length) return null;
  return (
    <dl className="acc-words" data-testid="acc-finding-body">
      {rows.map(([k, v], i) => (
        <React.Fragment key={i}><dt>{k}</dt><dd>{v}</dd></React.Fragment>
      ))}
    </dl>
  );
}

const LIFE_ICON: Record<string, Icon> = { found: WarningCircle, merged: Stack, filed: Ticket, followup: ArrowsClockwise, fixed: ShieldCheck, waived: User };

function Life({ steps }: { steps: LifeStep[] }) {
  return (
    <ol className="acc-life" aria-label="The life of this finding" data-testid="acc-life">
      {steps.map((st) => {
        const I = LIFE_ICON[st.key] ?? WarningCircle;
        return (
          <li key={st.key} className="acc-flow-n" data-key={st.key} data-state={st.state} data-testid={`acc-life-${st.key}`}
              title={st.at ? formatDateTime(st.at) : undefined}>
            <span className="acc-flow-ico" aria-hidden><I size={15} weight="bold" /></span>
            <span className="acc-flow-l">{st.label}</span>
            <span className="acc-flow-d">{st.detail}</span>
          </li>
        );
      })}
    </ol>
  );
}

/** The selected row: its life, what it says, and what a person can do with it. */
function FindingPanel({ id, projectId, onChanged, onClose }: { id: string; projectId: string; onChanged: () => void; onClose: () => void }) {
  const read = usePxRead<FindingDetail>(ACC_PATHS.finding(id), parseFindingDetail, { everyMs: 30_000 });
  const [waiving, setWaiving] = useState(false);
  const [reason, setReason] = useState("");
  const [to, setTo] = useState<"waived" | "wont_fix">("waived");
  const [busy, setBusy] = useState("");
  const [said, setSaid] = useState<{ text: string; tone: "red" | "green" } | null>(null);
  useEffect(() => { setWaiving(false); setReason(""); setSaid(null); }, [id]);
  const f = read.data?.finding ?? null;
  const live = !!f && (f.status === "open" || f.status === "in_progress");

  const patch = async (status: string, why: string) => {
    setBusy(status); setSaid(null);
    const r = await obsWrite<Record<string, unknown>>(ACC_PATHS.finding(id), { status, reason: why },
      { scope: `acc:finding:${id}`, label: status === "open" ? "Reopen" : "Waive" }, "PATCH");
    setBusy("");
    if (!r.ok) { setSaid({ text: r.error || "BOSS refused it.", tone: "red" }); return; }
    setSaid({ text: status === "open" ? "Reopened: back on the open list." : `${status === "wont_fix" ? "Marked won't fix" : "Waived"}, with your reason on record.`, tone: "green" });
    setWaiving(false); setReason("");
    read.refresh(); onChanged();
  };
  const file = async () => {
    setBusy("file"); setSaid(null);
    const r = await obsWrite<Record<string, unknown>>(ACC_PATHS.file(id), {}, { scope: `acc:file:${id}`, label: "File ticket" });
    setBusy("");
    if (!r.ok) { setSaid({ text: r.error || "The ticket could not be filed.", tone: "red" }); return; }
    const b = r.body ?? {};
    const t = (b.ticket && typeof b.ticket === "object" ? b.ticket : {}) as Record<string, unknown>;
    setSaid({ text: typeof b.said === "string" && b.said ? b.said
      : b.mode === "filed" ? `Filed ${String(t.key ?? "")}.` : b.mode === "already_filed" ? "Already filed." : "No ticket system connected: tracked as a BOSS work item.", tone: "green" });
    read.refresh(); onChanged();
  };

  return (
    <section className="acc-card" aria-labelledby="acc-life-h" data-testid="acc-finding-panel">
      <div className="acc-card-h">
        <h3 id="acc-life-h">{f ? `${f.key} · life of a finding` : "Life of a finding"}</h3>
        <span className="acc-sub">tap any row to see this</span>
        <span className="acc-end">
          <button type="button" className="px-icon-btn" onClick={onClose} aria-label="Close the finding" title="Close" data-testid="acc-finding-close">
            <X size={14} weight="bold" />
          </button>
        </span>
      </div>
      {read.state === "loading" && !f ? <Loading rows={2} label="Reading the finding" /> : null}
      {read.state === "error" && !f ? <Failed what="This finding" error={read.error} onRetry={read.refresh} /> : null}
      {f ? (
        <div className="acc" style={{ gap: 10 }}>
          <p style={{ margin: 0 }} className="acc-line">
            <SeverityTag severity={f.severity} /><b style={{ color: "var(--ink)" }}>{f.title}</b>
            {f.contract_item_id ? <span className="acc-key" title="The contract item this gap is about">{f.contract_item_id}</span> : null}
            {f.path ? <code title="Where">{f.path}{f.line ? `:${f.line}` : ""}</code> : null}
          </p>
          {f.body && f.body !== f.title ? <FindingWords body={f.body} /> : null}
          {read.data?.life.length ? <Life steps={read.data.life} /> : null}
          {f.waive_reason ? <p className="acc-said" data-testid="acc-finding-waived">Waived by {f.waived_by || "a person"}: {f.waive_reason}</p> : null}
          {waiving ? (
            <form className="acc-waive" data-testid="acc-waive-form" onSubmit={(e) => { e.preventDefault(); if (reason.trim()) void patch(to, reason.trim()); }}>
              <div className="px-seg" role="group" aria-label="How it closes">
                <button type="button" aria-pressed={to === "waived"} onClick={() => setTo("waived")} data-testid="acc-waive-kind-waived"
                        title="Accept the risk for now: the row closes with your reason"><User size={13} aria-hidden /> Waive</button>
                <button type="button" aria-pressed={to === "wont_fix"} onClick={() => setTo("wont_fix")} data-testid="acc-waive-kind-wontfix"
                        title="It will never be fixed (not a real problem here): the row closes with your reason"><X size={13} aria-hidden /> Won&apos;t fix</button>
              </div>
              <label htmlFor={`acc-reason-${id}`}>Why (recorded with your name, and on the ticket)</label>
              <textarea id={`acc-reason-${id}`} value={reason} onChange={(e) => setReason(e.target.value)} data-testid="acc-waive-reason"
                        placeholder="e.g. Covered by the gateway's own rate limiter in staging" maxLength={1000} />
              <div className="acc-pills">
                <GatedButton permission="work_item:manage" projectId={projectId} type="submit" className="px-btn" data-kind="primary"
                             disabled={!reason.trim() || !!busy} data-testid="acc-waive-submit"
                             title={reason.trim() ? "Close this finding with your reason" : "Say why first"}>
                  <CheckCircle size={14} weight="bold" aria-hidden />{busy ? "Saving…" : to === "wont_fix" ? "Mark won't fix" : "Waive"}
                </GatedButton>
                <button type="button" className="px-btn" onClick={() => { setWaiving(false); setReason(""); }} data-testid="acc-waive-cancel" title="Keep it open">
                  <X size={14} weight="bold" aria-hidden />Cancel
                </button>
              </div>
            </form>
          ) : null}
          <div className="acc-pills">
            {live && !waiving ? (
              <GatedButton permission="work_item:manage" projectId={projectId} className="px-btn" onClick={() => setWaiving(true)}
                           data-testid="acc-waive" title="Close it without a fix: a person's decision, with a reason on record">
                <User size={14} weight="bold" aria-hidden />Waive with reason
              </GatedButton>
            ) : null}
            {f.status === "waived" || f.status === "wont_fix" ? (
              <GatedButton permission="work_item:manage" projectId={projectId} className="px-btn" disabled={!!busy}
                           onClick={() => void patch("open", "reopened from the findings ledger")} data-testid="acc-reopen"
                           title="Put it back on the open list: the next follow-up carries it">
                <ArrowsClockwise size={14} weight="bold" aria-hidden />{busy === "open" ? "Reopening…" : "Reopen"}
              </GatedButton>
            ) : null}
            {f.ticket?.url ? (
              <a className="px-btn" href={f.ticket.url} target="_blank" rel="noreferrer noopener" data-testid="acc-open-ticket"
                 title={`Open ${f.ticket.key} in the tracker`}><ArrowSquareOut size={14} weight="bold" aria-hidden />Open {f.ticket.key}</a>
            ) : live ? (
              <GatedButton permission="work_tracker:write" projectId={projectId} className="px-btn" disabled={!!busy}
                           onClick={() => void file()} data-testid="acc-file"
                           title="File a ticket for this finding in the project's tracker, PR link at the top">
                <Ticket size={14} weight="bold" aria-hidden />{busy === "file" ? "Filing…" : "File ticket"}
              </GatedButton>
            ) : null}
            {f.followup_run_id ? (
              <a className="px-btn" href={linkTo({ area: "code_tasks", run: f.followup_run_id })} data-testid="acc-open-followup"
                 title={`The follow-up build fixing it: ${f.followup_run_id}`}><Robot size={14} weight="bold" aria-hidden />Follow-up {shortId(f.followup_run_id)}</a>
            ) : null}
          </div>
          {said ? <p className="acc-said" data-tone={said.tone} role="status" style={{ margin: 0 }} data-testid="acc-finding-said">{said.text}</p> : null}
        </div>
      ) : null}
    </section>
  );
}

export function FindingsTab({ ctx }: { ctx: PxCtx }) {
  const projectId = ctx.projectId;
  const [status, setStatus] = useState<Status>("live");
  const [severity, setSeverity] = useState("minor");
  const [pr, setPr] = useState("");
  const [finder, setFinder] = useState("");
  const [q, setQ] = useState("");
  const [qSent, setQSent] = useState("");
  const [selected, setSelected] = useState("");
  const [filing, setFiling] = useState(false);
  const [said, setSaid] = useState<{ text: string; tone: "red" | "green" } | null>(null);
  useEffect(() => { setPr(readParam("fpr")); setSelected(readParam("finding")); }, []);
  useEffect(() => { const t = setTimeout(() => setQSent(q.trim()), 300); return () => clearTimeout(t); }, [q]);

  const path = useMemo(() => ACC_PATHS.findings(projectId, { status, severity, pr, finder, q: qSent }),
    [projectId, status, severity, pr, finder, qSent]);
  const read = usePxRead<FindingsPage>(path, parseFindingsPage, { everyMs: 30_000 });
  const page = read.data;
  const pick = (id: string) => { const next = selected === id ? "" : id; setSelected(next); writeParam("finding", next); };
  const setPrParam = (v: string) => { setPr(v); writeParam("fpr", v); };

  const fileOpen = async () => {
    setFiling(true); setSaid(null);
    const r = await obsWrite<Record<string, unknown>>(ACC_PATHS.fileOpen(projectId), pr ? { pr } : {},
      { scope: `acc:file-open:${projectId}`, label: "File open gaps" });
    setFiling(false);
    if (!r.ok) { setSaid({ text: r.error || "The tickets could not be filed.", tone: "red" }); return; }
    const n = typeof r.body?.filed === "number" ? r.body.filed : 0;
    const said = typeof r.body?.said === "string" ? r.body.said : "";
    setSaid({ text: r.body?.mode === "boss_work_items_only"
      ? "No ticket system is connected: the gaps are tracked as BOSS work items. Connect one in Settings to file them."
      : n ? `${n} ticket${n === 1 ? "" : "s"} filed, PR link at the top of each.`
      : said || "Nothing new was filed: the tracker took no ticket. The gaps stay tracked here.", tone: n ? "green" : "red" });
    read.refresh(); notifyChanged("work");
  };

  const prOptions: [string, string][] = [["", "All PRs"], ...(page?.prs ?? []).map((p): [string, string] => [p.pr_url || p.lineage, p.label])];
  if (pr && !prOptions.some(([v]) => v === pr)) prOptions.push([pr, `PR #${/\/pull\/(\d+)/.exec(pr)?.[1] ?? "?"}`]);
  const finderOptions: [string, string][] = [["", "All finders"], ...(page?.finders ?? []).map((f): [string, string] => [f.stage, f.label])];
  const unfiled = page?.unfiled_gaps ?? 0;

  return (
    <div className="acc" data-testid="px-findings">
      <div className="acc-ledger-h">
        <h2>Findings</h2>
        <span className="acc-sub acc-muted" style={{ fontSize: "var(--fs-meta)" }}>every gap and reviewer finding, deduped, with its ticket</span>
        <span className="acc-end">
          <GatedButton permission="work_tracker:write" projectId={projectId} className="px-btn" data-kind="primary"
                       disabled={filing || !unfiled} onClick={() => void fileOpen()} data-testid="acc-file-open"
                       title={unfiled ? `File a ticket for each of the ${unfiled} open gaps that has none (blockers, majors and contract gaps)` : "Every open gap already has a ticket"}>
            <Ticket size={14} weight="bold" aria-hidden />{filing ? "Filing…" : unfiled ? `File ${unfiled} open gap${unfiled === 1 ? "" : "s"}` : "All gaps filed"}
          </GatedButton>
        </span>
      </div>
      {said ? <p className="acc-said" data-tone={said.tone} role="status" style={{ margin: 0 }} data-testid="acc-file-open-said">{said.text}</p> : null}

      <div className="acc-tiles" role="group" aria-label="Filter by status">
        {TILES.map((t) => (
          <button key={t.key} type="button" className="acc-tile" data-tone={t.tone} aria-pressed={status === t.key}
                  data-testid={`acc-tile-${t.key}`} title={`${t.tip}. Press to list them${status === t.key ? " (press again for every open row)" : ""}.`}
                  onClick={() => setStatus((cur) => (cur === t.key ? "live" : t.key))}>
            <span className="acc-tile-l"><t.icon size={13} weight="bold" aria-hidden />{t.label}</span>
            <span className="acc-tile-n">{page ? t.count(page) : "—"}</span>
          </button>
        ))}
      </div>

      <div className="acc-filters">
        <FilterSelect icon={GitBranch} label="Pull request" value={pr} set={setPrParam} options={prOptions} testid="acc-filter-pr"
                      tip="Only the findings of one pull request (one build and its follow-ups)" isSet={!!pr} />
        <FilterSelect icon={Funnel} label="Status" value={status} set={(v) => setStatus(v as Status)} testid="acc-filter-status"
                      options={(Object.keys(STATUS_WORDS) as Status[]).map((k): [string, string] => [k, STATUS_WORDS[k]])}
                      tip="Which rows: open ones by default; fixed rows closed only when a check proved them" isSet={status !== "all"} />
        <FilterSelect icon={Robot} label="Found by" value={finder} set={setFinder} options={finderOptions} testid="acc-filter-finder"
                      tip="Who found it: the Acceptance Agent, a code reviewer, the in-build check…" isSet={!!finder} />
        <FilterSelect icon={Warning} label="Severity" value={severity} set={setSeverity} testid="acc-filter-severity"
                      options={Object.entries(SEVERITY_WORDS)} tip="The lowest severity listed" isSet={severity !== "nit"} />
        <label className="acc-search" title="Search titles, items and tickets">
          <MagnifyingGlass size={13} aria-hidden />
          <span className="px-sr">Search findings</span>
          <input type="search" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search findings" data-testid="acc-search" />
        </label>
      </div>

      <section className="acc-card" aria-label="Findings" data-testid="acc-ledger">
        {read.state === "loading" && !page ? <Loading rows={4} label="Reading the ledger" />
          : read.state === "error" && !page ? <Failed what="The findings ledger" error={read.error} onRetry={read.refresh} />
          : read.state === "missing" ? <div className="acc-empty"><b>The findings ledger is not on this install yet</b>Upgrade BOSS to see every gap and reviewer finding here.</div>
          : page && !page.items.length ? (
            <div className="acc-empty" data-testid="acc-ledger-empty">
              <b>{status === "live" && !q && !pr && !finder ? "Nothing open" : "No findings match"}</b>
              {status === "live" && !q && !pr && !finder
                ? "Every gap and reviewer finding of this project is fixed, waived or merged. They appear here the moment a check or a reviewer finds one."
                : "Try another filter, or every status."}
            </div>
          ) : page ? (
            <table className="acc-ftable">
              <thead>
                <tr>
                  <th scope="col">Severity</th><th scope="col">#</th><th scope="col">Finding</th><th scope="col">Item</th>
                  <th scope="col">Found by</th><th scope="col">Seen</th><th scope="col">Ticket</th><th scope="col">Status</th>
                </tr>
              </thead>
              <tbody>
                {page.items.map((f) => (
                  <tr key={f.id} tabIndex={0} aria-selected={selected === f.id} data-testid="acc-row" data-key={f.key}
                      onClick={() => pick(f.id)} onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(f.id); } }}>
                    <td data-col="sev"><SeverityTag severity={f.severity} /></td>
                    <td data-col="key"><span className="acc-key">{f.key}</span></td>
                    <td data-col="title">{f.title}</td>
                    <td data-col="item">{f.contract_item_id ? <span className="acc-key">{f.contract_item_id}</span> : null}</td>
                    <td data-col="finders"><FindersCell f={f} /></td>
                    <td data-col="seen"><span className="acc-faint" title={`Seen ${f.seen_count} time${f.seen_count === 1 ? "" : "s"}${f.reopened_count ? `, reopened ${f.reopened_count}×` : ""}`}>{f.seen_count ? `${f.seen_count}×` : "—"}</span></td>
                    <td data-col="ticket" onClick={(e) => e.stopPropagation()}>{f.ticket ? <TicketChip ticket={f.ticket} /> : null}</td>
                    <td data-col="status"><span className="acc-st" data-tone={FINDING_TONE[f.status]}>{findingStatusWords(f)}</span></td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : null}
        {page && page.total > page.items.length ? (
          <p className="acc-more">Showing {page.items.length} of {page.total}. Narrow with a filter or search.</p>
        ) : null}
      </section>

      {selected ? (
        <FindingPanel id={selected} projectId={projectId} onChanged={() => read.refresh()} onClose={() => pick(selected)} />
      ) : null}
    </div>
  );
}
