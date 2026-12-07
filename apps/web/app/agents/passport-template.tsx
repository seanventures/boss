"use client";

/**
 * The agent's Agency template, as one chip on the Passport (BOSSAPP-1564).
 *
 * `Template · Code Reviewer` when linked, `Suggested · …` while several templates fit and nobody
 * has decided, `No template` otherwise. The tooltip is the API's own reason (why it was linked,
 * by whom or by what). Pressing it opens a small menu: Confirm (a suggestion), Change to one of
 * the plausible templates, and Unlink — each gated on agent:publish. A link grants nothing; it
 * records what the agent is. Every word here is the API's (`/v1/agents/{role}/template`).
 */
import React, { useEffect, useRef, useState } from "react";
import { BookOpenText, Check, LinkBreak, Swap } from "@phosphor-icons/react";

import { GatedButton } from "../../components/gated";
import {
  getAgentTemplate, setAgentTemplate, toast, unlinkAgentTemplate, type AgentTemplate,
} from "../../lib/agent-world";

const HOW_WORDS = { operator: "chosen by a person", seed: "installed from it", auto: "matched by BOSS" } as const;

/** The chip's words, tone and tooltip for one answer of the API. */
export function templateChip(t: AgentTemplate): { label: string; tone: "ok" | "warn" | "plain"; tip: string } {
  if (t.template && t.state === "linked") {
    const by = t.template.decidedBy === "model" ? "matched by the decision model" : HOW_WORDS[t.template.how];
    return { label: `Template · ${t.template.name}`, tone: "ok",
             tip: `${t.template.why} (${by}). A template grants nothing; it says what this agent is.` };
  }
  if (t.template && t.state === "suggested") {
    return { label: `Suggested · ${t.template.name}`, tone: "warn",
             tip: `${t.template.why} Confirm it, or pick another.` };
  }
  if (t.state === "unlinked") {
    return { label: "No template", tone: "plain",
             tip: "A person unlinked its template. BOSS will not link one again on its own." };
  }
  return { label: "No template", tone: "plain", tip: t.noneReason || "No Agency template fits this agent." };
}

export function TemplateChip({ projectId, actor, roleKey }: { projectId: string; actor: string; roleKey: string }) {
  const [data, setData] = useState<AgentTemplate | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let live = true;
    void getAgentTemplate(projectId, roleKey).then((r) => { if (live && r.ok) setData(r.data); });
    return () => { live = false; };
  }, [projectId, roleKey]);

  useEffect(() => {
    if (!open) return undefined;
    const onDown = (e: MouseEvent) => { if (box.current && !box.current.contains(e.target as Node)) setOpen(false); };
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") { e.stopPropagation(); setOpen(false); } };
    window.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey, true);
    return () => { window.removeEventListener("mousedown", onDown); window.removeEventListener("keydown", onKey, true); };
  }, [open]);

  if (!data || !data.enabled) return null;
  const chip = templateChip(data);
  const current = data.template?.templateId;
  const others = data.candidates.filter((c) => c.templateId !== current);

  const act = async (run: () => ReturnType<typeof setAgentTemplate>, done: string) => {
    setOpen(false);
    setBusy(true);
    const r = await run();
    setBusy(false);
    if (!r.ok) { toast("error", r.error); return; }
    setData(r.data);
    toast("success", done);
  };

  return (
    <div className="ag-menu-wrap" ref={box}>
      <button type="button" data-testid="ag-template-chip" data-state={data.state}
              className={`ag-chip ag-chip-btn${chip.tone === "ok" ? " ag-chip-ok" : chip.tone === "warn" ? " ag-chip-warn" : ""}`}
              title={chip.tip} aria-label={`${chip.label}. ${chip.tip}`} aria-expanded={open} aria-haspopup="menu"
              disabled={busy} onClick={() => setOpen((v) => !v)}>
        <BookOpenText size={12} aria-hidden />
        <span className="ag-trunc">{chip.label}</span>
      </button>
      {open ? (
        <div className="ag-menu" role="menu" data-testid="ag-template-menu">
          {data.state === "suggested" && current ? (
            <GatedButton permission="agent:publish" projectId={projectId} role="menuitem"
                         data-testid="ag-template-confirm" title="Link this template"
                         onClick={() => void act(() => setAgentTemplate(projectId, actor, roleKey, current),
                                                 `Linked ${data.template?.name}`)}>
              <Check size={13} aria-hidden /> Confirm {data.template?.name}
            </GatedButton>
          ) : null}
          {others.map((c) => (
            <GatedButton key={c.templateId} permission="agent:publish" projectId={projectId} role="menuitem"
                         data-testid={`ag-template-pick-${c.templateId}`} title={c.divisionLabel || undefined}
                         onClick={() => void act(() => setAgentTemplate(projectId, actor, roleKey, c.templateId),
                                                 `Linked ${c.name}`)}>
              <Swap size={13} aria-hidden /> Change to {c.name}
            </GatedButton>
          ))}
          {data.template ? (
            <GatedButton permission="agent:publish" projectId={projectId} role="menuitem" data-tone="danger"
                         data-testid="ag-template-unlink" title="BOSS will not link a template again on its own"
                         onClick={() => void act(() => unlinkAgentTemplate(projectId, actor, roleKey), "Template unlinked")}>
              <LinkBreak size={13} aria-hidden /> Unlink
            </GatedButton>
          ) : null}
          {!data.template && !others.length ? (
            <span className="ag-muted" style={{ padding: "7px 10px" }} data-testid="ag-template-empty">{chip.tip}</span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
