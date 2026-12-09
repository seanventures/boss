"use client";

/**
 * DEPLOYMENTS (screen 8, contract §5): how code ships (the gates from Govern policy, as a diagram
 * with an icon per node), one card per environment — URL, uptime ring, the 24 h strip, p95 and
 * errors, the last deploy ("PR #2 · 2h ago"), Logs, "runs on <server> ↗" into Infra, Redeploy —
 * production (Pick a host), the demo logins (user names, reveal), and the deploy history in words
 * ("Staging · PR #2 UI refresh · Wed 16:40 · 3m 10s · smoke ✓"). Servers stay org-wide in Infra.
 */
import React, { useState } from "react";
import {
  ArrowCounterClockwise, ArrowSquareOut, ArrowsClockwise, Buildings, Check, CheckCircle, ClockCounterClockwise, Cloud, Flask, GearSix, GitMerge, Globe,
  HardDrives, Key, LockSimple, Package, RocketLaunch, TerminalWindow, Wrench, X,
} from "@phosphor-icons/react";

import { GatedButton } from "../../components/gated";
import { callAction } from "../../lib/call-action";
import { PX_PATHS, isPxDemo, parseDeployments, pxHref, usePxRead, type Deployments, type Environment } from "../../lib/project-experience";
import { promoteDeploymentAction } from "../actions";
import { FX_DEPLOYMENTS } from "../../lib/project-experience-fixtures";
import { deployTarget } from "../infra/infra-actions";
import { EngineNotReady, Face, Flow, HEALTH_TONE, HEALTH_WORD, Ico, PxLink, ReadGate, Ring, Said, Tag } from "./kit";
import { DemoLoginRow } from "./tab-settings";
import { ConfirmSheet } from "./confirm-sheet";
import { DeployLive, DeployStepFailed } from "./deploy-live";
import { ItemAction } from "./staging-target-sheet";
import { LOCAL, isHydrated, localWith, whenLocal } from "../../lib/local-time";
import { useNow } from "../agents/live-util";
import { changeHref, isLocalChangeUrl, linkTarget } from "../../lib/repo-links";
import type { PxCtx } from "./project-page";

const BEACON = { name: "Beacon", role_key: "sre" };
/** A target's deploy state as a tag tone (engine deploy_truth): only a success is green. */
const DEPLOY_TONE: Record<string, "green" | "amber" | "red" | "teal" | "idle"> = {
  live: "green", deploying: "teal", waiting: "amber", setting_up: "teal", failed: "red", fixing: "amber", not_deployed: "idle" };
/** A history row's state in a word, when the engine sent none (X-77: badge + colour + word). */
const HIST_WORD: Record<string, string> = { failed: "Failed", waiting: "Needs you", now: "Deploying", skipped: "Not approved", todo: "Queued" };
/** Where every p95 on the project pages comes from (one source, obs_view.probe_window), in words. */
export const P95_SOURCE: Record<string, string> = { app: "p95 from the app's own requests, last 24 h", probe: "p95 of BOSS's health probes that answered, last 24 h — the same number as Observability" };
/** "p95 207ms · 24 h": the number and its window, on every project surface (15-03 / PX-09). */
export const p95Words = (ms: number | null | undefined, window?: string) =>
  ms === null || ms === undefined ? "" : `p95 ${ms}ms · ${window || "24 h"}`;

/** Where an environment's p95 was measured. Anything other than the app or a probe stays off the card. */
export function envP95SourceSentence(source: string | null | undefined): string | null {
  if (source === "app") return "From the app's requests.";
  if (source === "probe") return "From health probes.";
  return null;
}

/** How many projects share this server. Said beside the host link only when more than one does. */
export function hostShareSentence(count: number | null | undefined): string | null {
  if (typeof count !== "number" || !(count > 1)) return null;
  return `Shared by ${count} projects.`;
}

/** Why this environment's health is what it is. A blank reason is nothing. */
export function deployHealthReasonSentence(reason: string | null | undefined): string | null {
  const trimmed = reason?.trim() ?? "";
  return trimmed ? trimmed : null;
}

