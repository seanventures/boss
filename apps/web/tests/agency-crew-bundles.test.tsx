// @vitest-environment happy-dom
/**
 * Curated Agency Department Crew Bundles UI tests (BOSSAPP-1548).
 *
 * Verifies:
 * - CrewBundlesCard renders all 4 flagship Department Crew Bundles with division
 *   badges, member chips, pre-wired handoff workflow steps, and governance defaults.
 * - Division filter pills narrow the catalog cleanly.
 * - Clicking Install Crew posts to POST /v1/agency-crews/{bundle_id}/install,
 *   renders the installed receipt badge, and supports idempotent re-verify.
 * - API error responses surface cleanly in an alert banner.
 */
import { readFileSync } from "node:fs";
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CrewBundlesCard, type AgencyCrewBundle } from "../app/agents/crew-bundles-card";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const MOCK_BUNDLES: AgencyCrewBundle[] = [
  {
    id: "enterprise_security_crew",
    version: "1.0.0",
    name: "Enterprise Security Crew",
    division: "security",
    tagline: "AppSec, threat modeling, compliance audit, and security sign-off.",
    estimated_setup_seconds: 20,
    member_count: 4,
    members: [
      {
        template_id: "agency_security_architect",
        name: "Security Architect",
        role_title: "Threat Modeling & Security Architect",
        role_key: "chief_architect",
        division: "security",
        responsibilities: ["STRIDE threat models"],
        playbook_skills: ["agency-security-architect", "agency-strategy-phase-4-hardening"],
      },
      {
        template_id: "agency_security_appsec_engineer",
        name: "Application Security Engineer",
        role_title: "Application Security Engineer",
        role_key: "security_reviewer",
        division: "security",
        responsibilities: ["Audit application code"],
        playbook_skills: ["agency-security-appsec-engineer"],
      },
      {
        template_id: "agency_security_compliance_auditor",
        name: "Compliance Auditor",
        role_title: "Compliance & Audit Specialist",
        role_key: "compliance_analyst",
        division: "security",
        responsibilities: ["SOC 2 / ISO 27001 mapping"],
        playbook_skills: ["agency-security-compliance-auditor"],
      },
      {
        template_id: "agency_security_senior_secops",
        name: "Senior SecOps Engineer",
        role_title: "Security Review & SecOps Gatekeeper",
        role_key: "security_reviewer",
        division: "security",
        responsibilities: ["Final security sign-off brief"],
        playbook_skills: ["agency-security-senior-secops", "agency-strategy-handoff-templates"],
      },
    ],
    skills: [
      "agency-security-architect",
      "agency-security-appsec-engineer",
      "agency-security-compliance-auditor",
      "agency-security-senior-secops",
      "agency-strategy-phase-4-hardening",
    ],
    skill_count: 5,
    strategy_playbooks: ["agency-strategy-phase-4-hardening"],
    workflow_summary: {
      workflow_key: "crew_enterprise_security_handoff",
      name: "Enterprise Security Handoff Workflow",
      description: "Threat model -> audit -> remediation PR -> sign-off gate.",
      derived_from_strategy: "agency-strategy-phase-4-hardening",
      step_count: 4,
      gate_count: 1,
      steps: [
        { id: "threat_model", title: "Threat Model", kind: "capability", captain: "chief_architect", is_gate: false, next: ["code_infra_audit"] },
        { id: "code_infra_audit", title: "Code & Infra Audit", kind: "capability", captain: "security_reviewer", is_gate: false, next: ["remediation_pr"] },
        { id: "remediation_pr", title: "Remediation PR Proposal", kind: "capability", captain: "security_reviewer", is_gate: false, next: ["security_signoff_gate"] },
        { id: "security_signoff_gate", title: "Security Sign-Off Gate", kind: "decision", captain: "human", is_gate: true, next: [] },
      ],
    },
    governance_defaults: {
      budget_cap_cents: 25000,
      approval_gates: ["security_signoff_gate"],
      non_destructive_default: true,
    },
  },
  {
    id: "sre_reliability_crew",
    version: "1.0.0",
    name: "SRE & Reliability Crew",
    division: "engineering",
    tagline: "Triage, RCA, staging mitigation, approval gate, and postmortem.",
    estimated_setup_seconds: 20,
    member_count: 4,
    members: [
      {
        template_id: "agency_engineering_incident_response_commander",
        name: "Incident Response Commander",
        role_title: "Incident Commander",
        role_key: "incident_commander",
        division: "engineering",
        responsibilities: ["Lead SEV1-SEV4 triage"],
        playbook_skills: ["agency-engineering-incident-response-commander"],
      },
      {
        template_id: "agency_engineering_sre",
        name: "SRE (Site Reliability Engineer)",
        role_title: "Reliability & Observability Engineer",
        role_key: "sre",
        division: "engineering",
        responsibilities: ["SLO & observability RCA"],
        playbook_skills: ["agency-engineering-sre"],
      },
      {
        template_id: "agency_support_infrastructure_maintainer",
        name: "Infrastructure Maintainer",
        role_title: "Infrastructure Maintainer",
        role_key: "infra_steward",
        division: "support",
        responsibilities: ["Staging mitigation"],
        playbook_skills: ["agency-support-infrastructure-maintainer"],
      },
      {
        template_id: "agency_project_management_meeting_notes_specialist",
        name: "Meeting Notes Specialist",
        role_title: "Postmortem Scribe",
        role_key: "archivist",
        division: "project-management",
        responsibilities: ["Blameless postmortem"],
        playbook_skills: ["agency-project-management-meeting-notes-specialist"],
      },
    ],
    skills: ["agency-engineering-incident-response-commander", "agency-engineering-sre"],
    skill_count: 2,
    strategy_playbooks: ["agency-strategy-scenario-incident-response"],
    workflow_summary: {
      workflow_key: "crew_sre_reliability_handoff",
      name: "SRE & Reliability Handoff Workflow",
      description: "Triage -> RCA -> mitigation -> gate -> postmortem.",
      derived_from_strategy: "agency-strategy-scenario-incident-response",
      step_count: 3,
      gate_count: 1,
      steps: [
        { id: "incident_triage", title: "Incident Triage", kind: "capability", captain: "incident_commander", is_gate: false, next: ["mitigation_approval_gate"] },
        { id: "mitigation_approval_gate", title: "Mitigation Approval Gate", kind: "decision", captain: "human", is_gate: true, next: ["blameless_postmortem"] },
        { id: "blameless_postmortem", title: "Blameless Postmortem", kind: "capability", captain: "archivist", is_gate: false, next: [] },
      ],
    },
    governance_defaults: {
      budget_cap_cents: 20000,
      approval_gates: ["mitigation_approval_gate"],
      non_destructive_default: true,
    },
  },
  {
    id: "launch_growth_crew",
    version: "1.0.0",
    name: "Launch & Growth Crew",
    division: "marketing",
    tagline: "Positioning brief, launch assets, experiment plan, and review gate.",
    estimated_setup_seconds: 18,
    member_count: 4,
    members: [
      {
        template_id: "agency_product_manager",
        name: "Product Manager",
        role_title: "Product Strategist",
        role_key: "pm",
        division: "product",
        responsibilities: ["Positioning brief"],
        playbook_skills: ["agency-product-manager"],
      },
      {
        template_id: "agency_marketing_growth_hacker",
        name: "Growth Hacker",
        role_title: "Growth Marketer",
        role_key: "pm",
        division: "marketing",
        responsibilities: ["Acquisition loops"],
        playbook_skills: ["agency-marketing-growth-hacker"],
      },
      {
        template_id: "agency_engineering_technical_writer",
        name: "Technical Writer",
        role_title: "Technical Writer",
        role_key: "docs_writer",
        division: "engineering",
        responsibilities: ["Launch docs"],
        playbook_skills: ["agency-engineering-technical-writer"],
      },
      {
        template_id: "agency_project_management_experiment_tracker",
        name: "Experiment Tracker",
        role_title: "Analytics & Experimentation Specialist",
        role_key: "program_manager",
        division: "project-management",
        responsibilities: ["Experiment guardrails"],
        playbook_skills: ["agency-project-management-experiment-tracker"],
      },
    ],
    skills: ["agency-product-manager", "agency-marketing-growth-hacker"],
    skill_count: 2,
    strategy_playbooks: ["agency-strategy-phase-5-launch"],
    workflow_summary: {
      workflow_key: "crew_launch_growth_handoff",
      name: "Launch & Growth Handoff Workflow",
      description: "Positioning -> assets -> experiments -> review gate.",
      derived_from_strategy: "agency-strategy-phase-5-launch",
      step_count: 2,
      gate_count: 1,
      steps: [
        { id: "positioning_brief", title: "Positioning Brief", kind: "capability", captain: "pm", is_gate: false, next: ["launch_review_gate"] },
        { id: "launch_review_gate", title: "Launch Review Gate", kind: "decision", captain: "human", is_gate: true, next: [] },
      ],
    },
    governance_defaults: {
      budget_cap_cents: 15000,
      approval_gates: ["launch_review_gate"],
      non_destructive_default: true,
    },
  },
  {
    id: "finops_governance_crew",
    version: "1.0.0",
    name: "FinOps & Governance Crew",
    division: "finance",
    tagline: "Spend audit, optimization proposals, budget gate, and executive scorecard.",
    estimated_setup_seconds: 18,
    member_count: 4,
    members: [
      {
        template_id: "agency_support_finance_tracker",
        name: "Finance Tracker",
        role_title: "FinOps Analyst",
        role_key: "finops_sentinel",
        division: "support",
        responsibilities: ["Budget variance"],
        playbook_skills: ["agency-support-finance-tracker"],
      },
      {
        template_id: "agency_engineering_finops_engineer",
        name: "FinOps Engineer",
        role_title: "Cost Optimization Engineer",
        role_key: "finops_sentinel",
        division: "engineering",
        responsibilities: ["SLO-safe rightsizing"],
        playbook_skills: ["agency-engineering-finops-engineer"],
      },
      {
        template_id: "agency_support_legal_compliance_checker",
        name: "Legal Compliance Checker",
        role_title: "Governance Auditor",
        role_key: "compliance_officer",
        division: "support",
        responsibilities: ["Governance audit"],
        playbook_skills: ["agency-support-legal-compliance-checker"],
      },
      {
        template_id: "agency_support_executive_summary_generator",
        name: "Executive Summary Generator",
        role_title: "Executive Reporter",
        role_key: "chief_of_staff",
        division: "support",
        responsibilities: ["Executive scorecard"],
        playbook_skills: ["agency-support-executive-summary-generator"],
      },
    ],
    skills: ["agency-support-finance-tracker", "agency-engineering-finops-engineer"],
    skill_count: 2,
    strategy_playbooks: ["agency-strategy-executive-brief"],
    workflow_summary: {
      workflow_key: "crew_finops_governance_handoff",
      name: "FinOps & Governance Handoff Workflow",
      description: "Spend audit -> proposals -> budget gate -> scorecard.",
      derived_from_strategy: "agency-strategy-executive-brief",
      step_count: 2,
      gate_count: 1,
      steps: [
        { id: "spend_audit", title: "Spend Audit", kind: "capability", captain: "finops_sentinel", is_gate: false, next: ["budget_approval_gate"] },
        { id: "budget_approval_gate", title: "Budget Approval Gate", kind: "decision", captain: "human", is_gate: true, next: [] },
      ],
    },
    governance_defaults: {
      budget_cap_cents: 12000,
      approval_gates: ["budget_approval_gate"],
      non_destructive_default: true,
    },
  },
];

