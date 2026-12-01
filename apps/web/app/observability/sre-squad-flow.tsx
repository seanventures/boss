"use client";

/**
 * Ambient AI SRE Incident Squad Flow Chart (BOSSAPP-910).
 *
 * Standing Design Rule: visibility is a DIAGRAM, not text.
 * First thing on screen is a clean left-to-right flow chart:
 *   Alert -> Squad -> RCA & Learning -> Agreement / Dissent / Needs you -> Resolution -> Outcome
 *
 * - Every node label is strictly <= 4 words.
 * - Problem type, outcome, Needs you, cost, and autonomy level are compact badges.
 * - Dissent renders as a dashed red split-arrow branch.
 * - Human decisions render as an amber "Needs you" node with one action button.
 * - Evidence, rationale, thread, receipts, postmortem, and hardening items open on click
 *   in a detail panel — zero paragraphs on the canvas, tokens-only CSS, zero inline styles.
 */
import React, { useMemo, useState } from "react";

export interface SreFlowActionButton {
  label: string;
  action: string;
  decision_id: string;
}

export interface SreFlowDetail {
  title?: string;
  summary?: string;
  rationale?: string;
  evidence?: Array<Record<string, unknown>>;
  thread?: Array<{ seat?: string; party?: string; kind?: string; summary?: string; at?: string }>;
  receipts?: Array<{
    receipt_id?: string;
    dedupe_key?: string;
    provider?: string;
    action?: string;
    operation?: string;
    summary?: string;
    status?: string;
  }>;
  dissent?: Array<{ seat?: string; party?: string; stance?: string; reason?: string; named_risk?: string }>;
  rollback_plan?: {
    action?: string;
    target_service?: string;
    environment?: string;
    revert_to_ref?: string;
    previous_ref?: string;
    verification_steps?: string[];
  };
  postmortem?: {
    postmortem_id?: string;
    root_cause?: string;
    mitigation_summary?: string;
    verification_summary?: string;
    kg_precedent_id?: string;
  } | null;
  hardening_items?: Array<{
    item_id?: string;
    title?: string;
    category?: string;
    priority?: string;
    rationale?: string;
  }>;
}

export interface SreFlowNode {
  id: string;
  type: "signal" | "squad" | "agent" | "learning" | "action" | "decision" | "needs_you" | "person" | "run" | "outcome" | string;
  label: string;
  stage: number;
  tone?: "neutral" | "amber" | "green" | "red" | "accent" | string;
  seat?: string | null;
  role?: string | null;
  badges?: string[];
  action_button?: SreFlowActionButton | null;
  detail?: SreFlowDetail;
}

export interface SreFlowEdge {
  id: string;
  from: string;
  to: string;
  kind: string;
  label: string;
  dissent?: boolean;
  detail?: SreFlowDetail;
}

export interface SreFlowBadges {
  problem_type: string;
  outcome: string;
  needs_you: boolean;
  dissent?: boolean;
  cost_usd?: number;
  autonomy_level: string;
  environment?: string;
  service?: string;
}

export interface SreFlowDiagram {
  incident_id: string;
  nodes: SreFlowNode[];
  edges: SreFlowEdge[];
  badges: SreFlowBadges;
}

const STAGE_TITLES: Record<number, string> = {
  0: "Signal",
  1: "Who acted",
  2: "What they did",
  3: "Agreement",
  4: "Resolution",
  5: "Outcome",
};

const OUTCOME_LABELS: Record<string, { label: string; tone: string }> = {
  resolved: { label: "Resolved", tone: "green" },
  needs_you: { label: "Needs you", tone: "amber" },
  reverted_and_escalated: { label: "Undone & escalated", tone: "red" },
  rate_limited: { label: "Rate limited", tone: "red" },
  in_progress: { label: "Running", tone: "accent" },
  held: { label: "Held", tone: "amber" },
};

/** Enforce the standing <= 4 words node label budget at render time. */
export function clampFourWords(text: string): string {
  const words = String(text || "").trim().split(/\s+/).filter(Boolean);
  return words.length ? words.slice(0, 4).join(" ") : "Step";
}

function formatCost(costUsd?: number): string | null {
  if (typeof costUsd !== "number" || !Number.isFinite(costUsd) || costUsd <= 0) return null;
  return `$${costUsd.toFixed(2)}`;
}

type SelectedItem =
  | { kind: "node"; id: string; title: string; detail: SreFlowDetail }
  | { kind: "edge"; id: string; title: string; detail: SreFlowDetail };