/** Beside the health tag. More than six words is a paragraph; six or fewer is a span. */
export function DeployHealthWhy({ sentence, envKey }: { sentence: string | null; envKey: string }) {
  if (!sentence) return null;
  const long = sentence.split(/\s+/).filter(Boolean).length > 6;
  return long
    ? <p data-testid={`px-env-health-why-${envKey}`} data-user-text>{sentence}</p>
    : <span data-testid={`px-env-health-why-${envKey}`} data-user-text>{sentence}</span>;
}

/** Why this deploy is not live. A blank reason is nothing. */
export function deployStateReasonSentence(reason: string | null | undefined): string | null {
  const trimmed = reason?.trim() ?? "";
  return trimmed ? trimmed : null;
}

/** Beside the deploy tag's word. More than six words is a paragraph; six or fewer is a span. */
export function DeployStateWhy({ sentence, envKey }: { sentence: string | null; envKey: string }) {
  if (!sentence) return null;
  const long = sentence.split(/\s+/).filter(Boolean).length > 6;
  return long
    ? <p data-testid={`px-env-deploy-why-${envKey}`} data-user-text>{sentence}</p>
    : <span data-testid={`px-env-deploy-why-${envKey}`} data-user-text>{sentence}</span>;
}

/** "14:00" in the viewer's zone. */
const hourLocal = (iso: string) => localWith(iso, { hour: "2-digit", minute: "2-digit" }) || iso;

/** "Wed 16:40" in the viewer's zone (a week's history reads by weekday), else "Nov 2". */
export function dayTime(at: string, nowMs?: number | null): string {
  const d = new Date(at);
  if (Number.isNaN(d.getTime())) return "";
  if (nowMs === null || (nowMs === undefined && !isHydrated())) {
    return localWith(at, { month: "short", day: "numeric" });
  }
  const refMs = nowMs ?? LOCAL.now();
  const week = refMs - d.getTime() < 6 * 86_400_000;
  return week ? localWith(at, { weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false })
    : localWith(at, { month: "short", day: "numeric" });
}

/** Who a history row names. `by_agent` only picks the face. Blank when the engine sent none. */
export function historyWho(h: { by: string | null; by_agent: boolean }): string {
  return typeof h.by === "string" ? h.by.trim() : "";
}

