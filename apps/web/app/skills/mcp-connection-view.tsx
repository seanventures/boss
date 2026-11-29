"use client";

import React from "react";
import { Books, Browser, UsersThree, SlidersHorizontal, Wrench, TreeStructure, HardDrives, CaretRight, ChartLineUp, GitBranch, PlugsConnected, TerminalWindow, Ticket, X } from "@phosphor-icons/react";
import type { McpInventoryEntry } from "../../lib/kit-api";
import { Section } from "./ability-drawer";
import { DrawerShell } from "./overlay";
import { TIP } from "./kit-copy";
import "./mcp-drawer.css";

export function sourceName(source: string) { return ({ codex: "Codex", claude: "Claude Code" } as Record<string,string>)[source] ?? source; }
export function transport(row: McpInventoryEntry) {
  const kind = row.properties?.kind;
  if (kind === "stdio" || row.state === "needs_runtime") return "Local process · stdio";
  if (kind === "https") return "Remote · HTTPS";
  return kind === "unsupported" ? "Client-specific transport" : "Workstation configuration";
}
export function serviceIcon(name: string) {
  if (/confluence|wiki/.test(name)) return Books;
  if (/jira|ticket/.test(name)) return Ticket;
  if (/grafana|metric/.test(name)) return ChartLineUp;
  if (/devops|deploy|bitbucket|code-review/.test(name)) return GitBranch;
  if (/computer|cua/.test(name)) return Browser;
  if (/repl|gateway/.test(name)) return TerminalWindow;
  return PlugsConnected;
}

export function McpConnectionRow({ name, metadata, status, selected, onOpen, testId, tip }: {
  name: string; metadata: React.ReactNode; status: React.ReactNode; selected: boolean; onOpen: () => void; testId?: string; tip?: string;
}) {
  const Icon = serviceIcon(name);
  return <li><button type="button" className="mcp-import-row" aria-haspopup="dialog" aria-pressed={selected}
    data-testid={testId} data-tip={tip} onClick={onOpen}>
    <span className="mcp-import-icon"><Icon size={19} aria-hidden="true"/></span>
    <span className="mcp-import-name"><strong>{name}</strong><small>{metadata}</small></span>
    {status}<CaretRight size={14} aria-hidden="true"/>
  </button></li>;
}

function InventoryProperties({ row }: { row: McpInventoryEntry }) {
  return <dl className="mcp-import-props">
    <dt>Source</dt><dd>{sourceName(row.source)} · {row.name}</dd>
    <dt>Transport</dt><dd>{transport(row)}</dd>
    {row.properties?.launcher && <><dt>Launcher</dt><dd><code>{row.properties.launcher}</code></dd></>}
    {row.properties?.auth && <><dt>Authentication</dt><dd>{row.properties.auth === "oauth" ? "Personal OAuth" : "Personal bearer token"}</dd></>}
    {row.properties?.url && <><dt>Endpoint</dt><dd>{row.properties.url}</dd></>}
    {!!row.properties?.runtime_tools?.length && <><dt>Configured tools</dt><dd>{row.properties.runtime_tools.join(", ")}</dd></>}
  </dl>;
}

type Content = React.ReactNode;

export function McpConnectionView({ name, description, registrationName, imported, status, origin, actions, onClose,
  account, settings, tools, agents, usage, children }: {
  name: string; description?: string; registrationName?: string; imported?: McpInventoryEntry;
  status: Content; origin: Content; actions?: Content; onClose: () => void;
  account: Content; settings: Content; tools: Content; agents: Content; usage: Content; children?: Content;
}) {
  const Icon = serviceIcon(name);
  return <DrawerShell label={name} testId="kit-mcp-drawer" onClose={onClose}>
    <header className="kit-drawer-head">
      <div className="mcp-heading">
        <Icon size={24} aria-hidden="true"/>
        <div><span className="mcp-eyebrow">MCP connection</span>
          <h3 className="kit-drawer-title" data-tip={description} data-user-text>{name}</h3>
        </div>
      </div>
      <div className="mcp-heading-status">{status}{origin}</div>
      {actions}
      <button type="button" className="kit-icon-btn mcp-close" aria-label="Close" onClick={onClose}><X size={16}/></button>
    </header>
    <div className="kit-drawer-body">
      <Section id="account" label="Account & access" tip="Choose whose credentials tools use">{account}</Section>
      <div className="mcp-disclosures">
        {([
          ["tools", "Tools", Wrench, tools],
          ["agents", "Agents", UsersThree, agents],
          ["connection", "Server settings", SlidersHorizontal, settings],
          ["used", "Used in", TreeStructure, usage],
        ] as const).map(([id, label, Symbol, content]) => (
          <details key={id} data-testid={`kit-section-${id}`} className="mcp-setting-group" open={label === "Server settings" && imported && !imported.server_id ? true : undefined}>
            <summary><Symbol size={18} aria-hidden="true"/>{label}<CaretRight size={15} aria-hidden="true"/></summary>
            <div className="mcp-setting-content">{content}</div>
          </details>
        ))}
        {imported && <details className="mcp-setting-group">
          <summary><HardDrives size={18} aria-hidden="true"/>Import properties<CaretRight size={15} aria-hidden="true"/></summary>
          <div className="mcp-setting-content"><InventoryProperties row={imported}/>
            {registrationName && registrationName !== name && <dl className="mcp-import-props"><dt>BOSS connection</dt><dd>{registrationName}</dd></dl>}
          </div>
        </details>}
      </div>
      {children}
    </div>
  </DrawerShell>;
}
