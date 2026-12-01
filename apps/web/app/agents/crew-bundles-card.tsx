"use client";

/**
 * Curated Agency Department Crew Bundles catalog card (BOSSAPP-1548).
 *
 * Displays flagship multi-agent Department Crew Bundles built on rebuilt
 * BOSSAPP-1543 Agency agent templates and SKILL.md playbooks, with division
 * badges, member chips, pre-wired handoff workflow steps, governance defaults,
 * and one-click receipt-idempotent installation.
 */
import React, { useEffect, useMemo, useState } from "react";

import { useGate } from "../../components/gated";
import { apiWrite } from "../../lib/api-write";

export type AgencyCrewMember = {
  template_id: string;
  name: string;
  role_title: string;
  role_key: string;
  division: string;
  responsibilities: string[];
  playbook_skills: string[];
};

export type AgencyCrewWorkflowStep = {
  id: string;
  title: string;
  kind: string;
  captain: string;
  is_gate: boolean;
  next: string[];
};

export type AgencyCrewWorkflowSummary = {
  workflow_key: string;
  name: string;
  description: string;
  derived_from_strategy: string;
  step_count: number;
  gate_count: number;
  steps: AgencyCrewWorkflowStep[];
};

export type AgencyCrewGovernanceDefaults = {
  budget_cap_cents: number;
  approval_gates: string[];
  non_destructive_default: boolean;
  require_receipt_per_effect?: boolean;
  require_budget_reservation?: boolean;
};

export type AgencyCrewBundle = {
  id: string;
  version: string;
  name: string;
  division: string;
  tagline: string;
  estimated_setup_seconds: number;
  member_count: number;
  members: AgencyCrewMember[];
  skills: string[];
  skill_count: number;
  strategy_playbooks: string[];
  workflow_summary: AgencyCrewWorkflowSummary;
  governance_defaults: AgencyCrewGovernanceDefaults;
};

export type AgencyCrewInstallReceipt = {
  bundle_id: string;
  version: string;
  name: string;
  division: string;
  project_id: string;
  status: string;
  duplicate: boolean;
  receipt_id: string;
  dedupe_key: string;
  agent_count: number;
  skill_count: number;
  workflow?: {
    workflow_definition_id: string;
    workflow_version_id: string;
    workflow_key: string;
    name: string;
    duplicate?: boolean;
  } | null;
};

export type CrewBundlesCardProps = {
  projectId: string;
  actor?: string;
  initialBundles?: AgencyCrewBundle[];
  onInstalled?: (receipt: AgencyCrewInstallReceipt) => void;
};

const DIVISION_STYLE: Record<string, { label: string; bg: string; fg: string; border: string }> = {
  security: {
    label: "Security",
    bg: "rgba(239, 68, 68, 0.12)",
    fg: "#f87171",
    border: "rgba(239, 68, 68, 0.35)",
  },
  engineering: {
    label: "Engineering",
    bg: "rgba(59, 130, 246, 0.12)",
    fg: "#60a5fa",
    border: "rgba(59, 130, 246, 0.35)",
  },
  marketing: {
    label: "Marketing",
    bg: "rgba(249, 115, 22, 0.12)",
    fg: "#fb923c",
    border: "rgba(249, 115, 22, 0.35)",
  },
  finance: {
    label: "Finance",
    bg: "rgba(34, 197, 94, 0.12)",
    fg: "#4ade80",
    border: "rgba(34, 197, 94, 0.35)",
  },
};

function divisionTone(division: string) {
  const key = division.trim().toLowerCase();
  return (
    DIVISION_STYLE[key] ?? {
      label: division.replace(/[-_]/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()),
      bg: "rgba(99, 102, 241, 0.12)",
      fg: "#a5b4fc",
      border: "rgba(99, 102, 241, 0.35)",
    }
  );
}

function formatBudgetCap(cents: number): string {
  const dollars = cents / 100;
  return Number.isInteger(dollars) ? `$${dollars}` : `$${dollars.toFixed(2)}`;
}

