"use client";

/**
 * Create agent from a template (BOSSAPP-1565): a NEW agent on its own role, never the template's
 * shared one. Opened from a template row in New agent › From template.
 *
 *   choose   name · skills (the template's, pre-ticked) · MCP servers (matching its
 *            integrations, pre-ticked) · Add skill (any other this project has)
 *   confirm  what will be made and held, and that the shared agent is not changed
 *
 * GET  /v1/agent-templates/{id}/new-agent  — the offer (defaults, key, base role, step count)
 * POST /v1/agent-templates/{id}/agents     — the birth (playbook + chosen grants + profile + link)
 *
 * Owners and admins only: agent:publish, the permission of installing a template and Studio
 * publish. Refused, the form says why and its Review and Create stay greyed with that reason.
 */
import React, { useEffect, useMemo, useState } from "react";
import { ArrowLeft, Check, Eye, Plus, UserPlus, X } from "@phosphor-icons/react";

import { errorSentence, loadGrantable, type GrantableSkill } from "../../lib/agents";
import { apiWrite } from "../../lib/api-write";
import { GatedButton, useGate } from "../../components/gated";
import { HelpTip } from "../help-tip";

export type TemplateOffer = {
  name: string; role_key: string; mission: string; playbook_skill: string | null;
  skills: { skill_id: string; label: string; requested_as: string }[];
  missing_skills: string[];
  mcp_servers: { mcp_server_id: string; server: string; requested_as: string }[];
  missing_integrations: string[];
  base_role: { role_key: string; name: string; installed: boolean; named_on_steps: number };
  already_made: string[];
};

export type TemplateBirth = { role_key: string; agent_id?: string; name?: string; created: boolean };

/** The words of the confirm step, one place, so the test and the screen say the same thing. */
export function confirmLines(offer: TemplateOffer, name: string, skills: string[], servers: string[]): string[] {
  const steps = offer.base_role.named_on_steps;
  return [
    `New agent ${name.trim() || offer.name}, on its own role`,
    `Holds ${offer.playbook_skill ? "the playbook, " : ""}${skills.length} skill${skills.length === 1 ? "" : "s"} and ${servers.length} MCP server${servers.length === 1 ? "" : "s"}`,
    `${offer.base_role.name} is not changed (${steps ? `${steps} step${steps === 1 ? " uses" : "s use"} it` : "no step uses it"})`,
  ];
}

