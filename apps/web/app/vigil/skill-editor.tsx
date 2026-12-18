"use client";

/**
 * HEALTH SKILLS (S5; wireframe screen 8; BUILD.md decision 9): skills of kind `health_model` in
 * the org's Operations project. Three ways in, one way through: whatever the origin (Draft with
 * BOSS, a file, a repository), BOSS normalises it, checks it (schema, no secrets, live data for
 * the last 4 weeks) and parks it as a diff a person approves. Nothing here writes a skill directly.
 *
 *   [Draft with BOSS]  name · services · what healthy means → the skill-author agent writes it
 *   [Paste or upload]  YAML (or markdown with one ```yaml fence) → [Check] → [Propose]
 *   [From a repository] owner/repo/path@ref → proposed
 *   → Proposed: live checks ✓✓✗ · reviewer's note · the diff · answer it in Approvals
 */
import React, { useRef, useState } from "react";
import { ArrowSquareOut, Check, ChatCircleDots, FileArrowUp, GitBranch, ListChecks, PaperPlaneTilt, X } from "@phosphor-icons/react";

import { Sheet } from "../infra/kit";
import {
  pickableSources,
  healthSkillDemoUrl, healthSkillJobUrl, healthSkillUrl, signalSetsUrl, sourcesUrl,
  type HealthSkillModel, type SignalSet, type SkillJob, type SkillProposal, type VigilSource,
} from "../../lib/vigil";
import { Btn, Chip, Pill, useHere, useVigilRead } from "./kit";
import { diffLines } from "./confluence";
import { vgWrite } from "./write";
import { useIdentity } from "../../components/identity/identity-provider";
import { couldNot } from "../../lib/action-result";
import { gettingStartedUrl, opsProject, type GettingStartedView } from "./getting-started";

const V = "/v1/vigil/health-skills";

/** A skill's model as text the editor (and S5's parser) reads: JSON is YAML; BOSS keeps the version. */
export function editableText(model: HealthSkillModel | null | undefined): string {
  if (!model) return "";
  const { skill_key: _k, version: _v, ...rest } = model;
  return JSON.stringify(rest, null, 2);
}

/** Which live data the check reads: a metric source and, optionally, the signal set the skill's SLIs name. */
function LiveData({ source, setSource, signalSet, setSignalSet }: {
  source: string; setSource: (v: string) => void; signalSet: string; setSignalSet: (v: string) => void;
}) {
  const sources = useVigilRead<{ sources: VigilSource[] }>(sourcesUrl(), 300_000);
  const sets = useVigilRead<{ signal_sets: SignalSet[] }>(signalSetsUrl(), 300_000);
  const metric = pickableSources(sources.data?.sources).filter((s) => s.kind !== "grafana");
  return (
    <div className="vg-col" style={{ gap: 6 }}>
      <span className="vg-sub">Check against live data (the last 4 weeks)</span>
      <div className="vg-chips">
        {/* The check always runs: by default against the source of a task that uses the skill, else
            the org's newest metric source (S5 acceptance D-04). Pick one to check another. */}
        <Chip on={!source} onClick={() => setSource("")} testId="vg-skill-src-default">The task's or org's source</Chip>
        {metric.map((s) => <Chip key={s.id} on={source === s.id} onClick={() => setSource(s.id)} testId={`vg-skill-src-${s.id}`}>{s.name}</Chip>)}
      </div>
      {source && (sets.data?.signal_sets ?? []).length ? (
        <div className="vg-chips">
          <Chip on={!signalSet} onClick={() => setSignalSet("")}>Any signals</Chip>
          {(sets.data?.signal_sets ?? []).map((s) => <Chip key={s.id} on={signalSet === s.id} onClick={() => setSignalSet(s.id)}>{s.name}</Chip>)}
        </div>
      ) : null}
    </div>
  );
}

