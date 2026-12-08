"use client";

/**
 * Unified Run Inspector for ANY BOSS run kind: workflow, build, meeting, or deploy (BOSSAPP-1517).
 *
 * Renders one consistent timeline view fed by `GET /v1/runs/{run_id}/inspect`:
 *   - Run header with kind badge, status, duration, and cost summary
 *   - Step timeline with attempts, retries, writer provenance, inline waits, output previews, and errors
 *   - Waits section (hooks, approvals, timers, concurrency waits)
 *   - Receipts section (effect, resource, and cost receipts with dedupe keys)
 *   - Cost breakdown formatted from `cost_usd_micros`
 */
import React from "react";
import { tidyIds } from "../../lib/work-links";

export type RunKind = "workflow" | "build" | "meeting" | "deploy" | string;

export type InspectedAttempt = {
  attempt: number;
  status: string;
  started_at?: string | null;
  completed_at?: string | null;
  duration_ms?: number | null;
  error?: string | null;
  provenance?: string | null;
  backoff_seconds?: number;
  cost_usd_micros?: number;
  output_preview?: string | null;
};

export type InspectedWait = {
  wait_id: string;
  wait_kind: string;
  step_id: string;
  status: string;
  reason?: string | null;
  waiting_on?: string | null;
  started_at?: string | null;
  resolved_at?: string | null;
  expires_at?: string | null;
};

export type InspectedStep = {
  step_id: string;
  step_name?: string | null;
  kind: string;
  status: string;
  attempt: number;
  max_attempts: number;
  retries: number;
  attempts?: InspectedAttempt[];
  waits?: InspectedWait[];
  provenance?: string | null;
  output_preview?: string | null;
  cost_usd_micros?: number;
  started_at?: string | null;
  completed_at?: string | null;
  duration_ms?: number | null;
  error?: string | null;
};

export type InspectedReceipt = {
  receipt_id: string;
  kind: string;
  dedupe_key: string;
  effect_kind: string;
  status: string;
  provider_ref?: string | null;
  cost_usd_micros?: number | null;
  created_at?: string | null;
};

export type UnifiedRunSummary = {
  total_steps: number;
  completed_steps: number;
  failed_steps: number;
  waiting_steps: number;
  total_retries: number;
  active_waits: number;
  receipt_count: number;
};

export type UnifiedRunInspection = {
  run_id: string;
  project_id?: string;
  run_kind: RunKind;
  title?: string | null;
  status: string;
  started_at?: string | null;
  completed_at?: string | null;
  duration_ms?: number | null;
  cost_usd_micros: number;
  steps: InspectedStep[];
  waits: InspectedWait[];
  receipts: InspectedReceipt[];
  summary?: UnifiedRunSummary;
};

const KIND_LABELS: Record<string, string> = {
  workflow: "Workflow",
  build: "Build",
  meeting: "Meeting",
  deploy: "Deploy",
};

export function runKindLabel(kind: RunKind): string {
  const key = String(kind || "").toLowerCase();
  return KIND_LABELS[key] || (key ? key.charAt(0).toUpperCase() + key.slice(1) : "Run");
}

export function formatCostUsd(micros: number | null | undefined): string {
  const n = typeof micros === "number" && Number.isFinite(micros) ? Math.max(0, micros) : 0;
  const usd = n / 1_000_000;
  if (usd === 0) return "$0.00";
  if (usd < 0.01) return `$${usd.toFixed(4)}`;
  return `$${usd.toFixed(2)}`;
}

export function formatDurationMs(ms: number | null | undefined): string {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const secs = ms / 1000;
  if (secs < 60) return `${secs.toFixed(1)}s`;
  const mins = Math.floor(secs / 60);
  const rem = Math.round(secs % 60);
  return rem ? `${mins}m ${rem}s` : `${mins}m`;
}

function statusTone(status: string): "ok" | "bad" | "warn" | "neutral" {
  const s = String(status || "").toLowerCase();
  if (["succeeded", "completed", "approved", "received", "live", "deployed", "healthy", "recorded"].includes(s)) {
    return "ok";
  }
  if (["failed", "deadlettered", "rejected", "expired", "error", "unhealthy"].includes(s)) {
    return "bad";
  }
  if (["waiting", "running", "blocked", "paused", "in_progress", "awaiting_approval"].includes(s)) {
    return "warn";
  }
  return "neutral";
}