/** "2h ago", "3d ago": how long since, in one short token. */
export function agoWords(at: string, nowMs?: number | null): string {
  const t = new Date(at).getTime();
  if (!Number.isFinite(t)) return "";
  if (nowMs === null || (nowMs === undefined && !isHydrated())) return "";
  const refMs = nowMs ?? LOCAL.now();
  const s = Math.max(0, Math.round((refMs - t) / 1000));
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

/** The ship path's icon per node: merged, built, the environment's agent, the smoke test, prod's lock. */
function shipIcon(label: string, state: string): React.ReactNode {
  if (/merged/i.test(label)) return <GitMerge size={12} aria-hidden />;
  if (/built/i.test(label)) return <Package size={12} aria-hidden />;
  if (/smoke/i.test(label)) return <CheckCircle size={12} aria-hidden />;
  if (/prod/i.test(label) || state === "waiting") return <LockSimple size={11} weight="fill" aria-hidden />;
  return <Face agent={BEACON} size={16} />;
}

export function DeploymentsTab({ ctx }: { ctx: PxCtx }) {
  const nowMs = useNow(60_000);
  const read = usePxRead<Deployments>(PX_PATHS.deployments(ctx.projectId), parseDeployments, { everyMs: 20_000, demo: () => parseDeployments(FX_DEPLOYMENTS) });
  const infra = `?area=infra&view=deploys&project_id=${encodeURIComponent(ctx.projectId)}`;
  return (
    <div className="px-stack" data-testid="px-deployments">
      <ReadGate read={read} what="Deployments" missing={
        <EngineNotReady what="This project's deployments">
          {ctx.overview.project.live_url ? <a className="px-btn" href={ctx.overview.project.live_url} target="_blank" rel="noreferrer noopener">Open the app ↗</a> : null}
          <a className="px-btn" href={pxHref(infra)} data-testid="px-dep-infra">Deploys in Infra</a>
        </EngineNotReady>
      }>
        {(d) => {
          const logins = d.environments.flatMap((e) => e.demo_logins.map((l) => ({ e, l })));
          const envNames = [...new Set(logins.map((x) => x.e.label))];
          return (
            <>
              {d.ship_path.length ? (
                <section className="px-card" aria-labelledby="px-dep-ship">
                  <div className="px-card-h"><Ico icon={RocketLaunch} c="teal" /><h2 id="px-dep-ship">How code ships</h2>
                    <a className="px-more" href={pxHref("?area=budget&tab=autonomy")} data-testid="px-dep-policy">Policy in Govern</a></div>
                  <Flow nodes={d.ship_path.map((n) => ({
                    ...n, icon: shipIcon(n.label, n.state),
                    type: /prod/i.test(n.label) && n.state !== "done" ? "waiting" : /auto/i.test(n.label) ? "agent" : n.state,
                  }))} testid="px-dep-ship" />
                </section>
              ) : null}
              {!d.environments.length && d.empty?.failed ? (
                <section className="px-card" aria-labelledby="px-dep-empty-failed" data-testid="px-dep-empty-failed">
                  <div className="px-card-h"><Ico icon={RocketLaunch} c="red" /><h2 id="px-dep-empty-failed">{d.empty.label}</h2></div>
                  <DeployStepFailed projectId={ctx.projectId} actor={ctx.actor} where="the app" reason={d.empty.detail}
                                    runId={d.empty.workflow_run_id} stepId={d.empty.step_id} runHref={d.empty.href}
                                    onFix={(q) => ctx.ask(q)} onChanged={() => ctx.refreshWork()} testid="px-dep-empty-stepfail" />
                </section>
              ) : null}
              <div className="px-grid px-g2">
                {d.environments.map((e) => <EnvCard key={e.target_id || e.key} e={e} ctx={ctx} />)}
                <Production d={d} />
              </div>
              <Servers d={d} ctx={ctx} />
              <section className="px-card" aria-labelledby="px-dep-logins" data-testid="px-dep-logins">
                <div className="px-card-h"><Ico icon={Key} c="green" /><h2 id="px-dep-logins">Demo logins</h2>
                  {envNames.map((n) => <Tag key={n}>{n}</Tag>)}
                  <a className="px-more" href="#" onClick={(ev) => { ev.preventDefault(); ctx.tab("settings", { section: "demo_logins" }); }} data-testid="px-dep-logins-settings"><GearSix size={11} aria-hidden /> Manage in Settings</a></div>
                {logins.length ? logins.map(({ e, l }) => (
                  <DemoLoginRow key={`${e.key}-${l.user || l.label}`} projectId={ctx.projectId} compact
                                login={{ label: l.label, value: l.user, sub: envNames.length > 1 ? e.label : "", reveal: l.reveal, href: "" }} />
                )) : <p className="px-faint" style={{ margin: 0 }} data-testid="px-dep-logins-none">No demo users yet: they show once the app is deployed and names them (its seed or boss.deploy.yaml).</p>}
              </section>
              <section className="px-card" aria-labelledby="px-dep-hist" data-testid="px-dep-history">
                <div className="px-card-h"><Ico icon={ClockCounterClockwise} c="blue" /><h2 id="px-dep-hist">History</h2>
                  <a className="px-more" href={pxHref(infra)}>All in Infra</a></div>
                {d.history.length ? d.history.map((h) => (
                  <a key={h.id} className="px-li px-hist" data-s={h.recovered ? "recovered" : h.state} data-testid={`px-dep-h-${h.id}`} href={pxHref(h.href)}
                     title={`${h.word} — opens this deploy in Infra`}>
                    <span className="px-ck-b" aria-hidden>
                      {h.recovered ? <ArrowCounterClockwise size={11} weight="bold" /> : h.repaired ? <Wrench size={11} weight="bold" /> : h.state === "done" ? <Check size={11} weight="bold" /> : h.state === "failed" ? <X size={11} weight="bold" />
                        : h.state === "waiting" ? <LockSimple size={10} weight="fill" /> : h.state === "skipped" ? <X size={10} /> : <ArrowsClockwise size={11} />}</span>
                    <span style={{ minWidth: 0 }}><b className="px-ell" style={{ display: "block" }}>{h.label}
                      {h.state !== "done" ? <> <Tag tone={h.recovered || h.repaired || h.state === "waiting" || h.state === "now" ? "amber" : h.state === "failed" ? "red" : undefined}>
                        {h.recovered ? "Recovered" : h.word || HIST_WORD[h.state] || h.state}</Tag></> : null}</b>
                      <small>{[h.at ? dayTime(h.at, nowMs) : "", h.sub, h.state === "waiting" ? "needs your approval" : ""].filter(Boolean).join(" · ")}</small>
                      {historyWho(h) ? ` ${historyWho(h)}` : null}</span>
                    {h.by && !h.by_agent ? <span title={`by ${h.by}`}><Face agent={{ name: h.by }} size={20} /></span> : <Face agent={BEACON} size={20} />}
                  </a>
                )) : <p className="px-faint">No deploys yet. The first one runs after the first merge.</p>}
              </section>
            </>
          );
        }}
      </ReadGate>
    </div>
  );
}

/** Statuses POST /v1/deployments/{id}/promote already accepts on a staging deployment run. */
const PROMOTABLE_RUN = new Set(["succeeded", "deployed", "completed"]);

/** A deployment_runs id already on this card. Empty unless the payload names a staging run the
 *  existing promote action can send. A stack deployment id is not one. */
export function stagingRunToPromote(e: Environment): string {
  const attempt = e.deploy?.attempt;
  if (e.key !== "staging" || !attempt || attempt.kind !== "registry" || !PROMOTABLE_RUN.has(attempt.status)) return "";
  return attempt.id;
}

/** What the Redeploy sheet says, in rows: what, where, which commit, who approves (08-05). */
export function redeployRows(e: Environment): { label: string; value: string; mono?: boolean }[] {
  const where = [e.host_name || e.host, e.url].filter(Boolean).join(" · ");
  const ld = e.last_deploy;
  return [
    { label: "What", value: `${e.app || "This app"} on ${e.label}` },
    { label: "Where", value: where || "This environment's server" },
    { label: "Commit", value: ld ? [...new Set([ld.commit, ld.label].filter(Boolean))].join(" · ") : "The last deployed commit", mono: !!ld?.commit },
    { label: "Approval", value: e.policy === "auto"
      ? "None needed: this environment deploys on its own (Govern policy)"
      : "A person approves it in Needs you (Govern policy)" },
  ];
}

function EnvCard({ e, ctx }: { e: Environment; ctx: PxCtx }) {
  const [said, setSaid] = useState<{ text: string; ok: boolean }>({ text: "", ok: true });
  const [asking, setAsking] = useState(false);
  /** Resolves null when planned (the sheet closes and a green line says what happens next),
   *  else the refusal in words — shown red in the sheet and under the card, never green. */
  const redeploy = async (): Promise<string | null> => {
    if (isPxDemo()) { setSaid({ text: "Sample mode — nothing was sent.", ok: true }); return null; }
    const r = await deployTarget(ctx.projectId, e.target_id, "", e.last_deploy?.commit || null);
    if (!r.ok) {
      const why = r.error || "The redeploy was not planned.";
      setSaid({ text: `Not redeployed: ${why}`, ok: false });
      return why;
    }
    setSaid({ text: e.policy === "auto" ? "Redeploy planned · Beacon deploys it now." : "Redeploy planned · approve it in Needs you.", ok: true });
    ctx.refreshWork();
    return null;
  };
  const promoteId = stagingRunToPromote(e);
  const promote = async (): Promise<void> => {
    if (!promoteId) return;
    if (isPxDemo()) { setSaid({ text: "Sample mode — nothing was sent.", ok: true }); return; }
    const fd = new FormData();
    fd.set("deployment_run_id", promoteId);
    fd.set("actor", ctx.actor);
    const r = await callAction(promoteDeploymentAction, undefined, "deployment:production")(null, fd);
    if (!r.ok) { setSaid({ text: `Not promoted: ${r.error || "The promote was refused."}`, ok: false }); return; }
    setSaid({ text: "Promotion started.", ok: true });
    ctx.refreshWork();
  };
  const nowMs = useNow(60_000);
  const host = e.host_name || e.host;
  const url = e.url ? (/^https?:/.test(e.url) ? e.url : `http://${e.url}`) : "";
  const p95From = envP95SourceSentence(e.p95_source);
  const sharedBy = hostShareSentence(e.host_projects);
  return (
    <section className="px-card px-env" aria-labelledby={`px-env-${e.key}`} data-testid={`px-env-${e.key}`}>
      <div className="px-card-h"><Ico icon={Flask} c="green" />
        <h2 id={`px-env-${e.key}`}><button type="button" className="px-linkish" onClick={() => ctx.open("env", e.target_id || e.key)} data-testid={`px-env-open-${e.key}`}>{e.label}</button></h2>
        {/* G8: a sample's stand-in says so — it is not a real production. */}
        {e.sample ? <span className="px-tag" data-tone="violet" data-testid={`px-env-sample-${e.key}`}
                          title="A stand-in BOSS runs on this machine for the sample project, not a real environment">
          <Flask size={11} aria-hidden /> sample</span> : null}
        {/* HEALTH ONLY FOR WHAT IS LIVE (BOSSAPP-930): before a deploy succeeded the card says
            where the deploy is ("Setting up · 3/7", "Last deploy failed", "Not deployed yet"),
            never "Unknown". */}
        {e.deploy && e.deploy.state !== "live" ? (
          <>
            <Tag tone={DEPLOY_TONE[e.deploy.state]} title={e.deploy.reason || undefined}>
              <span className="px-dot" data-s={e.deploy.state === "failed" ? "down" : "unknown"} data-round aria-hidden />
              <span data-testid={`px-env-state-${e.key}`}>{e.deploy.word}</span>
            </Tag>
            <DeployStateWhy sentence={deployStateReasonSentence(e.deploy.reason)} envKey={e.key} />
          </>
        ) : null}
        {!e.deploy || e.deploy.live ? (
          <>
            <Tag tone={HEALTH_TONE[e.health]} title={e.health_reason || undefined}><span className="px-dot" data-s={e.health} data-round aria-hidden />{HEALTH_WORD[e.health]}</Tag>
            <DeployHealthWhy sentence={deployHealthReasonSentence(e.health_reason)} envKey={e.key} />
          </>
        ) : null}
        <span className="px-spacer" />
        {e.target_id && e.last_deploy ? (
          <GatedButton permission="deployment:create" projectId={ctx.projectId} className="px-btn" data-size="s" data-testid={`px-env-redeploy-${e.key}`}
                       title="Plan this commit again on this environment (asks for approval like any deploy)" onClick={() => setAsking(true)}>
            <ArrowCounterClockwise size={12} aria-hidden /> Redeploy</GatedButton>
        ) : null}
        {promoteId ? (
          <GatedButton permission="deployment:production" projectId={ctx.projectId} className="px-btn" data-size="s"
                       data-testid={`px-env-promote-${e.key}`} data-deployment-run-id={promoteId}
                       title="Promote this succeeded staging deployment to production" onClick={() => void promote()}>
            <RocketLaunch size={12} aria-hidden /> Promote</GatedButton>
        ) : null}
      </div>
      {url ? <a className="px-env-url" href={url} target="_blank" rel="noreferrer noopener" data-testid={`px-env-url-${e.key}`}>
        <Globe size={12} aria-hidden />{url}<ArrowSquareOut size={10} aria-label="opens in a new tab" /></a>
        : e.address ? <span className="px-env-address" data-testid={`px-env-address-${e.key}`}
                            title="Not live yet: this address answers once a deploy here succeeds">
          <Globe size={12} aria-hidden />{e.deploy?.state === "failed" || e.deploy?.state === "fixing" ? "Not live" : e.deploy?.state === "not_deployed" || !e.deploy ? "Not deployed yet" : "Setting up"} · will answer at {e.address.replace(/^https?:\/\//, "")}</span> : null}
      <DeployLive e={e} projectId={ctx.projectId} actor={ctx.actor} onFix={(q) => ctx.ask(q)} onChanged={() => ctx.refreshWork()} />
      {e.deploy?.state === "failed" && e.deploy.attempt?.kind === "step" ? (
        <DeployStepFailed projectId={ctx.projectId} actor={ctx.actor} where={`${e.app || "the app"} on ${e.label}`} reason={e.deploy.reason}
                          runId={e.deploy.attempt.workflow_run_id} stepId={e.deploy.attempt.step_id} runHref={e.deploy.attempt.run_href}
                          onFix={(q) => ctx.ask(q)} onChanged={() => ctx.refreshWork()} testid={`px-env-stepfail-${e.key}`} />
      ) : null}
      <div className="px-env-m">
        {e.uptime_pct !== null ? <Ring pct={e.uptime_pct} tone={e.health === "healthy" ? "green" : e.health === "down" ? "red" : "amber"} size="l" label={`Uptime ${e.uptime_pct}%`}>{Math.round(e.uptime_pct * 10) / 10}%</Ring> : null}
        <div style={{ flex: 1, minWidth: 0 }}>
          <span className="px-lbl">24h</span>
          {e.hours.some((h) => h.n > 0) ? (
            // A TRUE 24 H STRIP: one bar per hour, oldest first; amber for an hour with failed
            // checks, red for a down hour, faint for an hour with no check (never a false green).
            <div className="px-health" data-hourly role="img" data-testid={`px-env-hours-${e.key}`}
                 aria-label={`Health by hour, last 24 hours: ${e.hours.filter((h) => h.state === "healthy").length} healthy, ${e.hours.filter((h) => h.state === "degraded").length} degraded, ${e.hours.filter((h) => h.state === "down").length} down`}>
              {e.hours.map((h, i) => (
                <span key={i} data-s={h.state === "down" ? "bad" : h.state === "degraded" ? "warn" : h.state === "none" ? "none" : undefined}
                      style={{ height: h.state === "none" ? "20%" : `${Math.max(30, h.n ? (100 * h.ok) / h.n : 0)}%` }}
                      title={`${hourLocal(h.at)} · ${h.n ? `${h.ok} of ${h.n} checks answered` : "no check"}`} />
              ))}
            </div>
          ) : <div className="px-faint" style={{ fontSize: ".56rem" }}>No checks yet</div>}
        </div>
        {/* Two columns would put the sentence under the label. The third sits it beside the number. */}
        <dl className="px-kv" style={p95From ? { gridTemplateColumns: "max-content max-content minmax(0,1fr)" } : undefined}>
          <dt title={P95_SOURCE[e.p95_source ?? ""] ?? undefined}>p95 · {e.window || "24 h"}</dt><dd className="px-mono" data-testid={`px-env-p95-${e.key}`}>{e.p95_ms !== null ? `${e.p95_ms}ms` : "—"}</dd>
          {p95From ? <small className="px-faint" data-testid={`px-env-p95-source-${e.key}`}>{p95From}</small> : null}
          <dt>Errors</dt><dd className="px-mono">{e.error_rate !== null ? `${e.error_rate}%` : "—"}</dd>
        </dl>
      </div>
      <div className="px-row px-wrap px-env-f">
        <Face agent={BEACON} size={20} />
        {e.last_deploy ? <span>{e.deploy?.state === "failed" ? "Failed deploy" : e.deploy && !e.deploy.live ? "Deploy" : "Last deploy"} {e.last_deploy.pr_url
                  ? <a href={changeHref(e.last_deploy.pr_url)} {...linkTarget(changeHref(e.last_deploy.pr_url))} title={isLocalChangeUrl(e.last_deploy.pr_url) ? "Opens the change set" : "Opens the pull request"}><b>{e.last_deploy.label}</b></a>
                  : <b>{e.last_deploy.label}</b>} · {agoWords(e.last_deploy.at, nowMs) || whenLocal(e.last_deploy.at, nowMs ?? 0)}</span> : <span className="px-faint">{e.deploy?.word || "Not deployed yet"}</span>}
        {e.last_deploy?.commit ? <span className="px-mono px-faint">{e.last_deploy.commit}</span> : null}
        <span className="px-spacer" />
        {e.last_deploy?.href ? <PxLink href={e.last_deploy.href} testid={`px-env-logs-${e.key}`} title="This deploy and its log, in Infra"><TerminalWindow size={11} aria-hidden /> Logs</PxLink> : null}
        {host ? (
          <>
            <PxLink href={e.host_href || `?area=infra&view=fleet&q=${encodeURIComponent(e.host)}`} testid={`px-env-host-${e.key}`}
                    title={`${e.host} — opens this server in Infra${e.host_projects && e.host_projects > 1 ? ` (shared by ${e.host_projects} projects)` : ""}`}>
              <HardDrives size={11} aria-hidden /> runs on {host} ↗</PxLink>
            {sharedBy ? <span className="px-faint">{sharedBy}</span> : null}
          </>
        ) : null}
      </div>
      <Said text={said.text} tone={said.ok ? "green" : "red"} />
      {asking ? (
        <ConfirmSheet title={`Redeploy ${e.label}?`} icon={<Ico icon={ArrowCounterClockwise} c="teal" />} rows={redeployRows(e)}
                      lede="BOSS plans this commit again on this environment, through the same gates as any deploy."
                      press="Redeploy" onConfirm={redeploy} onClose={() => setAsking(false)} testid={`px-env-redeploy-sheet-${e.key}`} />
      ) : null}
    </section>
  );
}

/** SERVERS YOU CAN USE: where a server added in Infra shows up, ready. The app picks it here;
 *  Add a server never moves an app, and production is never picked for you. */
function Servers({ d, ctx }: { d: Deployments; ctx: PxCtx }) {
  return (
    <section className="px-card" aria-labelledby="px-dep-servers" data-testid="px-dep-servers">
      <div className="px-card-h"><Ico icon={HardDrives} c="teal" /><h2 id="px-dep-servers">Servers you can use</h2>
        <a className="px-more" href={pxHref(d.add_server_href)} data-testid="px-dep-add-server">Add a server</a></div>
      {d.servers.length ? d.servers.map((sv) => (
        <div key={sv.host_id} className="px-row px-wrap" data-testid={`px-dep-server-${sv.host_id}`} data-role={sv.role || undefined}>
          <HardDrives size={14} aria-hidden />
          <a href={pxHref(sv.href)} title={`${sv.address} — opens this server in Infra`}><b>{sv.name}</b></a>
          <span className="px-faint px-mono">{sv.address}</span>
          <Tag tone="green">Ready</Tag>
          <Tag>{sv.role_words}</Tag>
          {sv.watching ? <span className="px-faint">watched by the Infra agent</span> : null}
          {sv.used_here ? <span className="px-faint">{sv.used_here} here</span> : null}
          <span className="px-spacer" />
          <ItemAction projectId={ctx.projectId} action={sv.action} testid={`px-dep-server-use-${sv.host_id}`} />
        </div>
      )) : <span className="px-faint" data-testid="px-dep-servers-none">No ready server yet. Add one in Infra; it shows here once the agent has set it up.</span>}
    </section>
  );
}

function Production({ d }: { d: Deployments }) {
  if (d.production.state === "ready") return null;
  return (
    <section className="px-card px-locked" aria-labelledby="px-dep-prod" data-testid="px-dep-prod">
      <div className="px-card-h"><Ico icon={Buildings} c="amber" /><h2 id="px-dep-prod">Production</h2><Tag tone="amber">Not set up</Tag></div>
      <div className="px-empty" style={{ padding: "14px 10px" }}>
        <svg width="120" height="64" viewBox="0 0 120 64" aria-hidden>
          <rect x="8" y="22" width="44" height="34" rx="6" fill="none" stroke="var(--border-strong)" strokeWidth="2" strokeDasharray="4 3" />
          <rect x="68" y="22" width="44" height="34" rx="6" fill="color-mix(in srgb, var(--amber) 14%, transparent)" stroke="var(--amber)" strokeWidth="2" />
          <path d="M52 39 H68" stroke="var(--amber)" strokeWidth="2" strokeDasharray="3 3" />
          <circle cx="104" cy="18" r="8" fill="var(--amber)" /><text x="104" y="22" textAnchor="middle" fontSize="11" fontWeight="800" fill="#1b1300">!</text>
        </svg>
        <h3>Pick a host for production</h3>
        <p>Beacon sets it up; you approve each prod deploy.</p>
        {d.production.action ? (
          <a className="px-btn" data-kind="amber" href={pxHref(d.production.action.href)} data-testid="px-dep-prod-act"><Cloud size={13} aria-hidden /> Pick host</a>
        ) : null}
      </div>
    </section>
  );
}
