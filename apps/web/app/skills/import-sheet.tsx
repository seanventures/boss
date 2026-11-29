"use client";

/**
 * Library › ⋯ › Import: a skill as a capability-bundle YAML (the same import Access and packs
 * had), or MCP servers as JSON (`{"mcpServers": {"name": {"url": …}}}`, the shape editors use).
 * Imported servers arrive unreviewed and without tokens, a token is typed in its drawer.
 */
import React, { useEffect, useState } from "react";

import { apiWrite } from "../../lib/api-write";
import { callAction } from "../../lib/call-action";
import { useGate } from "../../components/gated";
import { mcpApi } from "../../lib/kit-api";
import { importSkillAction } from "../actions";
import { showToast } from "../client-forms";
import { shortError } from "./kit-copy";
import { ModalShell } from "./overlay";
import { SourceImport } from "./skill-source-import";

type AgencySkillCard = {
  slug: string; name: string; description: string; kind: "agent" | "strategy"; path: string;
};

function AgencyLibraryImport({ projectId, actor, onImported }: {
  projectId: string; actor: string; onImported: () => void;
}) {
  const [items, setItems] = useState<AgencySkillCard[] | null>(null);
  const [kind, setKind] = useState<"all" | "agent" | "strategy">("all");
  const [search, setSearch] = useState("");
  const [busySlug, setBusySlug] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const skillGate = useGate("skill:manage");

  useEffect(() => {
    let alive = true;
    void fetch(`/v1/agent-studio/agency-skills?project_id=${encodeURIComponent(projectId)}`, { cache: "no-store" })
      .then(async (r) => {
        const body = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(body.detail ?? `Agency skills returned ${r.status}`);
        if (alive) setItems(Array.isArray(body.items) ? body.items : []);
      })
      .catch((e) => { if (alive) { setItems([]); setError(String((e as Error)?.message ?? e)); } });
    return () => { alive = false; };
  }, [projectId]);

  const install = async (card: AgencySkillCard) => {
    setBusySlug(card.slug); setError(null);
    try {
      const r = await apiWrite(`/v1/agent-studio/agency-skills/${encodeURIComponent(card.slug)}/install`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: projectId, actor }),
      });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(body.detail ?? `Install returned ${r.status}`);
      showToast("success", `Installed ${card.name}`);
      onImported();
    } catch (e) {
      setError(String((e as Error)?.message ?? e));
    } finally {
      setBusySlug(null);
    }
  };

  const q = search.trim().toLowerCase();
  const visible = (items ?? []).filter((it) => {
    if (kind !== "all" && it.kind !== kind) return false;
    if (!q) return true;
    return `${it.name} ${it.description} ${it.slug}`.toLowerCase().includes(q);
  });

  return (
    <div data-testid="kit-agency-library">
      <div style={{ display: "flex", gap: 8, marginBottom: 8 }}>
        <input type="search" placeholder="Find an Agency playbook" aria-label="Find an Agency playbook"
               data-testid="kit-agency-search" value={search} onChange={(e) => setSearch(e.target.value)}
               style={{ flex: 1 }} />
        <select aria-label="Filter playbook kind" data-testid="kit-agency-kind"
                value={kind} onChange={(e) => setKind(e.target.value as "all" | "agent" | "strategy")}>
          <option value="all">All ({(items ?? []).length})</option>
          <option value="agent">Agent playbooks</option>
          <option value="strategy">Strategy playbooks</option>
        </select>
      </div>
      {error ? <div className="kit-err" role="alert">{shortError(error)}</div> : null}
      {items === null ? <p className="detail">Loading…</p> : null}
      <ul style={{ listStyle: "none", margin: 0, padding: 0, maxHeight: 320, overflowY: "auto", display: "grid", gap: 6 }}>
        {visible.slice(0, 60).map((it) => (
          <li key={it.slug} data-testid={`kit-agency-item-${it.slug}`}
              style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
            <div style={{ minWidth: 0 }}>
              <div><b>{it.name}</b> <span className="detail">{it.kind}</span></div>
              <div className="detail" style={{ fontSize: 12 }}>{it.description}</div>
            </div>
            <button type="button" className="kit-btn" disabled={busySlug !== null} {...skillGate.props}
                    onClick={skillGate.guard(() => void install(it))}>
              {busySlug === it.slug ? "Installing…" : "Install"}{skillGate.sr}
            </button>
          </li>
        ))}
      </ul>
      {items && visible.length === 0 ? <p className="detail">No matching Agency playbooks</p> : null}
    </div>
  );
}