type Live = SkillProposal["live"];
function LiveChecks({ live }: { live: Live }) {
  if (!live) return null;
  if (live.error) return <p className="vg-err" data-testid="vg-skill-live-error">{live.error}</p>;
  return (
    <div className="vg-col" style={{ gap: 4 }} data-testid="vg-skill-live">
      {(live.checks ?? []).map((c, i) => {
        const ok = c.returns_data && c.plausible;
        return (
          <div key={i} className="vg-head" style={{ justifyContent: "space-between", fontSize: 12.5 }}>
            <span><b>{c.sli}</b>{c.signal ? <span className="vg-s"> · {c.signal}</span> : null}{c.note ? <span className="vg-s"> · {c.note}</span> : null}</span>
            <Pill tone={ok ? "ok" : "warn"}>{!c.returns_data ? "no data" : c.plausible ? "plausible" : "target unlikely"}</Pill>
          </div>
        );
      })}
    </div>
  );
}

/** A skill proposal's decision status in words. */
export function proposalState(status: string | undefined): { word: string; tone: "warn" | "ok" | "bad" | "mut"; waiting: boolean } {
  const s = (status ?? "pending").toLowerCase();
  // "In use" only once a person approved it (health-skill approval is always a person's: S5).
  if (["approved", "applied", "answered", "accepted", "resolved"].includes(s)) return { word: "In use", tone: "ok", waiting: false };
  if (["rejected", "declined"].includes(s)) return { word: "Rejected", tone: "bad", waiting: false };
  if (["expired", "cancelled", "superseded"].includes(s)) return { word: s[0].toUpperCase() + s.slice(1), tone: "mut", waiting: false };
  return { word: "Waiting for approval", tone: "warn", waiting: true };
}

/** What came back from proposing: it waits as a change for a person to approve. */
export function ProposalView({ p }: { p: SkillProposal }) {
  const here = useHere();
  const lines = diffLines(p.diff || "");
  // The decision as it is now, polled: the view moves to "In use" when a person approves it.
  const decision = useVigilRead<{ status?: string }>(p.decision_id ? `/v1/decisions/${encodeURIComponent(p.decision_id)}` : null, 5_000);
  const st = proposalState(decision.data?.status ?? p.status);
  // ITS QUEUE IS THE OPERATIONS PROJECT'S (re-test after #549: "Answer in Approvals" opened the
  // current project's queue, where it is not). The link names that project and the decision.
  const start = useVigilRead<GettingStartedView>(gettingStartedUrl(), 600_000);
  const opsId = opsProject(start.data)?.project_id ?? null;
  const me = useIdentity().me?.principal_id ?? "";
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [answered, setAnswered] = useState<string | null>(null);
  const [refused, setRefused] = useState<string | null>(null);
  // Approve or reject HERE, with the same rule as Approvals: the API takes a person's answer only
  // (a health skill is approved by a person, whatever the autonomy policy) and asks for a fresh
  // second factor when its policy wants one (obsWrite asks for it in words).
  const answer = async (verdict: "approve" | "reject") => {
    if (!p.decision_id) return;
    setBusy(verdict);
    setRefused(null);
    const got = await vgWrite(`/v1/decisions/${encodeURIComponent(p.decision_id)}/${verdict}`,
      { actor: me, note: verdict === "approve" ? "Approved from Health models." : "Rejected from Health models." },
      verdict === "approve" ? "Approve the health skill" : "Reject the health skill", "POST",
      { done: verdict === "approve" ? "Approved: the skill is in use" : "Rejected: nothing changes", ownError: true });
    setBusy(null);
    if (got.ok) { setAnswered(verdict); decision.refresh(); }
    else setRefused(couldNot(verdict === "approve" ? "approve the health skill" : "reject the health skill", got.error,
                             "Open it in Approvals to see who may answer it."));
  };
  const approvalsHref = here({ area: "approvals", view: null, project_id: opsId, decision: p.decision_id || null,
                               decision_filter: "needs_action" });
  return (
    <div className="vg-col" data-testid="vg-skill-proposal">
      <div className="vg-head">
        <Pill tone={st.tone} testId="vg-skill-proposal-status">{st.word}</Pill><span className="vg-sub">{p.skill_key} · from {p.origin}</span>
        <span className="vg-spacer" />
        {st.waiting && !answered ? (
          <span className="vg-acts">
            <Btn icon={X} busy={busy === "reject"} disabled={busy !== null || !p.decision_id} testId="vg-skill-reject"
                 title="Nothing changes; the skill stays as it was" onClick={() => answer("reject")}>Reject</Btn>
            <Btn icon={Check} primary busy={busy === "approve"} disabled={busy !== null || !p.decision_id} testId="vg-skill-approve"
                 title="The skill goes into use; tasks that attach it read this version" onClick={() => answer("approve")}>Approve</Btn>
            <a className="button secondary vg-sm" href={approvalsHref} data-testid="vg-skill-to-approvals"
               title="The Operations project's Approvals, at this decision">
              <ArrowSquareOut size={15} aria-hidden />In Approvals</a>
          </span>
        ) : null}
      </div>
      {(p.warnings ?? []).map((w) => <p key={w} className="vg-err" role="status" data-testid="vg-skill-proposal-warning">{w}</p>)}
      {refused ? <p className="vg-err" role="alert" data-testid="vg-skill-answer-refused">{refused}</p> : null}
      {p.review ? <p className="vg-note"><b>{p.review.by ?? "Reviewer"}:</b> {p.review.note}</p> : null}
      <LiveChecks live={p.live} />
      {p.document ? (
        <>
          <span className="vg-sub">The health skill as proposed</span>
          <pre className="vg-code vg-diff" data-testid="vg-skill-proposal-doc">{p.document}</pre>
        </>
      ) : null}
      {lines.length ? (
        <details data-testid="vg-skill-proposal-raw">
          <summary className="vg-sub">The change as BOSS stores it</summary>
          <pre className="vg-code vg-diff" style={{ whiteSpace: "pre-wrap" }}>{lines.map((l, i) => <span key={i} className={`vg-d-${l.kind}`}>{l.text || " "}{"\n"}</span>)}</pre>
        </details>
      ) : null}
    </div>
  );
}

