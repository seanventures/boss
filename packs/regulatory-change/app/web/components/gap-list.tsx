"use client";
/** The gap list (feat/p3-gaps produces the gaps): open first, each with its obligation, the control
 * it impacts, and the remediation build whose evidence links back to the obligation. */
import type { RegApi } from "../lib/api/client";
import { useLoad } from "../lib/use-load";
import { Empty, Failed, Heading, Loading } from "./ui";

const KIND = { missing_control: "Missing control", impacted_control: "Impacted control" } as const;

export function GapList({ api, onOpenControl }: { api: RegApi; onOpenControl: (id: string) => void }) {
  const gaps = useLoad(() => api.gaps(), "gaps");
  return (
    <section aria-labelledby="ra-gaps-h">
      <Heading id="ra-gaps-h">Gaps</Heading>
      {gaps.state === "loading" && <Loading what="gaps" />}
      {gaps.state === "error" && <Failed message={gaps.message} onRetry={gaps.reload} />}
      {gaps.state === "ready" && (gaps.data.items.length === 0 ? <Empty>No gaps. Every obligation has a control.</Empty> : (
        <table className="ra-table ra-cards">
          <caption className="ra-sr">Gaps from the latest rule change</caption>
          <thead><tr><th scope="col">Gap</th><th scope="col">Obligation</th><th scope="col">Kind</th><th scope="col">Control</th><th scope="col">Remediation</th><th scope="col">Status</th></tr></thead>
          <tbody>
            {gaps.data.items.map((g) => (
              <tr key={g.id}>
                <td data-label="Gap"><span className="ra-mono">{g.id}</span><div>{g.summary}</div></td>
                <td data-label="Obligation">{g.obligation ? <><span className="ra-mono">{g.obligation.citation}</span> {g.obligation.title}</> : g.obligation_id}</td>
                <td data-label="Kind">{KIND[g.kind]}</td>
                <td data-label="Control">{g.control_id
                  ? <button type="button" className="ra-link" onClick={() => onOpenControl(g.control_id!)}>{g.control_id}</button>
                  : <span className="ra-muted">None yet</span>}</td>
                <td data-label="Remediation">{g.remediation_build
                  ? <><span className="ra-mono">{g.remediation_build}</span>{g.evidence_ids.length > 0 && <div className="ra-muted">evidence {g.evidence_ids.join(", ")}</div>}</>
                  : <span className="ra-muted">Not started</span>}</td>
                <td data-label="Status"><span className={`ra-badge ra-g-${g.status}`}>{g.status}</span></td>
              </tr>
            ))}
          </tbody>
        </table>
      ))}
    </section>
  );
}
