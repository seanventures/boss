"use client";

/**
 * SIGNALS (DESIGN §5, §9): the signal sets tasks watch, each imported from a Grafana dashboard
 * (panels → signals with a kind, a direction and a detector set) and re-importable as a diff.
 */
import React from "react";
import { Plus } from "@phosphor-icons/react";

import { Empty } from "../infra/kit";
import { Btn } from "./kit";

export function SignalsTab({ onNew }: { projectId: string; onNew: () => void }) {
  return (
    <div className="vg-col" data-testid="vg-signals">
      <Empty testId="vg-signals-empty">
        <div className="vg-col" style={{ alignItems: "flex-start" }}>
          <b>No signal sets yet.</b>
          <span>Import any Grafana dashboard: BOSS reads its panels, queries, units and <span className="vg-mono">$region</span> variable,
            proposes a kind and direction for each panel, and you confirm them as chips.</span>
          <Btn icon={Plus} primary permission="workflow:create" testId="vg-signals-new" onClick={onNew}>Import a dashboard</Btn>
        </div>
      </Empty>
    </div>
  );
}