export function RunInspector({
  data,
  onSelectStep,
}: {
  data: UnifiedRunInspection;
  onSelectStep?: (step: InspectedStep) => void;
}) {
  const steps = data.steps || [];
  const waits = data.waits || [];
  const receipts = data.receipts || [];
  const totalRetries =
    data.summary?.total_retries ??
    steps.reduce((acc, s) => acc + Math.max(0, Number(s.retries || 0)), 0);
  const activeWaits =
    data.summary?.active_waits ??
    waits.filter((w) => String(w.status || "").toLowerCase() === "waiting").length;
  const pricedSteps = steps.filter((s) => (s.cost_usd_micros ?? 0) > 0);

  return (
    <article
      className="wf-run-inspector"
      data-testid="unified-run-inspector"
      data-run-kind={data.run_kind}
      data-run-status={data.status}
      aria-label={`${runKindLabel(data.run_kind)} run inspector for ${data.run_id}`}
    >
      <header className="wf-ri-head" data-testid="ri-header">
        <div className="wf-row">
          <span className="wf-chip" data-testid="ri-run-kind">
            {runKindLabel(data.run_kind)}
          </span>
          <h2 className="wf-ri-title" data-testid="ri-title">
            {data.title || data.run_id}
          </h2>
          <span
            className="wf-chip"
            data-testid="ri-status"
            data-tone={statusTone(data.status)}
          >
            {data.status}
          </span>
        </div>
        <div className="wf-row wf-faint">
          <code className="wf-mono" data-testid="ri-run-id">
            {data.run_id}
          </code>
          <span data-testid="ri-duration">Duration: {formatDurationMs(data.duration_ms)}</span>
          <span data-testid="ri-cost">Cost: {formatCostUsd(data.cost_usd_micros)}</span>
          <span data-testid="ri-retry-total">
            Retries: {totalRetries}
          </span>
          {activeWaits > 0 ? (
            <span className="wf-amber" data-testid="ri-active-waits">
              {activeWaits} active {activeWaits === 1 ? "wait" : "waits"}
            </span>
          ) : null}
        </div>
      </header>

      <section className="wf-ri-section" data-testid="ri-steps-section" aria-label="Step timeline">
        <header className="wf-row">
          <h3>Steps</h3>
          <span className="wf-faint" data-testid="ri-steps-count">
            {steps.length} {steps.length === 1 ? "step" : "steps"}
          </span>
        </header>
        {steps.length === 0 ? (
          <p className="wf-faint" data-testid="ri-steps-empty">
            No steps recorded yet.
          </p>
        ) : (
          <ol className="wf-ri-step-list">
            {steps.map((step) => {
              const attempts = step.attempts || [];
              const stepWaits = step.waits || [];
              const hasRetries = Number(step.retries || 0) > 0;
              return (
                <li
                  key={step.step_id}
                  className="wf-ri-step"
                  data-testid="ri-step"
                  data-step-id={step.step_id}
                  data-status={step.status}
                  onClick={onSelectStep ? () => onSelectStep(step) : undefined}
                >
                  <div className="wf-row">
                    <strong data-testid="ri-step-name">
                      {step.step_name || step.step_id}
                    </strong>
                    <code className="wf-mono wf-faint" data-testid="ri-step-id">
                      {step.step_id}
                    </code>
                    <span className="wf-chip wf-chip-ro" data-testid="ri-step-kind">
                      {step.kind}
                    </span>
                    <span
                      className="wf-chip"
                      data-testid="ri-step-status"
                      data-tone={statusTone(step.status)}
                    >
                      {step.status}
                    </span>
                    <span className="wf-faint" data-testid="ri-step-attempts">
                      attempt {step.attempt}/{step.max_attempts}
                    </span>
                    {hasRetries ? (
                      <span className="wf-chip" data-amber="" data-testid="ri-step-retries">
                        {step.retries} {step.retries === 1 ? "retry" : "retries"}
                      </span>
                    ) : null}
                    {(step.cost_usd_micros ?? 0) > 0 ? (
                      <span className="wf-faint" data-testid="ri-step-cost">
                        {formatCostUsd(step.cost_usd_micros)}
                      </span>
                    ) : null}
                    {step.duration_ms != null ? (
                      <span className="wf-faint" data-testid="ri-step-duration">
                        {formatDurationMs(step.duration_ms)}
                      </span>
                    ) : null}
                  </div>

                  {step.provenance ? (
                    <div className="wf-faint">
                      <code className="wf-mono" data-testid="ri-step-provenance">
                        {step.provenance}
                      </code>
                    </div>
                  ) : null}

                  {step.output_preview ? (
                    <p className="wf-ri-preview" data-testid="ri-step-preview">
                      {step.output_preview}
                    </p>
                  ) : null}

                  {step.error ? (
                    <p className="wf-red" data-testid="ri-step-error">
                      {tidyIds(step.error)}
                    </p>
                  ) : null}

                  {attempts.length > 1 ? (
                    <ul className="wf-ri-attempts" data-testid="ri-step-attempt-history">
                      {attempts.map((att) => (
                        <li key={`${step.step_id}#${att.attempt}`} data-testid="ri-attempt-row">
                          <span>#{att.attempt}</span> <span>{att.status}</span>
                          {att.error ? <span className="wf-red"> — {att.error}</span> : null}
                        </li>
                      ))}
                    </ul>
                  ) : null}

                  {stepWaits.length > 0 ? (
                    <ul className="wf-ri-inline-waits" data-testid="ri-step-waits">
                      {stepWaits.map((w) => (
                        <li key={w.wait_id} className="wf-chip" data-amber="">
                          {w.wait_kind}: {w.status}
                          {w.waiting_on ? ` (${w.waiting_on})` : ""}
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </li>
              );
            })}
          </ol>
        )}
      </section>

      <section className="wf-ri-section" data-testid="ri-waits-section" aria-label="Waits">
        <header className="wf-row">
          <h3>Waits</h3>
          <span className="wf-faint" data-testid="ri-waits-count">
            {waits.length}
          </span>
        </header>
        {waits.length === 0 ? (
          <p className="wf-faint" data-testid="ri-waits-empty">
            No waits recorded.
          </p>
        ) : (
          <ul className="wf-ri-wait-list">
            {waits.map((w) => (
              <li
                key={w.wait_id}
                data-testid="ri-wait"
                data-wait-kind={w.wait_kind}
                data-wait-status={w.status}
              >
                <span className="wf-chip">{w.wait_kind}</span>{" "}
                <code className="wf-mono">{w.step_id}</code>{" "}
                <span className="wf-chip" data-tone={statusTone(w.status)}>
                  {w.status}
                </span>
                {w.waiting_on ? <span> · waiting on {w.waiting_on}</span> : null}
                {w.reason ? <span> · {w.reason}</span> : null}
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="wf-ri-section" data-testid="ri-receipts-section" aria-label="Receipts">
        <header className="wf-row">
          <h3>Receipts</h3>
          <span className="wf-faint" data-testid="ri-receipts-count">
            {receipts.length}
          </span>
        </header>
        {receipts.length === 0 ? (
          <p className="wf-faint" data-testid="ri-receipts-empty">
            No receipts recorded.
          </p>
        ) : (
          <ul className="wf-ri-receipt-list">
            {receipts.map((r) => (
              <li key={`${r.kind}:${r.receipt_id}`} data-testid="ri-receipt">
                <code className="wf-mono">{r.receipt_id}</code>{" "}
                <span className="wf-chip wf-chip-ro">{r.effect_kind}</span>{" "}
                <span className="wf-chip" data-tone={statusTone(r.status)}>
                  {r.status}
                </span>{" "}
                <code className="wf-mono wf-faint">{r.dedupe_key}</code>
                {r.cost_usd_micros != null && r.cost_usd_micros > 0 ? (
                  <span> · {formatCostUsd(r.cost_usd_micros)}</span>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="wf-ri-section" data-testid="ri-cost-section" aria-label="Cost summary">
        <header className="wf-row">
          <h3>Cost</h3>
          <strong data-testid="ri-cost-total">{formatCostUsd(data.cost_usd_micros)}</strong>
        </header>
        {pricedSteps.length > 0 ? (
          <dl className="wf-ri-cost-breakdown" data-testid="ri-cost-breakdown">
            {pricedSteps.map((s) => (
              <div key={s.step_id} className="wf-row">
                <dt>{s.step_name || s.step_id}</dt>
                <dd>{formatCostUsd(s.cost_usd_micros)}</dd>
              </div>
            ))}
          </dl>
        ) : (
          <p className="wf-faint" data-testid="ri-cost-note">
            Total recorded run spend: {formatCostUsd(data.cost_usd_micros)}
          </p>
        )}
      </section>
    </article>
  );
}