export function SreSquadFlow({
  diagram,
  onAction,
}: {
  diagram: SreFlowDiagram;
  onAction?: (button: SreFlowActionButton) => void;
}) {
  const [selected, setSelected] = useState<SelectedItem | null>(null);

  const stages = useMemo(() => {
    const grouped = new Map<number, SreFlowNode[]>();
    for (const node of diagram.nodes) {
      const s = Number.isFinite(node.stage) ? node.stage : 0;
      const list = grouped.get(s) ?? [];
      list.push(node);
      grouped.set(s, list);
    }
    return [...grouped.entries()].sort((a, b) => a[0] - b[0]);
  }, [diagram.nodes]);

  const dissentEdges = useMemo(
    () => diagram.edges.filter((e) => Boolean(e.dissent)),
    [diagram.edges],
  );

  const outcomeInfo = OUTCOME_LABELS[diagram.badges.outcome] ?? {
    label: clampFourWords(diagram.badges.outcome.replace(/_/g, " ")),
    tone: "neutral",
  };
  const costText = formatCost(diagram.badges.cost_usd);

  const selectNode = (node: SreFlowNode) => {
    setSelected({
      kind: "node",
      id: node.id,
      title: node.detail?.title || clampFourWords(node.label),
      detail: node.detail ?? {},
    });
  };

  const selectEdge = (edge: SreFlowEdge) => {
    setSelected({
      kind: "edge",
      id: edge.id,
      title: edge.detail?.title || `Dissent: ${edge.label}`,
      detail: edge.detail ?? {},
    });
  };

  return (
    <section className="sre-flow" data-testid="sre-squad-flow" aria-label="AI SRE incident squad flow">
      <header className="sre-flow-bar" data-testid="sre-flow-badges">
        {diagram.badges.service ? (
          <span className="sre-flow-service" data-copy="data">{diagram.badges.service}</span>
        ) : null}
        <span className="sre-badge" data-testid="sre-badge-problem-type">
          {diagram.badges.problem_type}
        </span>
        <span className="sre-badge" data-tone={outcomeInfo.tone} data-testid="sre-badge-outcome">
          {outcomeInfo.label}
        </span>
        {diagram.badges.needs_you ? (
          <span className="sre-badge" data-tone="amber" data-testid="sre-badge-needs-you">
            Needs you
          </span>
        ) : null}
        {diagram.badges.dissent ? (
          <span className="sre-badge" data-tone="red" data-testid="sre-badge-dissent">
            Dissent
          </span>
        ) : null}
        <span className="sre-badge" data-tone="accent" data-testid="sre-badge-autonomy">
          {diagram.badges.autonomy_level}
        </span>
        {costText ? (
          <span className="sre-badge" data-testid="sre-badge-cost">
            {costText}
          </span>
        ) : null}
      </header>

      <div className="sre-canvas" role="group" aria-label="Incident flow diagram" data-testid="sre-flow-canvas">
        {stages.map(([stageNum, stageNodes], idx) => (
          <div key={stageNum} className="sre-stage-wrap" data-stage={stageNum}>
            <div className="sre-stage-col">
              <span className="sre-stage-head">{STAGE_TITLES[stageNum] ?? `Stage ${stageNum}`}</span>
              {stageNodes.map((node) => {
                const isNeedsYou = node.type === "needs_you";
                const tone = isNeedsYou ? "amber" : (node.tone ?? "neutral");
                const shortLabel = clampFourWords(node.label);
                return (
                  <div key={node.id} className="sre-node-shell">
                    <button
                      type="button"
                      className="sre-node"
                      data-testid={isNeedsYou ? "sre-needs-you-node" : "sre-flow-node"}
                      data-node-id={node.id}
                      data-type={node.type}
                      data-tone={tone}
                      data-selected={selected?.id === node.id ? "true" : undefined}
                      onClick={() => selectNode(node)}
                    >
                      <span className="sre-node-label" data-testid="sre-node-label">
                        {shortLabel}
                      </span>
                      {node.seat ? <span className="sre-node-meta">{node.seat}</span> : null}
                      {node.badges && node.badges.length > 0 ? (
                        <span className="sre-node-chips">
                          {node.badges.slice(0, 2).map((b) => (
                            <span key={b} className="sre-chip-xs">{b}</span>
                          ))}
                        </span>
                      ) : null}
                    </button>
                    {isNeedsYou && node.action_button ? (
                      <button
                        type="button"
                        className="sre-action-btn"
                        data-testid="sre-needs-you-action"
                        onClick={() => onAction?.(node.action_button!)}
                      >
                        {clampFourWords(node.action_button.label)}
                      </button>
                    ) : null}
                  </div>
                );
              })}
            </div>
            {idx < stages.length - 1 ? (
              <svg className="sre-arrow-svg" viewBox="0 0 28 18" aria-hidden="true">
                <path className="sre-arrow-path" d="M2 9 L22 9" />
                <polygon className="sre-arrow-head" points="20,4 27,9 20,14" />
              </svg>
            ) : null}
          </div>
        ))}
      </div>

      {dissentEdges.length > 0 ? (
        <div className="sre-dissent-branch" data-testid="sre-dissent-split-arrow" data-dissent="true">
          <svg className="sre-dissent-svg" viewBox="0 0 44 24" aria-hidden="true">
            <path className="sre-dissent-line" d="M2 4 C14 4, 16 18, 36 18" />
            <polygon className="sre-dissent-head" points="34,13 42,18 34,23" />
          </svg>
          {dissentEdges.map((edge) => (
            <button
              key={edge.id}
              type="button"
              className="sre-dissent-pill"
              data-testid="sre-dissent-edge"
              data-dissent="true"
              onClick={() => selectEdge(edge)}
            >
              {clampFourWords(edge.label)}
            </button>
          ))}
        </div>
      ) : null}

      {selected ? (
        <aside className="sre-detail" data-testid="sre-detail-drawer" aria-label="Selected step details">
          <header className="sre-detail-head">
            <span className="sre-detail-title" data-testid="sre-detail-title" data-copy="data">
              {selected.title}
            </span>
            <button
              type="button"
              className="sre-detail-close"
              data-testid="sre-detail-close"
              onClick={() => setSelected(null)}
            >
              Close
            </button>
          </header>

          {selected.detail.summary ? (
            <div className="sre-detail-sec">
              <span className="sre-detail-k">Summary</span>
              <span className="sre-detail-v" data-testid="sre-detail-summary" data-copy="data">
                {selected.detail.summary}
              </span>
            </div>
          ) : null}

          {selected.detail.rationale ? (
            <div className="sre-detail-sec">
              <span className="sre-detail-k">Rationale</span>
              <span className="sre-detail-v" data-testid="sre-detail-rationale" data-copy="data">
                {selected.detail.rationale}
              </span>
            </div>
          ) : null}

          {selected.detail.rollback_plan ? (
            <div className="sre-detail-sec" data-testid="sre-detail-rollback">
              <span className="sre-detail-k">Rollback plan</span>
              <span className="sre-detail-v" data-copy="data">
                {selected.detail.rollback_plan.action} ({selected.detail.rollback_plan.target_service})
              </span>
            </div>
          ) : null}

          {selected.detail.dissent && selected.detail.dissent.length > 0 ? (
            <div className="sre-detail-sec" data-testid="sre-detail-dissent">
              <span className="sre-detail-k">Recorded dissent</span>
              <ul className="sre-detail-list">
                {selected.detail.dissent.map((d, i) => (
                  <li key={`${d.party ?? "d"}-${i}`} data-copy="data">
                    {d.seat}: {d.reason}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          {selected.detail.evidence && selected.detail.evidence.length > 0 ? (
            <div className="sre-detail-sec" data-testid="sre-detail-evidence">
              <span className="sre-detail-k">Evidence</span>
              <ul className="sre-detail-list">
                {selected.detail.evidence.map((ev, i) => (
                  <li key={i} className="sre-detail-mono" data-copy="data">
                    {JSON.stringify(ev)}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          {selected.detail.receipts && selected.detail.receipts.length > 0 ? (
            <div className="sre-detail-sec" data-testid="sre-detail-receipts">
              <span className="sre-detail-k">Receipts</span>
              <ul className="sre-detail-list">
                {selected.detail.receipts.map((r, i) => (
                  <li key={r.receipt_id ?? i} className="sre-detail-mono" data-copy="data">
                    {r.receipt_id} · {r.dedupe_key} · {r.summary ?? r.action ?? r.operation}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          {selected.detail.postmortem ? (
            <div className="sre-detail-sec" data-testid="sre-detail-postmortem">
              <span className="sre-detail-k">Postmortem</span>
              <span className="sre-detail-v" data-copy="data">
                {selected.detail.postmortem.postmortem_id} · {selected.detail.postmortem.root_cause}
              </span>
            </div>
          ) : null}

          {selected.detail.hardening_items && selected.detail.hardening_items.length > 0 ? (
            <div className="sre-detail-sec" data-testid="sre-detail-hardening">
              <span className="sre-detail-k">Hardening roadmap</span>
              <ul className="sre-detail-list">
                {selected.detail.hardening_items.map((h, i) => (
                  <li key={h.item_id ?? i} data-copy="data">
                    [{h.priority}] {h.title}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          {selected.detail.thread && selected.detail.thread.length > 0 ? (
            <div className="sre-detail-sec" data-testid="sre-detail-thread">
              <span className="sre-detail-k">Squad thread</span>
              <ul className="sre-detail-list">
                {selected.detail.thread.map((t, i) => (
                  <li key={i} data-copy="data">
                    {t.seat}: {t.summary}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </aside>
      ) : null}
    </section>
  );
}
