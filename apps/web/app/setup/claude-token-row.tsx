"use client";

/**
 * CONNECT CLAUDE: PASTE YOUR TOKEN, in the Models step (engine services/claude_token_paste.py).
 *
 * For a token somebody made with `claude setup-token` (a workshop organiser, say). One masked
 * field. Connect sends it to the API, which checks it with one cheap auth call BEFORE storing
 * anything, then stores it in the vault only. The field is cleared at once and the value is
 * never shown, echoed or kept in the page. The row says what the API recorded: Working, Not
 * checked, or "Expired or revoked. Paste a new one.", with the expiry when it is known. Replace
 * pastes a new one; Remove forgets it.
 */
import React, { useState } from "react";

import { GatedButton } from "../../components/gated";
import { SetupFailure, setupWrite } from "../../lib/setup-client";
import type { ClaudeToken, SetupView } from "../../lib/setup-types";
import { SectionLabel } from "../section-label";
import { toast, useBoard } from "./parts";
import { Dot, Tip } from "./pill";

export const CLAUDE_TOKEN_LABEL = "Connect Claude: paste your token";
const TIP = "A Claude subscription token from `claude setup-token`. Stored in BOSS's secret store, never shown again.";
/** Shape only, mirrored from the server (claude_token_paste.shape_verdict) so the button can
 *  say "not a token" before a round trip. The server decides. */
const LOOKS_LIKE_TOKEN = /^sk-ant-oat\d{2}-[A-Za-z0-9_-]{40,}$/;

function expiryWords(token: ClaudeToken): string {
  if (!token.expires_at) return "Expiry not known";
  const when = new Date(token.expires_at);
  if (Number.isNaN(when.getTime())) return "Expiry not known";
  return `Until ${when.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" })}`;
}

function StateLine({ token }: { token: ClaudeToken }) {
  const tone = token.state === "working" ? "green" : token.state === "expired" ? "red" : "amber";
  const word = token.state === "working" ? "Working" : token.state === "expired" ? "Expired or revoked" : "Not checked";
  return (
    <span className="su-line" data-testid="su-claude-token-state" data-state={token.state}>
      <Dot tone={tone} />
      <strong>Claude token</strong>
      <span className="su-faint">{word}</span>
      {token.state !== "expired" ? (
        <span className="su-faint" data-testid="su-claude-token-expiry">{expiryWords(token)}</span>
      ) : null}
    </span>
  );
}

export function ClaudeTokenRow() {
  const { projectId, view, apply } = useBoard();
  const token = view.claude_token;
  const [value, setValue] = useState("");
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  if (!token) return null;
  const held = token.state !== "absent";
  const showForm = !held || open || token.state === "expired";
  const trimmed = value.trim();
  const shapeOk = LOOKS_LIKE_TOKEN.test(trimmed);

  const write = async (op: string, body: Record<string, unknown>, label: string) => {
    setBusy(true);
    try {
      const next = await setupWrite<SetupView>(projectId, op, body, { label });
      apply(next);
      return next;
    } catch (error) {
      const refusal = (error as SetupFailure).refusal;
      toast(refusal ? `${refusal.headline}. ${refusal.fix ?? ""}`.trim() : (error as Error).message || "Not saved", "error");
      return null;
    } finally { setBusy(false); }
  };
  const connect = async () => {
    const sent = trimmed;
    // Cleared before the request: the value is not kept in the page, whatever the answer.
    setValue("");
    const next = await write("claude_token", { token: sent }, "Connect");
    if (next) {
      setOpen(false);
      const state = next.claude_token?.state;
      toast(state === "working" ? "Claude connected" : "Stored, not checked yet", state === "working" ? "success" : "error");
    }
  };

  return (
    <section className="su-row su-claude-token" data-testid="su-row-claude-token" aria-label={CLAUDE_TOKEN_LABEL} id="su-claude-token">
      <div className="su-row-label"><SectionLabel as="span" tip={TIP}>{CLAUDE_TOKEN_LABEL}</SectionLabel></div>
      <div className="su-row-body su-stack">
        {held ? (
          <div className="su-line su-claude-token-held">
            <StateLine token={token} />
            <span className="su-spacer" />
            {token.state === "not_checked" ? (
              <GatedButton permission="model_provider:manage" type="button" className="su-btn su-btn-sm"
                           disabled={busy} data-testid="su-claude-token-check"
                           title="One test turn on the subscription." data-tip="One test turn on the subscription."
                           onClick={() => void write("checks", { target: "model:anthropic_claude_code" }, "Check")}>Check</GatedButton>
            ) : null}
            {token.state !== "expired" ? (
              <GatedButton permission="model_provider:manage" type="button" className="su-btn su-btn-sm"
                           disabled={busy} data-testid="su-claude-token-replace" aria-expanded={open}
                           onClick={() => setOpen((v) => !v)}>{open ? "Cancel" : "Replace"}</GatedButton>
            ) : null}
            <GatedButton permission="model_provider:manage" type="button" className="su-btn su-btn-sm"
                         disabled={busy} data-testid="su-claude-token-remove"
                         onClick={async () => {
                           if (await write("claude_token_remove", {}, "Remove")) toast("Claude token removed");
                         }}>Remove</GatedButton>
          </div>
        ) : null}
        {token.state === "expired" ? (
          <span className="su-line su-claude-token-expired" role="status" data-testid="su-claude-token-expired">
            {token.fix ?? "Expired or revoked. Paste a new one."}
          </span>
        ) : null}
        {showForm ? (
          <form className="su-line su-claude-token-form" data-testid="su-claude-token-form"
                onSubmit={(e) => { e.preventDefault(); if (shapeOk && !busy) void connect(); }}>
            <label className="su-field su-claude-token-field">
              <span className="su-field-label">Token</span>
              <input type="password" autoComplete="off" spellCheck={false} aria-label="Claude token"
                     data-testid="su-claude-token-input" value={value} placeholder="sk-ant-oat01-…"
                     title="Paste the whole token. It is never shown again."
                     onChange={(e) => setValue(e.target.value)} />
            </label>
            <GatedButton permission="model_provider:manage" type="button" className="su-btn su-btn-sm su-btn-primary"
                         disabled={busy || !shapeOk} data-testid="su-claude-token-connect"
                         onClick={() => void connect()}>
              {busy ? "Checking…" : "Connect"}
            </GatedButton>
            {trimmed && !shapeOk ? (
              <Tip tip="A Claude token starts with sk-ant-oat and is one long value." className="su-faint"
                   testid="su-claude-token-shape">Not a Claude token</Tip>
            ) : null}
          </form>
        ) : null}
      </div>
    </section>
  );
}
