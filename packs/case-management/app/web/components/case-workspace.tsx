"use client";
/**
 * The case workspace (SPEC J1 steps 5–8): header with the clocks, the evidence panels, the AI
 * narrative with clickable citations, and the decision flow. Below 1024 px the panels collapse
 * into tabs (SPEC §11); above, they sit side by side and the tab list hides.
 */
import { useEffect, useState } from "react";

import type { CaseDetail, Citation } from "../lib/api/types";
import { errorText, useApp, useLoad } from "../lib/app-context";
import { daysLeft, fmtMoney, fmtRemaining, label } from "../lib/format";
import { ApprovalPanel, DecisionDialog } from "./decision";
import { GraphPanel, NarrativePanel, NotesPanel, ProfilePanel, ScreeningPanel, TransactionsPanel, srcId } from "./panels";
import { BandBadge, Failed, Loading, Time } from "./ui";

type Tab = "profile" | "txns" | "graph" | "screening" | "notes" | "narrative" | "decision";

const TABS: { id: Tab; label: string }[] = [
  { id: "narrative", label: "Narrative" },
  { id: "txns", label: "Transactions" },
  { id: "profile", label: "Profile" },
  { id: "graph", label: "Network" },
  { id: "screening", label: "Screening" },
  { id: "notes", label: "Notes & files" },
  { id: "decision", label: "Decision" },
];

const CITE_TAB: Record<Citation["source_type"], Tab> = {
  txn: "txns", kyc: "profile", edge: "graph", hit: "screening", note: "notes", attachment: "notes", precedent: "narrative",
};

export function CaseWorkspace({ caseId }: { caseId: string }) {
  const { api } = useApp();
  const load = useLoad(() => api.getCase(caseId), caseId);
  if (load.status === "loading") return <Loading what="the case" />;
  if (load.status === "error") return <Failed message={load.message} onRetry={load.reload} />;
  return <Workspace c={load.data} onChange={load.set} reload={load.reload} />;
}