/** A job the skill-author agent runs on the worker: polled until it is proposed or failed (N-2). */
export function JobView({ job, onProposal }: { job: SkillJob; onProposal: (p: SkillProposal) => void }) {
  const polled = useVigilRead<{ job: SkillJob }>(job.job_id ? healthSkillJobUrl(job.job_id) : null, 4_000);
  const now = polled.data?.job ?? job;
  React.useEffect(() => { if (now.status === "proposed" && now.proposal) onProposal(now.proposal); }, [now.status, now.proposal, onProposal]);
  const cost = now.cost && (now.cost.tokens || now.cost.usd)
    ? ` · ${(now.cost.tokens ?? 0).toLocaleString("en-US")} tokens, $${Number(now.cost.usd ?? 0).toFixed(2)}` : "";
  if (now.status === "failed") {
    return (
      <div className="vg-col" data-testid="vg-skill-job-failed">
        <p className="vg-err" role="status">{now.error ?? "The skill could not be proposed."}{cost}</p>
        {now.problems && now.problems.length > 1 ? (
          <ul className="vg-note" data-testid="vg-skill-job-problems">
            {now.problems.slice(0, 8).map((p) => <li key={p}>{p}</li>)}
          </ul>
        ) : null}
      </div>
    );
  }
  return (
    <p className="vg-note" data-testid="vg-skill-job-running">
      BOSS's skill-author agent is working on it{now.agent_run_status ? ` (${now.agent_run_status})` : ""}. It may take a few
      minutes; the proposal appears here, and in Approvals, when it is ready.{job.job_id ? ` Agent run ${job.job_id}.` : ""}</p>
  );
}