let root: Root | null = null;
let host: HTMLElement | null = null;

async function settle() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });
  }
}

const $ = (sel: string) => document.querySelector<HTMLElement>(sel);

beforeEach(() => {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  root = null;
  host = null;
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

describe("CrewBundlesCard (BOSSAPP-1548)", () => {
  it("loads and renders all 4 curated Department Crew Bundles with members, workflow steps, and governance defaults", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/v1/agency-crews") {
        return Response.json({ items: MOCK_BUNDLES, total: 4, divisions: ["engineering", "finance", "marketing", "security"] });
      }
      return Response.json({ detail: "not found" }, { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root!.render(<CrewBundlesCard projectId="proj_demo" actor="ceo" />);
    });
    await settle();

    expect($('[data-testid="crew-bundle-enterprise_security_crew"]')).not.toBeNull();
    expect($('[data-testid="crew-bundle-sre_reliability_crew"]')).not.toBeNull();
    expect($('[data-testid="crew-bundle-launch_growth_crew"]')).not.toBeNull();
    expect($('[data-testid="crew-bundle-finops_governance_crew"]')).not.toBeNull();

    expect($('[data-testid="crew-division-enterprise_security_crew"]')?.textContent).toBe("Security");
    expect($('[data-testid="crew-workflow-enterprise_security_crew"]')?.textContent).toContain("Gate: Security Sign-Off Gate");
    expect($('[data-testid="crew-governance-enterprise_security_crew"]')?.textContent).toContain("Budget cap $250");
    expect($('[data-testid="crew-member-enterprise_security_crew-agency_security_appsec_engineer"]')?.textContent).toContain(
      "Application Security Engineer"
    );
  });

  it("filters crew bundles by division tab", async () => {
    await act(async () => {
      root!.render(<CrewBundlesCard projectId="proj_demo" initialBundles={MOCK_BUNDLES} />);
    });
    await settle();

    await act(async () => {
      $('[data-testid="crew-filter-finance"]')?.click();
    });
    await settle();

    expect($('[data-testid="crew-bundle-finops_governance_crew"]')).not.toBeNull();
    expect($('[data-testid="crew-bundle-enterprise_security_crew"]')).toBeNull();
    expect($('[data-testid="crew-bundle-sre_reliability_crew"]')).toBeNull();
  });

  it("installs a crew bundle with one click and shows the receipt badge and idempotent replay state", async () => {
    let callCount = 0;
    const onInstalled = vi.fn();
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/v1/agency-crews/enterprise_security_crew/install" && init?.method === "POST") {
        callCount += 1;
        const body = JSON.parse(String(init.body ?? "{}"));
        expect(body.project_id).toBe("proj_demo");
        expect(body.actor).toBe("ceo");
        return Response.json({
          bundle_id: "enterprise_security_crew",
          version: "1.0.0",
          name: "Enterprise Security Crew",
          division: "security",
          project_id: "proj_demo",
          status: "installed",
          duplicate: callCount > 1,
          receipt_id: "rcpt_crew_sec_001",
          dedupe_key: "crew-install:proj_demo:enterprise_security_crew:1.0.0",
          agent_count: 4,
          skill_count: 5,
          workflow: {
            workflow_definition_id: "wfd_1",
            workflow_version_id: "wfv_1",
            workflow_key: "crew_enterprise_security_handoff",
            name: "Enterprise Security Handoff Workflow",
          },
        });
      }
      return Response.json({ detail: "unexpected" }, { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root!.render(
        <CrewBundlesCard
          projectId="proj_demo"
          actor="ceo"
          initialBundles={MOCK_BUNDLES}
          onInstalled={onInstalled}
        />
      );
    });
    await settle();

    await act(async () => {
      $('[data-testid="crew-install-btn-enterprise_security_crew"]')?.click();
    });
    await settle();

    expect($('[data-testid="crew-installed-badge-enterprise_security_crew"]')?.textContent).toContain("Installed");
    expect($('[data-testid="crew-receipt-id-enterprise_security_crew"]')?.textContent).toBe("rcpt_crew_sec_001");
    expect(onInstalled).toHaveBeenCalledTimes(1);

    // Re-clicking triggers idempotent verification and preserves the same receipt id
    await act(async () => {
      $('[data-testid="crew-install-btn-enterprise_security_crew"]')?.click();
    });
    await settle();

    expect($('[data-testid="crew-installed-badge-enterprise_security_crew"]')?.textContent).toContain("Already Installed");
    expect($('[data-testid="crew-receipt-id-enterprise_security_crew"]')?.textContent).toBe("rcpt_crew_sec_001");
    expect(callCount).toBe(2);
  });

  it("displays an accessible alert when install fails", async () => {
    const fetchMock = vi.fn(async () =>
      Response.json({ detail: "Project not found." }, { status: 422 })
    );
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root!.render(
        <CrewBundlesCard projectId="proj_missing" initialBundles={MOCK_BUNDLES} />
      );
    });
    await settle();

    await act(async () => {
      $('[data-testid="crew-install-btn-sre_reliability_crew"]')?.click();
    });
    await settle();

    expect($('[data-testid="crew-bundles-error"]')?.textContent).toContain("Project not found.");
  });

  it("is mounted on the Agents page, not only built (BOSSAPP-1566)", () => {
    // The card shipped with tests and no page imported it, so no operator could install a crew.
    // Its click-through lives in directory-keeps-the-grid.test.tsx; this pins the mount.
    const directory = readFileSync("app/agents/directory-view.tsx", "utf8");
    expect(directory).toMatch(/import \{ CrewBundlesCard \} from "\.\/crew-bundles-card"/);
    expect(directory).toContain("<CrewBundlesCard projectId={projectId} actor={actor} />");
    expect(readFileSync("app/workforce-ui.tsx", "utf8")).toContain("<DirectoryView ");
  });
});