export function CrewBundlesCard({
  projectId,
  actor = "vp_agents",
  initialBundles,
  onInstalled,
}: CrewBundlesCardProps): React.ReactElement {
  const [bundles, setBundles] = useState<AgencyCrewBundle[] | null>(
    initialBundles ?? null
  );
  const [divisionFilter, setDivisionFilter] = useState<string>("all");
  const [loading, setLoading] = useState<boolean>(!initialBundles);
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [receiptsByBundle, setReceiptsByBundle] = useState<
    Record<string, AgencyCrewInstallReceipt>
  >({});

  const publishGate = useGate("agent:publish", projectId);

  useEffect(() => {
    if (initialBundles) {
      setBundles(initialBundles);
      setLoading(false);
      return;
    }
    let active = true;
    setLoading(true);
    setError(null);
    void fetch("/v1/agency-crews", { cache: "no-store" })
      .then(async (res) => {
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
          throw new Error(body.detail ?? `Crew catalog returned ${res.status}`);
        }
        if (active) {
          setBundles(Array.isArray(body.items) ? body.items : []);
        }
      })
      .catch((err) => {
        if (active) {
          setBundles([]);
          setError(String((err as Error)?.message ?? err));
        }
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [initialBundles]);

  const divisions = useMemo(() => {
    const unique = new Set<string>();
    for (const bundle of bundles ?? []) {
      if (bundle.division) unique.add(bundle.division);
    }
    return Array.from(unique).sort();
  }, [bundles]);

  const visibleBundles = useMemo(() => {
    const list = bundles ?? [];
    if (divisionFilter === "all") return list;
    return list.filter((item) => item.division === divisionFilter);
  }, [bundles, divisionFilter]);

  const handleInstall = async (bundle: AgencyCrewBundle) => {
    setBusyId(bundle.id);
    setError(null);
    try {
      const response = await apiWrite(
        `/v1/agency-crews/${encodeURIComponent(bundle.id)}/install`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ project_id: projectId, actor }),
        }
      );
      const body = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(body.detail ?? `Install returned ${response.status}`);
      }
      const receipt = body as AgencyCrewInstallReceipt;
      setReceiptsByBundle((prev) => ({ ...prev, [bundle.id]: receipt }));
      onInstalled?.(receipt);
    } catch (err) {
      setError(String((err as Error)?.message ?? err));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <section
      data-testid="agency-crew-bundles-card"
      aria-label="Curated Agency Department Crew Bundles"
      style={{
        background: "var(--surface, #11141a)",
        border: "1px solid var(--border, #262c36)",
        borderRadius: "var(--r-lg, 12px)",
        padding: "1.125rem 1.25rem",
        display: "grid",
        gap: "1rem",
      }}
    >
      <header
        style={{
          display: "flex",
          flexWrap: "wrap",
          justifyContent: "space-between",
          alignItems: "flex-start",
          gap: "0.75rem",
        }}
      >
        <div>
          <p
            style={{
              margin: 0,
              fontFamily: "var(--mono, monospace)",
              fontSize: "0.72rem",
              letterSpacing: "0.08em",
              textTransform: "uppercase",
              color: "var(--muted, #8b95a7)",
            }}
          >
            Agency Department Crews
          </p>
          <h2
            style={{
              margin: "0.2rem 0 0",
              fontSize: "1.125rem",
              fontWeight: 600,
              letterSpacing: "-0.01em",
            }}
          >
            One-Click Governed Crew Bundles
          </h2>
          <p
            style={{
              margin: "0.25rem 0 0",
              fontSize: "0.85rem",
              color: "var(--muted, #8b95a7)",
            }}
          >
            Pre-wired multi-agent departments backed by rebuilt Agency templates,
            SKILL.md playbooks, approval gates, and receipted idempotent install.
          </p>
        </div>

        <div
          role="tablist"
          aria-label="Filter crew bundles by division"
          style={{ display: "flex", flexWrap: "wrap", gap: "0.375rem" }}
        >
          <button
            type="button"
            role="tab"
            aria-selected={divisionFilter === "all"}
            data-testid="crew-filter-all"
            onClick={() => setDivisionFilter("all")}
            style={{
              padding: "0.3rem 0.65rem",
              borderRadius: "999px",
              border: "1px solid var(--border, #2a313d)",
              background:
                divisionFilter === "all"
                  ? "var(--accent-soft, rgba(99,102,241,0.18))"
                  : "transparent",
              color: "inherit",
              fontSize: "0.78rem",
              fontWeight: 500,
              cursor: "pointer",
            }}
          >
            All ({(bundles ?? []).length})
          </button>
          {divisions.map((div) => {
            const tone = divisionTone(div);
            const active = divisionFilter === div;
            return (
              <button
                key={div}
                type="button"
                role="tab"
                aria-selected={active}
                data-testid={`crew-filter-${div}`}
                onClick={() => setDivisionFilter(div)}
                style={{
                  padding: "0.3rem 0.65rem",
                  borderRadius: "999px",
                  border: `1px solid ${active ? tone.border : "var(--border, #2a313d)"}`,
                  background: active ? tone.bg : "transparent",
                  color: active ? tone.fg : "inherit",
                  fontSize: "0.78rem",
                  fontWeight: 500,
                  cursor: "pointer",
                }}
              >
                {tone.label}
              </button>
            );
          })}
        </div>
      </header>

      {error ? (
        <div
          role="alert"
          data-testid="crew-bundles-error"
          style={{
            padding: "0.625rem 0.75rem",
            borderRadius: "8px",
            border: "1px solid rgba(239, 68, 68, 0.4)",
            background: "rgba(239, 68, 68, 0.1)",
            color: "#fca5a5",
            fontSize: "0.84rem",
          }}
        >
          {error}
        </div>
      ) : null}

      {loading ? (
        <p data-testid="crew-bundles-loading" style={{ margin: 0, color: "var(--muted, #8b95a7)" }}>
          Loading curated department crews…
        </p>
      ) : visibleBundles.length === 0 ? (
        <p data-testid="crew-bundles-empty" style={{ margin: 0, color: "var(--muted, #8b95a7)" }}>
          No department crew bundles match this division filter.
        </p>
      ) : (
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(300px, 1fr))",
            gap: "0.875rem",
          }}
        >
          {visibleBundles.map((bundle) => {
            const tone = divisionTone(bundle.division);
            const installedReceipt = receiptsByBundle[bundle.id];
            const isBusy = busyId === bundle.id;
            const budgetCap = formatBudgetCap(
              bundle.governance_defaults?.budget_cap_cents ?? 0
            );
            const gateCount =
              bundle.governance_defaults?.approval_gates?.length ??
              bundle.workflow_summary.gate_count;

            return (
              <article
                key={bundle.id}
                data-testid={`crew-bundle-${bundle.id}`}
                style={{
                  background: "var(--surface-2, #161b24)",
                  border: "1px solid var(--border, #28303d)",
                  borderRadius: "10px",
                  padding: "0.95rem 1rem",
                  display: "grid",
                  gap: "0.75rem",
                  alignContent: "space-between",
                }}
              >
                <div style={{ display: "grid", gap: "0.6rem" }}>
                  <div
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      gap: "0.5rem",
                    }}
                  >
                    <span
                      data-testid={`crew-division-${bundle.id}`}
                      style={{
                        display: "inline-flex",
                        alignItems: "center",
                        padding: "0.18rem 0.55rem",
                        borderRadius: "999px",
                        fontSize: "0.72rem",
                        fontWeight: 600,
                        letterSpacing: "0.03em",
                        background: tone.bg,
                        color: tone.fg,
                        border: `1px solid ${tone.border}`,
                      }}
                    >
                      {tone.label}
                    </span>
                    <span
                      style={{
                        fontFamily: "var(--mono, monospace)",
                        fontSize: "0.72rem",
                        color: "var(--muted, #8b95a7)",
                      }}
                    >
                      v{bundle.version} · ~{bundle.estimated_setup_seconds}s
                    </span>
                  </div>

                  <div>
                    <h3 style={{ margin: 0, fontSize: "1rem", fontWeight: 600 }}>
                      {bundle.name}
                    </h3>
                    <p
                      style={{
                        margin: "0.25rem 0 0",
                        fontSize: "0.82rem",
                        lineHeight: 1.45,
                        color: "var(--muted, #9aa4b5)",
                      }}
                    >
                      {bundle.tagline}
                    </p>
                  </div>

                  <div>
                    <div
                      style={{
                        fontFamily: "var(--mono, monospace)",
                        fontSize: "0.68rem",
                        textTransform: "uppercase",
                        letterSpacing: "0.06em",
                        color: "var(--faint, #7a8496)",
                        marginBottom: "0.35rem",
                      }}
                    >
                      Crew Members ({bundle.member_count}) · {bundle.skill_count} Playbooks
                    </div>
                    <div style={{ display: "flex", flexWrap: "wrap", gap: "0.35rem" }}>
                      {bundle.members.map((member) => (
                        <span
                          key={member.template_id}
                          data-testid={`crew-member-${bundle.id}-${member.template_id}`}
                          title={`${member.name} (${member.role_key})`}
                          style={{
                            display: "inline-flex",
                            alignItems: "center",
                            gap: "0.25rem",
                            padding: "0.2rem 0.5rem",
                            borderRadius: "6px",
                            fontSize: "0.75rem",
                            background: "var(--surface, #11141a)",
                            border: "1px solid var(--border, #28303d)",
                          }}
                        >
                          <span>{member.role_title}</span>
                        </span>
                      ))}
                    </div>
                  </div>

                  <div>
                    <div
                      style={{
                        fontFamily: "var(--mono, monospace)",
                        fontSize: "0.68rem",
                        textTransform: "uppercase",
                        letterSpacing: "0.06em",
                        color: "var(--faint, #7a8496)",
                        marginBottom: "0.35rem",
                      }}
                    >
                      Handoff Workflow · {bundle.workflow_summary.step_count} steps
                    </div>
                    <ol
                      data-testid={`crew-workflow-${bundle.id}`}
                      style={{
                        listStyle: "none",
                        margin: 0,
                        padding: 0,
                        display: "flex",
                        flexWrap: "wrap",
                        alignItems: "center",
                        gap: "0.3rem",
                      }}
                    >
                      {bundle.workflow_summary.steps.map((step, index) => (
                        <li
                          key={step.id}
                          style={{ display: "inline-flex", alignItems: "center", gap: "0.3rem" }}
                        >
                          <span
                            style={{
                              padding: "0.18rem 0.45rem",
                              borderRadius: "5px",
                              fontSize: "0.72rem",
                              fontWeight: step.is_gate ? 600 : 500,
                              border: step.is_gate
                                ? "1px solid rgba(245, 158, 11, 0.45)"
                                : "1px solid var(--border, #28303d)",
                              background: step.is_gate
                                ? "rgba(245, 158, 11, 0.14)"
                                : "var(--surface, #11141a)",
                              color: step.is_gate ? "#fbbf24" : "inherit",
                            }}
                          >
                            {step.is_gate ? `Gate: ${step.title}` : step.title}
                          </span>
                          {index < bundle.workflow_summary.steps.length - 1 ? (
                            <span aria-hidden="true" style={{ color: "var(--faint, #64748b)" }}>
                              →
                            </span>
                          ) : null}
                        </li>
                      ))}
                    </ol>
                  </div>
                </div>

                <footer
                  style={{
                    borderTop: "1px solid var(--border, #252c38)",
                    paddingTop: "0.65rem",
                    display: "grid",
                    gap: "0.55rem",
                  }}
                >
                  <div
                    data-testid={`crew-governance-${bundle.id}`}
                    style={{
                      display: "flex",
                      flexWrap: "wrap",
                      gap: "0.5rem",
                      fontFamily: "var(--mono, monospace)",
                      fontSize: "0.72rem",
                      color: "var(--muted, #8b95a7)",
                    }}
                  >
                    <span>Budget cap {budgetCap}</span>
                    <span>·</span>
                    <span>
                      {gateCount} approval {gateCount === 1 ? "gate" : "gates"}
                    </span>
                    <span>·</span>
                    <span>
                      {bundle.governance_defaults?.non_destructive_default
                        ? "Non-destructive default"
                        : "Custom write policy"}
                    </span>
                  </div>

                  <div
                    style={{
                      display: "flex",
                      flexWrap: "wrap",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: "0.5rem",
                    }}
                  >
                    {installedReceipt ? (
                      <div
                        data-testid={`crew-installed-badge-${bundle.id}`}
                        style={{
                          display: "inline-flex",
                          flexWrap: "wrap",
                          alignItems: "center",
                          gap: "0.45rem",
                          padding: "0.3rem 0.6rem",
                          borderRadius: "7px",
                          background: "rgba(34, 197, 94, 0.12)",
                          border: "1px solid rgba(34, 197, 94, 0.35)",
                          color: "#4ade80",
                          fontSize: "0.76rem",
                          fontWeight: 600,
                        }}
                      >
                        <span>
                          {installedReceipt.duplicate ? "Already Installed" : "Installed"}
                        </span>
                        <code
                          data-testid={`crew-receipt-id-${bundle.id}`}
                          style={{
                            fontFamily: "var(--mono, monospace)",
                            fontSize: "0.72rem",
                            fontWeight: 500,
                          }}
                        >
                          {installedReceipt.receipt_id}
                        </code>
                      </div>
                    ) : (
                      <span
                        style={{
                          fontSize: "0.75rem",
                          color: "var(--faint, #7a8496)",
                        }}
                      >
                        Zero spend · receipted idempotent install
                      </span>
                    )}

                    <button
                      type="button"
                      data-testid={`crew-install-btn-${bundle.id}`}
                      disabled={isBusy}
                      {...publishGate.props}
                      onClick={publishGate.guard(() => {
                        void handleInstall(bundle);
                      })}
                      style={{
                        padding: "0.42rem 0.85rem",
                        borderRadius: "7px",
                        border: "1px solid rgba(99, 102, 241, 0.45)",
                        background: installedReceipt
                          ? "transparent"
                          : "rgba(99, 102, 241, 0.22)",
                        color: "inherit",
                        fontSize: "0.8rem",
                        fontWeight: 600,
                        cursor: isBusy ? "wait" : "pointer",
                      }}
                    >
                      {isBusy
                        ? "Installing…"
                        : installedReceipt
                          ? "Re-verify Crew"
                          : "Install Crew"}
                      {publishGate.sr}
                    </button>
                  </div>
                </footer>
              </article>
            );
          })}
        </div>
      )}
    </section>
  );
}

export default CrewBundlesCard;
