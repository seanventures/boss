"use client";
/** The regulator-ready report: obligation -> control -> implementation -> evidence -> attestation,
 * with the completeness check on top and JSON / PDF exports of exactly what is filtered. */
import { useState } from "react";

import type { RegApi } from "../lib/api/client";
import type { Completeness, Filters } from "../lib/api/types";
import { fmtDate, shortHash } from "../lib/format";
import { useLoad } from "../lib/use-load";
import { FilterBar } from "./filters";
import { AttBadge, Empty, Failed, Heading, Loading, StatusBadge, Tip } from "./ui";

type ListKey = "unmapped_obligations" | "open_gaps" | "controls_without_owner" | "controls_without_evidence" | "controls_with_open_exception" | "controls_without_current_attestation";
const CHECKS: [ListKey, string][] = [
  ["unmapped_obligations", "Obligations with no control"],
  ["open_gaps", "Open gaps"],
  ["controls_without_owner", "Controls with no owner"],
  ["controls_without_evidence", "Controls with no evidence"],
  ["controls_with_open_exception", "Controls with an open exception"],
  ["controls_without_current_attestation", "Controls not attested for the last period"],
];

export function ReportView({ api }: { api: RegApi }) {
  const [filters, setFilters] = useState<Filters>({});
  const rep = useLoad(() => api.report(filters), JSON.stringify(filters));
  const regs = useLoad(() => api.register({}), "regs");
  return (
    <section aria-labelledby="ra-report-h">
      <Heading id="ra-report-h">Report</Heading>
      <FilterBar value={filters} onChange={setFilters} regulations={regs.state === "ready" ? regs.data.regulations : []} />
      <div className="ra-actions">
        <a className="ra-btn" href={api.exportUrl("json", filters)} download>Export JSON</a>
        <a className="ra-btn" href={api.exportUrl("pdf", filters)} download>Export PDF</a>
        <a className="ra-btn" href={api.exportUrl("csv", filters)} download>Export CSV</a>
      </div>
      {rep.state === "loading" && <Loading what="the report" />}
      {rep.state === "error" && <Failed message={rep.message} onRetry={rep.reload} />}
      {rep.state === "ready" && (() => {
        const r = rep.data;
        const c = r.completeness;
        return (
          <>
            <div className={`ra-complete ${c.complete ? "ra-complete-ok" : "ra-complete-no"}`} role="status">
              <strong>{c.complete ? "Complete" : "Not complete"}</strong>
              <span> · {c.obligations_listed} of {c.obligations_in_scope} obligations shown · as of {fmtDate(r.as_of)}</span>
              <Tip text={`Content SHA-256 ${r.content_sha256}`}><span className="ra-mono"> {shortHash(r.content_sha256)}</span></Tip>
            </div>
            {!c.complete && (
              <ul className="ra-list ra-checks">
                {CHECKS.filter(([k]) => (c as Completeness)[k].length > 0).map(([k, label]) => (
                  <li key={k}><strong>{label}:</strong> {c[k].join(", ")}</li>
                ))}
              </ul>
            )}
            {r.rows.length === 0 ? <Empty>No obligation matches these filters.</Empty> : r.rows.map((row) => (
              <article key={row.obligation.id} className="ra-report-row" aria-labelledby={`ra-rr-${row.obligation.id}`}>
                <h2 id={`ra-rr-${row.obligation.id}`} className="ra-rr-title">
                  <span className="ra-mono">{row.obligation.citation}</span> {row.obligation.title} <StatusBadge status={row.status} />
                </h2>
                <p className="ra-muted">{row.obligation.regulation} {row.obligation.version} · {row.obligation.status}</p>
                {row.controls.length === 0 && <p className="ra-err">No control implements this obligation.</p>}
                {row.controls.map((e) => (
                  <div key={e.control.id} className="ra-chain">
                    <div><span className="ra-step">Control</span> {e.control.id} {e.control.name} <span className="ra-muted">owner {e.owner_id ?? "none"}</span></div>
                    <div><span className="ra-step">Implementation</span> {e.implementations.map((i) => `${i.kind}: ${i.ref}`).join("; ") || "none"}</div>
                    <div><span className="ra-step">Evidence</span> {e.evidence.map((v) => v.title).join("; ") || "none"}</div>
                    <div><span className="ra-step">Attestation</span>{" "}
                      {e.attestation ? <>
                        {e.attestation.period} <AttBadge status={e.attestation.status} /> signed {e.attestation.signer_id ?? "–"}
                        {e.attestation.checker_id && <> · checked {e.attestation.checker_id}</>}
                      </> : "none"} <StatusBadge status={e.status} />
                    </div>
                  </div>
                ))}
                {row.gaps.map((g) => (
                  <p key={g.id} className="ra-muted">Gap {g.id} ({g.status}): {g.summary}{g.remediation_build ? ` · build ${g.remediation_build}` : ""}</p>
                ))}
              </article>
            ))}
          </>
        );
      })()}
    </section>
  );
}
