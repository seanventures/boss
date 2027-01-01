"use client";
/** The regulation / version / status filter row, shared by the register and the report. */
import type { Filters, RowStatus } from "../lib/api/types";
import { ROW_STATUS } from "../lib/format";

export function FilterBar({ value, onChange, regulations }: {
  value: Filters;
  onChange: (f: Filters) => void;
  regulations: { regulation: string; version: string }[];
}) {
  const regs = [...new Set(regulations.map((r) => r.regulation))];
  const versions = regulations.filter((r) => !value.regulation || r.regulation === value.regulation).map((r) => r.version);
  return (
    <form className="ra-filters" role="search" aria-label="Filter obligations" onSubmit={(e) => e.preventDefault()}>
      <label>
        <span>Regulation</span>
        <select value={value.regulation ?? ""} onChange={(e) => onChange({ ...value, regulation: e.target.value || undefined, version: undefined })}>
          <option value="">All</option>
          {regs.map((r) => <option key={r} value={r}>{r}</option>)}
        </select>
      </label>
      <label>
        <span>Version</span>
        <select value={value.version ?? ""} onChange={(e) => onChange({ ...value, version: e.target.value || undefined })}>
          <option value="">All</option>
          {[...new Set(versions)].map((v) => <option key={v} value={v}>{v}</option>)}
        </select>
      </label>
      <label>
        <span>Status</span>
        <select value={value.status ?? ""} onChange={(e) => onChange({ ...value, status: (e.target.value || undefined) as RowStatus | undefined })}>
          <option value="">All</option>
          {(Object.keys(ROW_STATUS) as RowStatus[]).map((s) => <option key={s} value={s}>{ROW_STATUS[s].label}</option>)}
        </select>
      </label>
    </form>
  );
}