export function ImportSheet({ projectId, actor, onClose, onImported }: {
  projectId: string; actor: string; onClose: () => void; onImported: () => void;
}) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [mode, setMode] = useState<"paste" | "source" | "agency">("paste");
  // Pre-greyed (P1-18): an mcpServers JSON registers servers; anything else imports a skill.
  const skillGate = useGate("skill:manage");
  // Adding an MCP server is POST /v1/mcp/servers: mcp_server:review (apps/api main.py register_mcp).
  const mcpGate = useGate("mcp_server:review");
  const gate = text.trim().startsWith("{") ? mcpGate : skillGate;

  const run = async () => {
    setBusy(true); setError(null);
    const body = text.trim();
    try {
      if (body.startsWith("{")) {
        const parsed = JSON.parse(body) as { mcpServers?: Record<string, { url?: string; risk_tier?: number }> };
        const entries = Object.entries(parsed.mcpServers ?? {});
        if (!entries.length) throw new Error("No mcpServers in that JSON");
        for (const [name, spec] of entries) {
          const r = await mcpApi.register(projectId, actor, { name, url: String(spec.url ?? ""),
                                                             risk_tier: Number(spec.risk_tier ?? 1) });
          if (!r.ok) throw new Error(`${name}: ${r.error}`);
        }
        showToast("success", `Saved, ${entries.length} servers`);
      } else {
        const form = new FormData();
        form.set("project_id", projectId); form.set("actor", actor); form.set("yaml", body);
        const result = await callAction(importSkillAction, undefined, "skill:manage")(form);
        if (!result.ok) throw new Error(result.error ?? "Import failed");
        showToast("success", "Saved");
      }
      onImported();
    } catch (e) {
      setError(String((e as Error)?.message ?? e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <ModalShell label="Import" testId="kit-import" onClose={onClose}>
        <header className="kit-modal-head">
          <h3 data-tip="A skill YAML bundle, or MCP servers as JSON">Import</h3>
          <button type="button" className="kit-icon-btn" aria-label="Close" onClick={onClose}>×</button>
        </header>
        <div className="kit-tabs" role="tablist" aria-label="Import from" data-testid="kit-import-mode">
          <button type="button" role="tab" className="kit-tab" aria-selected={mode === "paste"}
                  data-testid="kit-import-mode-paste" onClick={() => setMode("paste")}>Paste</button>
          <button type="button" role="tab" className="kit-tab" aria-selected={mode === "source"}
                  data-tip="GitHub, skills.sh, a URL, or a Codex or Claude skill folder, pinned and kept in sync"
                  data-testid="kit-import-mode-source" onClick={() => setMode("source")}>From a source</button>
          <button type="button" role="tab" className="kit-tab" aria-selected={mode === "agency"}
                  data-tip="299 rebuilt BOSS-governed Agency playbooks ready to install with zero spend"
                  data-testid="kit-import-mode-agency" onClick={() => setMode("agency")}>Agency library</button>
        </div>
        {mode === "source" ? (
          <SourceImport projectId={projectId} actor={actor} onImported={onImported} />
        ) : mode === "agency" ? (
          <AgencyLibraryImport projectId={projectId} actor={actor} onImported={onImported} />
        ) : (<>
        <textarea rows={10} value={text} spellCheck={false} aria-label="YAML or JSON" data-testid="kit-import-text"
                  placeholder={'format: boss.capability-bundle/v1\n…  or  {"mcpServers": {…}}'}
                  onChange={(e) => setText(e.target.value)} />
        {error ? <div className="kit-err" role="alert" data-tip={error}>{shortError(error)}</div> : null}
        <footer className="kit-modal-foot">
          <button type="button" className="kit-btn kit-btn-primary" disabled={busy || !text.trim()} {...gate.props}
                  data-testid="kit-import-run" onClick={gate.guard(() => void run())}>Import{gate.sr}</button>
        </footer>
        </>)}
    </ModalShell>
  );
}