export function TemplateAgentForm({ projectId, actor, templateId, onMade, onCancel }: {
  projectId: string; actor: string; templateId: string;
  onMade: (made: TemplateBirth) => void; onCancel: () => void;
}) {
  const [offer, setOffer] = useState<TemplateOffer | null>(null);
  const [extra, setExtra] = useState<GrantableSkill[]>([]);
  const [name, setName] = useState("");
  const [skills, setSkills] = useState<string[]>([]);
  const [servers, setServers] = useState<string[]>([]);
  const [added, setAdded] = useState<string[]>([]);
  const [step, setStep] = useState<"choose" | "confirm">("choose");
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState("");
  const gate = useGate("agent:publish", projectId);

  useEffect(() => {
    let alive = true;
    void fetch(`/v1/agent-templates/${encodeURIComponent(templateId)}/new-agent?project_id=${encodeURIComponent(projectId)}`,
               { cache: "no-store" })
      .then(async (r) => {
        const body = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(errorSentence(body, r.status));
        if (!alive) return;
        const raw = body as Partial<TemplateOffer>;
        if (!raw.base_role) throw new Error("This template cannot make an agent here.");
        const o: TemplateOffer = {
          ...(raw as TemplateOffer),
          name: raw.name ?? "", skills: raw.skills ?? [], missing_skills: raw.missing_skills ?? [],
          mcp_servers: raw.mcp_servers ?? [], missing_integrations: raw.missing_integrations ?? [],
          already_made: raw.already_made ?? [],
        };
        setOffer(o); setName(o.name);
        setSkills(o.skills.map((s) => s.skill_id));
        setServers(o.mcp_servers.map((s) => s.mcp_server_id));
      })
      .catch((e) => { if (alive) setFailed(String((e as Error).message ?? e)); });
    void loadGrantable(projectId).then((r) => { if (alive && r.ok) setExtra(r.data.skills); });
    return () => { alive = false; };
  }, [projectId, templateId]);

  const offered = useMemo(() => new Set((offer?.skills ?? []).map((s) => s.skill_id)), [offer]);
  const addable = extra.filter((s) => !offered.has(s.skill_id) && !added.includes(s.skill_id)
                                   && s.skill_id !== offer?.playbook_skill);
  const listed = [...(offer?.skills ?? []).map((s) => ({ id: s.skill_id, tip: `Asked for by the template as ${s.requested_as}` })),
                  ...added.map((id) => ({ id, tip: "Added by you" }))];
  const toggle = (list: string[], id: string) => list.includes(id) ? list.filter((x) => x !== id) : [...list, id];

  const create = async () => {
    if (!offer) return;
    setBusy(true); setFailed("");
    try {
      const r = await apiWrite(`/v1/agent-templates/${encodeURIComponent(templateId)}/agents`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: projectId, actor, name: name.trim() || offer.name,
                               skills, mcp_servers: servers }),
      });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(errorSentence(body, r.status));
      onMade({ role_key: String(body.role_key), agent_id: body.agent_id ? String(body.agent_id) : undefined,
               name: String(body.name ?? name), created: body.created !== false });
    } catch (e) {
      setFailed(String((e as Error).message ?? e));
    } finally { setBusy(false); }
  };

  if (!offer) {
    return (
      <div className="aw-form aq-from-template" data-testid="aq-tpl-form">
        {failed ? <p className="aq-bad" role="alert">{failed}</p> : <p className="detail">Loading…</p>}
      </div>
    );
  }

  if (step === "confirm") {
    return (
      <div className="aw-form aq-from-template" data-testid="aq-tpl-confirm">
        <ul className="aq-tpl-summary">
          {confirmLines(offer, name, skills, servers).map((line) => (
            <li key={line}><Check size={12} weight="bold" aria-hidden /> {line}</li>
          ))}
        </ul>
        {failed ? <p className="aq-bad" role="alert" data-testid="aq-tpl-failed">{failed}</p> : null}
        <div className="aq-row aq-tpl-acts">
          <button type="button" className="wf-btn wf-btn-sm" title="Change the name, skills or servers"
                  onClick={() => setStep("choose")} disabled={busy}>
            <ArrowLeft size={12} aria-hidden /> Back
          </button>
          <GatedButton permission="agent:publish" projectId={projectId} type="button" className="wf-btn wf-btn-primary"
                       data-testid="aq-tpl-create" disabled={busy}
                       title="Makes the agent and grants what is listed, with a receipt"
                       onClick={() => void create()}>
            <UserPlus size={14} aria-hidden /> {busy ? "Creating…" : "Create agent"}
          </GatedButton>
        </div>
      </div>
    );
  }

  return (
    <div className="aw-form aq-from-template" data-testid="aq-tpl-form">
      <label className="aw-field">
        <span>Name</span>
        <input value={name} maxLength={80} data-testid="aq-tpl-name" onChange={(e) => setName(e.target.value)} />
      </label>
      {offer.already_made.length ? (
        <p className="detail" data-testid="aq-tpl-made">Already made from this template: {offer.already_made.join(", ")}</p>
      ) : null}
      <fieldset className="aq-group">
        <legend>Skills <span className="detail">· {skills.length}{offer.playbook_skill ? " + playbook" : ""}</span>{" "}
          <HelpTip label="Skills" text="Granted to the new agent only. The template's playbook is always included." /></legend>
        <div className="aw-skill-list aq-list" data-testid="aq-tpl-skills">
          {listed.map(({ id, tip }) => {
            const on = skills.includes(id);
            return (
              <label key={id} className={on ? "selected" : ""} title={tip}>
                <input type="checkbox" className="aq-check" checked={on} data-testid={`aq-tpl-skill-${id}`}
                       onChange={() => setSkills(toggle(skills, id))} />
                <div><b>{id}</b></div>
              </label>
            );
          })}
          {!listed.length ? <p className="aw-empty-line">Only the playbook</p> : null}
        </div>
        {offer.missing_skills.length ? (
          <small className="detail" title="Asked for by the template, not available in this project">
            Not here: {offer.missing_skills.join(", ")}
          </small>
        ) : null}
        {addable.length ? (
          <label className="aq-row aq-tpl-add" title="Give it any other skill this project has">
            <Plus size={12} aria-hidden />
            <select className="aq-select" aria-label="Add skill" data-testid="aq-tpl-add-skill" value=""
                    onChange={(e) => { const id = e.target.value; if (!id) return;
                                       setAdded([...added, id]); setSkills([...skills, id]); }}>
              <option value="">Add skill…</option>
              {addable.map((s) => <option key={s.skill_id} value={s.skill_id}>{s.skill_id}</option>)}
            </select>
          </label>
        ) : null}
      </fieldset>
      <fieldset className="aq-group">
        <legend>MCP <span className="detail">· {servers.length}</span></legend>
        <div className="aw-skill-list aq-list" data-testid="aq-tpl-mcp">
          {offer.mcp_servers.map((m) => {
            const on = servers.includes(m.mcp_server_id);
            return (
              <label key={m.mcp_server_id} className={on ? "selected" : ""} title={`Matches ${m.requested_as}`}>
                <input type="checkbox" className="aq-check" checked={on} data-testid={`aq-tpl-mcp-${m.mcp_server_id}`}
                       onChange={() => setServers(toggle(servers, m.mcp_server_id))} />
                <div><b>{m.server}</b></div>
              </label>
            );
          })}
          {!offer.mcp_servers.length ? <p className="aw-empty-line">No matching servers</p> : null}
        </div>
        {offer.missing_integrations.length ? (
          <small className="detail" title="Connect these on the Skills and MCP page, then grant them">
            Not connected: {offer.missing_integrations.join(", ")}
          </small>
        ) : null}
      </fieldset>
      {failed ? <p className="aq-bad" role="alert">{failed}</p> : null}
      {!gate.allowed ? <p className="detail" data-testid="aq-tpl-refused">{gate.reason}</p> : null}
      <div className="aq-row aq-tpl-acts">
        <button type="button" className="wf-btn wf-btn-sm" onClick={onCancel} title="Close without creating"><X size={12} aria-hidden /> Cancel</button>
        <GatedButton permission="agent:publish" projectId={projectId} type="button" className="wf-btn wf-btn-primary"
                     data-testid="aq-tpl-review" disabled={!name.trim()}
                     title={name.trim() ? "See what will be made before it is" : "Give it a name first"}
                     onClick={() => setStep("confirm")}><Eye size={14} aria-hidden /> Review</GatedButton>
      </div>
    </div>
  );
}
