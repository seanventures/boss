"use client";

/**
 * Step output chunk list with per-chunk writer provenance badges (BOSSAPP-1541).
 *
 * Every output chunk persisted by BOSS carries `writer_provenance` in the canonical
 * `principal:step:id#attempt` shape plus `writer_principal`. Showing the writer on
 * each chunk makes it immediately visible which run/capability/agent produced each
 * line of output where provenance matters.
 */
import React from "react";

export type StepOutputStream = "stdout" | "stderr" | "event" | string;

export type StepOutputChunk = {
  id: string;
  seq: number;
  attempt: number;
  stream: StepOutputStream;
  content: string;
  writer_provenance: string;
  writer_principal: string;
  created_at?: string | null;
};

export type ParsedWriterProvenance = {
  principal: string;
  stepId: string | null;
  attempt: number | null;
  raw: string;
};

/**
 * Parse canonical `principal:step:id#attempt` provenance while tolerating principals
 * that themselves contain colons (e.g. `agent:coder:step:write#2`).
 */
export function parseWriterProvenance(
  provenance: string,
  fallbackPrincipal?: string,
): ParsedWriterProvenance {
  const raw = String(provenance || "").trim();
  const match = raw.match(/^(.*):step:([^#]+)#(\d+)$/);
  if (match) {
    const [, principal, stepId, attemptStr] = match;
    return {
      principal: principal || String(fallbackPrincipal || "unknown"),
      stepId,
      attempt: Number.parseInt(attemptStr, 10),
      raw,
    };
  }
  return {
    principal: String(fallbackPrincipal || raw || "unknown"),
    stepId: null,
    attempt: null,
    raw: raw || String(fallbackPrincipal || "unknown"),
  };
}

export function StepOutputChunks({
  chunks,
  emptyLabel = "No output recorded",
  title = "Output stream",
}: {
  chunks: StepOutputChunk[];
  emptyLabel?: string;
  title?: string;
}) {
  if (!chunks.length) {
    return (
      <section className="wf-step-sec wf-step-chunks" data-testid="dw-step-output-chunks" aria-label={title}>
        <header className="wf-step-sec-head">
          <span className="area-name">{title}</span>
        </header>
        <span className="wf-step-empty">{emptyLabel}</span>
      </section>
    );
  }

  return (
    <section className="wf-step-sec wf-step-chunks" data-testid="dw-step-output-chunks" aria-label={title}>
      <header className="wf-step-sec-head">
        <span className="area-name">{title}</span>
        <span className="wf-step-chunks-count" data-testid="dw-step-output-chunks-count">
          {chunks.length} {chunks.length === 1 ? "chunk" : "chunks"}
        </span>
      </header>
      <ol className="wf-step-chunk-list">
        {chunks.map((chunk) => {
          const parsed = parseWriterProvenance(chunk.writer_provenance, chunk.writer_principal);
          const principalLabel = chunk.writer_principal || parsed.principal;
          const provenanceText = chunk.writer_provenance || parsed.raw;
          return (
            <li
              key={chunk.id}
              className="wf-step-chunk-row"
              data-stream={chunk.stream}
              data-attempt={chunk.attempt}
              data-testid="dw-step-output-chunk"
            >
              <div className="wf-step-chunk-meta">
                <span
                  className="wf-step-chunk-writer"
                  data-testid="dw-step-output-writer"
                  data-principal={principalLabel}
                  data-provenance={provenanceText}
                  title={`Written by ${provenanceText}`}
                >
                  {principalLabel}
                </span>
                <code
                  className="wf-step-chunk-provenance"
                  data-testid="dw-step-output-provenance"
                >
                  {provenanceText}
                </code>
                <span className="wf-step-chunk-stream" data-testid="dw-step-output-stream">
                  {chunk.stream}
                </span>
              </div>
              <pre className="wf-step-chunk-content" data-testid="dw-step-output-content">
                {chunk.content}
              </pre>
            </li>
          );
        })}
      </ol>
    </section>
  );
}
