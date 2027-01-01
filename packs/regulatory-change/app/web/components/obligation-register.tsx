"use client";
/** The obligation register: every obligation with its controls and status, filterable. */
import { useState } from "react";

import type { RegApi } from "../lib/api/client";
import type { Filters } from "../lib/api/types";
import { useLoad } from "../lib/use-load";
import { FilterBar } from "./filters";
import { Empty, Failed, Heading, Loading, StatusBadge } from "./ui";

export function ObligationRegister({ api, onOpenControl }: { api: RegApi; onOpenControl: (id: string) => void }) {
  const [filters, setFilters] = useState<Filters>({});
  const reg = useLoad(() => api.register(filters), JSON.stringify(filters));
  return (
    <section aria-labelledby="ra-register-h">
      <Heading id="ra-register-h">Obligations</Heading>
      {reg.state === "loading" && <Loading what="obligations" />}
      {reg.state === "error" && <Failed message={reg.message} onRetry={reg.reload} />}
      {reg.state === "ready" && (
        <>
          <FilterBar value={filters} onChange={setFilters} regulations={reg.data.regulations} />
          <p className="ra-summary" aria-live="polite">
            {reg.data.rows.length} shown · {reg.data.summary.by_status.gap} gap · {reg.data.summary.by_status.overdue} overdue · {reg.data.summary.by_status.attested} attested
          </p>
          {reg.data.rows.length === 0 ? <Empty>No obligation matches these filters.</Empty> : (
            <table className="ra-table ra-cards">
              <caption className="ra-sr">Obligation register</caption>
              <thead>
                <tr><th scope="col">Citation</th><th scope="col">Obligation</th><th scope="col">Version</th><th scope="col">Controls</th><th scope="col">Status</th></tr>
              </thead>
              <tbody>
                {reg.data.rows.map((r) => (
                  <tr key={r.obligation.id}>
                    <td data-label="Citation"><span className="ra-mono">{r.obligation.citation}</span></td>
                    <td data-label="Obligation">
                      {r.obligation.title}
                      {r.obligation.status !== "active" && <span className={`ra-tag ra-tag-${r.obligation.status}`}>{r.obligation.status}</span>}
                    </td>
                    <td data-label="Version">{r.obligation.regulation} {r.obligation.version}</td>
                    <td data-label="Controls">
                      {r.controls.length === 0 ? <span className="ra-muted">None</span> : (
                        <ul className="ra-inline">
                          {r.controls.map((c) => (
                            <li key={c.control.id}>
                              <button type="button" className="ra-link" onClick={() => onOpenControl(c.control.id)}
                                aria-label={`Open control ${c.control.id} ${c.control.name}`}>{c.control.id}</button>
                            </li>
                          ))}
                        </ul>
                      )}
                    </td>
                    <td data-label="Status"><StatusBadge status={r.status} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </>
      )}
    </section>
  );
}
