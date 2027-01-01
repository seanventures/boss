"use client";
/** The pack's shell: one nav, five views. The register, inbox, gaps and report are tabs; a control
 * opens from any of them. After a navigation focus moves to the new view's heading, so a screen
 * reader hears the change (not on first load: the page's own focus order starts at the skip link). */
import { useEffect, useRef, useState } from "react";

import type { RegApi } from "../lib/api/client";
import { useLoad } from "../lib/use-load";
import { AttestationInbox } from "./attestation-inbox";
import { ControlDetailView } from "./control-detail";
import { GapList } from "./gap-list";
import { ObligationRegister } from "./obligation-register";
import { ReportView } from "./report-view";
import { Failed, Loading } from "./ui";

export type View = "register" | "inbox" | "gaps" | "report";
const NAV: { view: View; label: string; tip: string }[] = [
  { view: "inbox", label: "Inbox", tip: "What you have to attest or review" },
  { view: "register", label: "Obligations", tip: "The obligation register" },
  { view: "gaps", label: "Gaps", tip: "Gaps from rule changes" },
  { view: "report", label: "Report", tip: "The regulator-ready report and exports" },
];

export function RegChangeApp({ api, initial = "inbox", today }: { api: RegApi; initial?: View; today?: Date }) {
  const me = useLoad(() => api.me(), "me");
  const [view, setView] = useState<View>(initial);
  const [control, setControl] = useState<string | null>(null);
  const main = useRef<HTMLElement>(null);
  const navigated = useRef(false);

  // After a navigation (not on first load), focus the new view's heading.
  useEffect(() => {
    if (!navigated.current) return;
    main.current?.querySelector<HTMLElement>("h1")?.focus();
  }, [view, control]);

  if (me.state === "loading") return <Loading what="your profile" />;
  if (me.state === "error") return <Failed message={me.message} onRetry={me.reload} />;
  const open = (id: string) => { navigated.current = true; setControl(id); };

  return (
    <div className="ra-app">
      <a className="ra-skip" href="#ra-main">Skip to content</a>
      <header className="ra-top">
        <span className="ra-product">Regulatory change</span>
        <nav aria-label="Main" className="ra-nav">
          {NAV.map((n) => (
            <button key={n.view} type="button" title={n.tip}
              aria-current={view === n.view && !control ? "page" : undefined}
              onClick={() => { navigated.current = true; setControl(null); setView(n.view); }}>{n.label}</button>
          ))}
        </nav>
        <span className="ra-me" title={me.data.roles.join(", ")}>{me.data.display_name}</span>
      </header>
      <main id="ra-main" ref={main} className="ra-main">
        {control
          ? <ControlDetailView api={api} controlId={control} canAssign={me.data.can_assign} onBack={() => { navigated.current = true; setControl(null); }} />
          : view === "register" ? <ObligationRegister api={api} onOpenControl={open} />
          : view === "inbox" ? <AttestationInbox api={api} onOpenControl={open} today={today} />
          : view === "gaps" ? <GapList api={api} onOpenControl={open} />
          : <ReportView api={api} />}
      </main>
    </div>
  );
}
