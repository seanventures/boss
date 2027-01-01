"use client";
import type { ReactNode } from "react";

import { useApp } from "../lib/app-context";

const NAV = [
  { href: "/", label: "Queue", tip: "Alert queue" },
  { href: "/dashboard", label: "Dashboard", tip: "Volumes, aging, SLA and outcomes" },
  { href: "/qa", label: "QA", tip: "QA sampling and reviews" },
];

export function Shell({ active, children }: { active: string; children: ReactNode }) {
  const { me, config } = useApp();
  const roleNames = me.roles.map((r) => config.role_names[r] ?? r).join(", ");
  return (
    <>
      <a className="cm-skip" href="#main">Skip to content</a>
      <header className="cm-top">
        <div className="cm-brand">
          {config.branding.logo_url
            ? <img src={config.branding.logo_url} alt="" className="cm-logo" />
            : <span className="cm-logo cm-logo-mark" aria-hidden="true" />}
          <span className="cm-org">{config.branding.org_name}</span>
          <span className="cm-product">Cases</span>
        </div>
        <nav aria-label="Main" className="cm-nav">
          {NAV.map((n) => (
            <a key={n.href} href={n.href} title={n.tip} aria-current={active === n.href ? "page" : undefined}>{n.label}</a>
          ))}
        </nav>
        <div className="cm-me" title={roleNames}>
          <span className="cm-me-name">{me.display_name}</span>
          <span className="cm-me-roles">{roleNames}</span>
        </div>
        <form method="post" action="/session">
          <input type="hidden" name="signout" value="1" />
          <button type="submit" className="cm-btn cm-btn-ghost">Sign out</button>
        </form>
      </header>
      <main id="main" className="cm-main">{children}</main>
    </>
  );
}