/** Paste, upload or edit a skill's text: Check (writes nothing), then Propose (a diff to approve). */
export function SkillEditor({ skillKey, onClose, onProposed }: { skillKey: string | null; onClose: () => void; onProposed: () => void }) {
  const one = useVigilRead<{ skill: HealthSkillModel }>(skillKey ? healthSkillUrl(skillKey) : null, 600_000);
  const demo = useVigilRead<{ text: string }>(skillKey ? null : healthSkillDemoUrl(), 600_000);
  const [text, setText] = useState<string | null>(null);
  const [source, setSource] = useState("");
  const [signalSet, setSignalSet] = useState("");
  const [busy, setBusy] = useState<"check" | "propose" | null>(null);
  const [check, setCheck] = useState<{ ok: boolean; problems: string[]; live: Live } | null>(null);
  const [proposal, setProposal] = useState<SkillProposal | null>(null);
  const [job, setJob] = useState<SkillJob | null>(null);
  const file = useRef<HTMLInputElement>(null);
  const value = text ?? (skillKey ? editableText(one.data?.skill) : "");
  const edit = (v: string) => { setText(v); setCheck(null); };
  const body = { text: value, source_id: source, signal_set_id: signalSet };
  const runCheck = async () => {
    setBusy("check");
    const got = await vgWrite<{ ok: boolean; problems: string[]; live: Live }>(`${V}/validate`, body, "Check the skill", "POST", { quiet: true });
    setBusy(null);
    if (got.ok && got.body) setCheck(got.body);
  };
  const propose = async () => {
    setBusy("propose");
    const got = await vgWrite<{ proposal: SkillProposal | null; job: SkillJob }>(`${V}/import`, body, "Propose the skill", "POST",
                                                            { done: "Started: BOSS checks it, then it waits in Approvals" });
    setBusy(null);
    if (got.ok && got.body) { if (got.body.proposal) setProposal(got.body.proposal); else setJob(got.body.job); onProposed(); }
  };
  return (
    <Sheet title={skillKey ? `Edit ${skillKey}` : "A health skill from a file"} testId="vg-skill-editor" onClose={onClose} wide>
      {proposal ? <ProposalView p={proposal} /> : job ? <JobView job={job} onProposal={setProposal} /> : (
        <div className="vg-col">
          <p className="vg-note">YAML, or markdown holding one <code>```yaml</code> block. Hosts are named by vault reference, never by a password: a skill holding a credential is refused.</p>
          <div className="vg-acts">
            <Btn icon={FileArrowUp} testId="vg-skill-upload" onClick={() => file.current?.click()}>Upload a file</Btn>
            <input ref={file} type="file" accept=".yaml,.yml,.md,.json,text/*" hidden data-testid="vg-skill-file"
                   onChange={async (e) => { const f = e.target.files?.[0]; if (f) edit(await f.text()); e.target.value = ""; }} />
            {!skillKey && demo.data?.text ? (
              <Btn icon={ListChecks} testId="vg-skill-example" onClick={() => edit(demo.data!.text)}
                   title="The demo fleet's skill: every field filled in">Start from the example</Btn>
            ) : null}
          </div>
          <textarea className="textarea vg-mono" rows={16} value={value} spellCheck={false} onChange={(e) => edit(e.target.value)}
                    placeholder={"name: checkout\nservices: [checkout-api]\n…"} data-testid="vg-skill-text" style={{ fontSize: 12 }} />
          <LiveData source={source} setSource={setSource} signalSet={signalSet} setSignalSet={setSignalSet} />
          {check ? (
            <div className="vg-col" style={{ gap: 6 }} data-testid="vg-skill-check">
              <Pill tone={check.ok ? "ok" : "bad"}>{check.ok ? "Checks pass" : `${check.problems.length || "Some"} problem${check.problems.length === 1 ? "" : "s"}`}</Pill>
              {check.problems.map((p, i) => <p key={i} className="vg-err">{p}</p>)}
              <LiveChecks live={check.live} />
            </div>
          ) : null}
          <div className="vg-acts">
            <Btn icon={Check} busy={busy === "check"} disabled={!value.trim() || busy !== null} testId="vg-skill-check-btn" onClick={runCheck}
                 title="Schema, no secrets, and live data when a source is chosen. Writes nothing.">Check</Btn>
            <Btn icon={PaperPlaneTilt} primary busy={busy === "propose"} disabled={!value.trim() || busy !== null} permission="vigil:manage"
                 testId="vg-skill-propose" onClick={propose} title="Proposes it as a diff a person approves">Propose</Btn>
          </div>
        </div>
      )}
    </Sheet>
  );
}

/** Draft with BOSS: the skill-author agent writes it from the org's own dashboards, metrics, repos and logs. */
export function DraftSheet({ name: given = "", onClose, onProposed }: { name?: string; onClose: () => void; onProposed: () => void }) {
  const [name, setName] = useState(given);
  const [services, setServices] = useState("");
  const [brief, setBrief] = useState("");
  const [source, setSource] = useState("");
  const [signalSet, setSignalSet] = useState("");
  const [busy, setBusy] = useState(false);
  const [proposal, setProposal] = useState<SkillProposal | null>(null);
  const [job, setJob] = useState<SkillJob | null>(null);
  const send = async () => {
    setBusy(true);
    const got = await vgWrite<{ proposal: SkillProposal | null; job: SkillJob }>(`${V}/draft`, {
      name: name.trim(), brief: brief.trim(), services: services.split(/[\s,]+/).filter(Boolean), source_id: source, signal_set_id: signalSet,
    }, "Draft with BOSS", "POST", { done: "Drafted: it waits in Approvals" });
    setBusy(false);
    if (got.ok && got.body) { if (got.body.proposal) setProposal(got.body.proposal); else setJob(got.body.job); onProposed(); }
  };
  return (
    <Sheet title={given ? `Change ${given} with BOSS` : "Draft a health skill with BOSS"} testId="vg-skill-draft" onClose={onClose} wide>
      {proposal ? <ProposalView p={proposal} /> : job ? <JobView job={job} onProposal={setProposal} /> : (
        <div className="vg-col">
          <p className="vg-note">BOSS's skill author looks at your dashboards, metrics, repos and logs, writes the skill, checks it against live data, and a reviewer reads it before it reaches you as a diff.</p>
          <label className="field"><span>Name</span>
            <input className="input" value={name} maxLength={100} onChange={(e) => setName(e.target.value)} placeholder="checkout" data-testid="vg-draft-name" />
          </label>
          <label className="field"><span>Services (optional)</span>
            <input className="input" value={services} onChange={(e) => setServices(e.target.value)} placeholder="checkout-api, payments" data-testid="vg-draft-services" />
          </label>
          <label className="field"><span>What healthy means, in your words</span>
            <textarea className="textarea" rows={4} maxLength={4000} value={brief} onChange={(e) => setBrief(e.target.value)}
                      placeholder="Checkout is healthy when 99.9% of orders go through in under 2 s; the control plane can be down for 10 minutes." data-testid="vg-draft-brief" />
          </label>
          <LiveData source={source} setSource={setSource} signalSet={signalSet} setSignalSet={setSignalSet} />
          <div className="vg-acts">
            <Btn icon={ChatCircleDots} primary busy={busy} disabled={!name.trim()} permission="vigil:manage" testId="vg-draft-send" onClick={send}>Draft it</Btn>
          </div>
        </div>
      )}
    </Sheet>
  );
}

/** From a repository: a skill file in a repo, normalised and proposed like any other. */
export function RepoSheet({ onClose, onProposed }: { onClose: () => void; onProposed: () => void }) {
  const [locator, setLocator] = useState("");
  const [ref, setRef] = useState("");
  const [busy, setBusy] = useState(false);
  const [proposal, setProposal] = useState<SkillProposal | null>(null);
  const [job, setJob] = useState<SkillJob | null>(null);
  const send = async () => {
    setBusy(true);
    const got = await vgWrite<{ proposal: SkillProposal | null; job: SkillJob }>(`${V}/from-repo`, { kind: "github", locator: locator.trim(), ref: ref.trim() },
                                                            "Read the skill from the repository", "POST", { done: "Proposed: it waits in Approvals" });
    setBusy(false);
    if (got.ok && got.body) { if (got.body.proposal) setProposal(got.body.proposal); else setJob(got.body.job); onProposed(); }
  };
  return (
    <Sheet title="A health skill from a repository" testId="vg-skill-repo" onClose={onClose}>
      {proposal ? <ProposalView p={proposal} /> : job ? <JobView job={job} onProposal={setProposal} /> : (
        <div className="vg-col">
          <label className="field"><span>Repository and path</span>
            <input className="input" value={locator} onChange={(e) => setLocator(e.target.value)} placeholder="owner/repo/ops/health/checkout.yaml" data-testid="vg-repo-locator" />
          </label>
          <label className="field"><span>Branch or tag (optional)</span>
            <input className="input" value={ref} onChange={(e) => setRef(e.target.value)} placeholder="main" data-testid="vg-repo-ref" />
          </label>
          <div className="vg-acts">
            <Btn icon={GitBranch} primary busy={busy} disabled={locator.trim().length < 3} permission="vigil:manage" testId="vg-repo-send" onClick={send}>Read it</Btn>
          </div>
        </div>
      )}
    </Sheet>
  );
}