function Workspace({ c, onChange, reload }: { c: CaseDetail; onChange: (c: CaseDetail) => void; reload: () => void }) {
  const { api, me, now } = useApp();
  const [tab, setTab] = useState<Tab>("narrative");
  const [focus, setFocus] = useState<string | null>(null);
  const [proposing, setProposing] = useState(false);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  useEffect(() => {
    if (!focus) return;
    const el = document.getElementById(focus);
    if (el) { el.classList.add("cm-cited"); el.focus(); el.scrollIntoView?.({ block: "center" }); }
    setFocus(null);
  }, [focus, tab]);

  const onCite = (cite: Citation) => {
    const t = CITE_TAB[cite.source_type];
    setTab(t);
    const id = cite.source_type === "precedent" ? null : srcId(cite.source_type, cite.source_id);
    if (id) setFocus(id);
  };

  const isOwner = c.owner_id === me.user_id;
  const canPropose = me.roles.includes("investigator") && c.state === "investigating";
  const openDecision = c.decisions.find((d) => d.final_state === "proposed");

  async function move(action: "start" | "escalate") {
    setMsg(null);
    try { onChange(await api.transitionCase(c.case_id, action)); setMsg({ kind: "ok", text: `Case ${action === "start" ? "started" : "escalated"}` }); }
    catch (e) { setMsg({ kind: "err", text: errorText(e) }); }
  }

  const panel = (id: Tab, title: string, body: React.ReactNode) => (
    <section key={id} id={`panel-${id}`} role="tabpanel" aria-labelledby={`tab-${id}`} data-active={tab === id}
      className={`cm-panel cm-panel-${id}`}>
      <h2 className="cm-panel-title">{title}</h2>
      {body}
    </section>
  );

  const sarLeft = c.sar_deadline ? daysLeft(c.sar_deadline.due_at, now()) : null;

  return (
    <article className="cm-page cm-workspace" aria-labelledby="case-title">
      <header className="cm-case-head">
        <div>
          <h1 id="case-title"><span className="cm-mono">{c.case_id}</span> <span className="cm-sub">{c.customer.display_name}</span></h1>
          <div className="cm-row cm-wrap">
            <span className="cm-badge cm-state">{label(c.state)}</span>
            <span className="cm-badge" title="Priority">{c.priority}</span>
            <BandBadge band={c.risk_band} />
            <span title="Exposure used for the approval limits">{fmtMoney(c.exposure_amount, c.currency)}</span>
            <span className="cm-sub">{c.owner_display}</span>
            {c.legal_hold && <span className="cm-badge cm-band-high" title="Blocks retention purge">Legal hold</span>}
          </div>
        </div>
        <dl className="cm-clocks">
          <div className={Date.parse(c.sla.due_at) <= now() ? "cm-clock cm-clock-red" : "cm-clock"}>
            <dt title={c.sla.label}>Case SLA</dt>
            <dd><Time iso={c.sla.due_at} /> · {Date.parse(c.sla.due_at) <= now() ? "overdue" : fmtRemaining(c.sla.due_at, now())}</dd>
          </div>
          {c.sar_deadline && sarLeft !== null && (
            <div className={sarLeft <= 5 ? "cm-clock cm-clock-red" : "cm-clock"}>
              <dt title="Regulatory filing deadline, from the decision to escalate">SAR deadline</dt>
              <dd>{sarLeft >= 0 ? `${sarLeft} day${sarLeft === 1 ? "" : "s"} left` : `${-sarLeft} days over`}</dd>
            </div>
          )}
        </dl>
        <div className="cm-case-actions">
          {(c.state === "open" || c.state === "escalated") && (isOwner || me.roles.includes("mlro")) && (
            <button type="button" className="cm-btn" onClick={() => move("start")}>Start</button>
          )}
          {c.state === "investigating" && me.roles.includes("investigator") && (
            <button type="button" className="cm-btn" onClick={() => move("escalate")} title="Send to the MLRO queue">Escalate</button>
          )}
          {canPropose && <button type="button" className="cm-btn cm-btn-primary" onClick={() => setProposing(true)}>Propose decision</button>}
          {c.sar_deadline && <a className="cm-btn" href={`/cases/${c.case_id}/sar`}>SAR</a>}
          <a className="cm-btn cm-btn-ghost" href={`/cases/${c.case_id}/evidence`}>Evidence</a>
        </div>
      </header>

      <div aria-live="polite" className="cm-flash-slot">
        {msg && <p className={msg.kind === "ok" ? "cm-flash" : "cm-flash cm-flash-err"} role={msg.kind === "err" ? "alert" : undefined}>{msg.text}</p>}
      </div>

      <div role="tablist" aria-label="Case panels" className="cm-tabs">
        {TABS.map((t) => (
          <button key={t.id} id={`tab-${t.id}`} role="tab" type="button" aria-selected={tab === t.id}
            aria-controls={`panel-${t.id}`} tabIndex={tab === t.id ? 0 : -1}
            onClick={() => setTab(t.id)}
            onKeyDown={(e) => {
              const i = TABS.findIndex((x) => x.id === tab);
              if (e.key === "ArrowRight") setTab(TABS[(i + 1) % TABS.length].id);
              if (e.key === "ArrowLeft") setTab(TABS[(i - 1 + TABS.length) % TABS.length].id);
            }}>{t.label}</button>
        ))}
      </div>

      <div className="cm-panels">
        {panel("narrative", "Narrative", (
          <NarrativePanel c={c} onCite={onCite} onChange={(n) => onChange({ ...c, narrative: n })} />
        ))}
        {panel("txns", "Transactions", <TransactionsPanel c={c} />)}
        {panel("profile", "Profile", <ProfilePanel c={c} onChange={onChange} />)}
        {panel("graph", "Linked entities", <GraphPanel c={c} />)}
        {panel("screening", "Screening", <ScreeningPanel c={c} onChange={onChange} />)}
        {panel("notes", "Notes & files", <NotesPanel c={c} onChange={onChange} />)}
        {panel("decision", "Decision", (
          <div>
            {openDecision
              ? <ApprovalPanel c={c} decision={openDecision} onDone={() => reload()} />
              : <p className="cm-sub">{c.decisions.length ? "No open proposal." : "Nothing proposed yet."}</p>}
            {c.decisions.filter((d) => d.final_state !== "proposed").map((d) => (
              <p key={d.decision_id} className="cm-sub">{d.decision_id}: {label(d.proposed_outcome)} by {d.maker_display}, {d.final_state}</p>
            ))}
          </div>
        ))}
      </div>

      {proposing && (
        <DecisionDialog c={c} onClose={() => setProposing(false)} onDone={() => { setProposing(false); setTab("decision"); reload(); }} />
      )}
    </article>
  );
}
