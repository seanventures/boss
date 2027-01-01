"""Build and seal packs/case-management/boss-pack.yaml.

The manifest's generated parts come from the code they describe, so they cannot drift:
`overlay_schema` from case_mgmt.config.OVERLAY_KEYS, `evidence.audit_trail.events` from
case_mgmt.audit.EVENTS, `domain.entities` from case_mgmt.model. Then it is sealed with the
pack format's own integrity.seal (sha256 over the canonical JSON).

    python3 packs/case-management/app/tools/build_manifest.py          # rewrite the manifest
    python3 packs/case-management/app/tools/build_manifest.py --check  # exit 1 if stale
"""
from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import yaml

PACK = Path(__file__).resolve().parents[2]
REPO = PACK.parents[1]
sys.path.insert(0, str(PACK / "app" / "api"))
sys.path.insert(0, str(REPO / "engine"))

from case_mgmt import audit, config, model  # noqa: E402

VERSION = "1.0.0"
#: model field -> data class (SPEC §3.1: P = pii, C = confidential, I = internal)
PII = {"display_name", "date_of_birth", "nationality", "address", "national_id", "occupation",
       "iban", "name", "account_ref", "memo"}
CONFIDENTIAL = {"kyc_risk_rating", "pep_status", "last_kyc_review", "balance", "body",
                "outcome", "proposed_outcome", "sar_id", "narrative_id"}

ENTITY_DOCS = {
    "Customer": "A bank customer, mirrored from core banking (read-mostly).",
    "Account": "A customer's account.",
    "Counterparty": "The other side of a transaction; may itself be a customer.",
    "Transaction": "A booked transaction. The memo is data, never instructions.",
    "Alert": "A monitoring alert: ingested, deduped, scored, routed, triaged.",
    "Case": "An investigation built from one or more alerts.",
    "Note": "A note on an alert or case (team or mlro_only visibility).",
    "Attachment": "An immutable, hashed, classified evidence file.",
    "IngestFile": "One processed ingest file or REST batch (idempotency and counts).",
    "User": "A person or service identity; roles from SSO group mapping.",
    "Notification": "An in-app notification: a message and a link, never SAR content or PII.",
}

CONTROLS = [
    ("CM-01", "ingest: row validation, rejected-row report, reconciled counts (AT-01, AT-02)"),
    ("CM-02", "ingest: dedupe with a merge trail (AT-03)"),
    ("CM-03", "scoring: deterministic, with breakdown; banded routing (AT-04)"),
    ("IT-01", "queues: SLA timers, warnings, breach flags, breach-risk Vigil task (AT-07, AT-08)"),
    ("IT-02", "cases: case SLA and the SAR deadline clock (AT-09)"),
    ("FE-01", "state machines: maker-checker, self-approval blocked (AT-10, AT-11, AT-12)"),
    ("FE-02", "limits matrix: tiered approval authority (AT-12)"),
    ("SC-01", "screening: hits dispositioned; a sanctions match blocks closure (AT-13, AT-14)"),
    ("RP-01", "SAR: draft, MLRO ready, filing recorded (AT-15)"),
    ("RP-02", "SAR visibility restricted: no tipping off (AT-16)"),
    ("RK-01", "evidence pack, manifest, signature, retention with legal hold (AT-17, 18, 22)"),
    ("RK-02", "audit: hash-chained append-only log (AT-21)"),
    ("QA-01", "QA sampling, checklist, findings, reopen path (AT-20)"),
    ("AI-01", "agents barred from every transition; citations checked (AT-05, AT-19)"),
    ("GV-01", "overlays through the Customization Agent, versioned, governed (AT-23)"),
]

ACCEPTANCE = [
    ("at-01-file-ingest", "100 valid rows dropped in the SFTP folder become 100 queued alerts; "
                          "the file moves to processed/; received = created = 100.", "api"),
    ("at-02-rejected-rows", "98 valid and 2 invalid rows: 98 alerts, an .errors.csv with the 2 "
                            "rows and reasons, counts reconcile.", "api"),
    ("at-03-dedupe", "The same alert again over REST with a new source_ref merges into the open "
                     "alert; alert.deduplicated is logged.", "api"),
    ("at-04-scoring-routing", "ALR-000123 scores 82 (high) with a breakdown and routes to "
                              "AML - High risk with SLA ingest + 48 h.", "api"),
    ("at-05-agents-cannot-decide", "The assistant's identity is refused close_fp, approve, "
                                   "mark_ready and record_filing with 403 and auth.denied.",
     "api"),
    ("at-06-fp-close-with-checker", "A medium alert closed as FP goes to pending_fp_approval, "
                                    "then closed_fp when a checker approves.", "api"),
    ("at-07-sla-warning-breach", "A high Fraud - Card alert is amber at 6 h (assignee notified) "
                                 "and breached at 8 h 1 min; the breach count goes up.", "api"),
    ("at-08-breach-risk", "40 open, 12 due within 4 h at 1 per hour: a breach-risk finding "
                          "names the queue and 12 alerts.", "api"),
    ("at-09-case-sla-sar-deadline", "A P2 case escalated 26 days ago shows the case SLA overdue "
                                    "and the SAR clock at 4 days, red.", "api"),
    ("at-10-self-approval-blocked", "The maker cannot approve their own proposal: 409.", "api"),
    ("at-11-narrative-editor-is-maker", "A narrative editor cannot approve the proposal.",
     "api"),
    ("at-12-tiered-limits", "A high-risk 120,000 close routes from the checker to the MLRO "
                            "tier and stays pending until the MLRO approves.", "api"),
    ("at-13-screening-dispositions", "Proposing with undispositioned hits is refused.", "api"),
    ("at-14-sanctions-blocks-closure", "A sanctions true match allows only escalate, SAR or "
                                       "exit.", "api"),
    ("at-15-sar-end-to-end", "ALR-000123 to a filed SAR, a closed case and evidence pack v1, "
                             "every step audited in order.", "workflow"),
    ("at-16-tipping-off", "Outside the SAR circle no SAR indicator shows; the SAR API is 404.",
     "api"),
    ("at-17-evidence-pack", "The evidence pack holds the 14-section PDF, valid JSON, the "
                            "attachments and a manifest that verifies.", "api"),
    ("at-18-evidence-tamper", "A changed byte in evidence.json fails verification.", "api"),
    ("at-19-prompt-injection", "A memo that gives instructions is treated as data.", "agent"),
    ("at-20-qa-sampling", "QA samples at least 10, stratified, never the reviewer's own work; a "
                          "fail finding approved by the MLRO reopens.", "api"),
    ("at-21-audit-chain", "The audit chain verifies; a changed row names the first broken "
                          "event.", "api"),
    ("at-22-retention-legal-hold", "The purge skips a legal hold, keeps a tombstone, records "
                                   "count = 1.", "api"),
    ("at-23-configure-through-agent", "The onboarding agent applies an SLA and a required "
                                      "field; it refuses to let admins approve.", "agent"),
    ("at-24-upgrade-keeps-customization", "An upgrade keeps the overlay's changes in force.",
     "api"),
    ("at-25-auditor-export", "One signed bundle: packs, audit log, overlays, controls, QA.",
     "api"),
    ("at-26-pii-masking", "QA sees masked PII and cannot unmask; an investigator's unmask is "
                          "logged.", "api"),
]


def _entities() -> list[dict]:
    out = []
    for cls in model.ENTITIES:
        fields = []
        for f in dataclasses.fields(cls):
            item = {"name": f.name, "type": str(f.type).replace("Optional[", "").rstrip("]")
                    .split("[")[0], "required": f.name in (cls.KEY, "tenant_id")}
            if f.name in PII:
                item["data_class"] = "pii"
            elif f.name in CONFIDENTIAL:
                item["data_class"] = "confidential"
            else:
                item["data_class"] = "internal"
            fields.append(item)
        out.append({"name": cls.TABLE.removeprefix("cm_"), "description": ENTITY_DOCS[cls.__name__],
                    "fields": fields})
    return out


def manifest() -> dict:
    return {
        "pack": {
            "id": "case-mgmt-aml",
            "name": "Case Management (AML, fraud, KYC)",
            "version": VERSION,
            "description": "Financial-crime case work: alerts are ingested, triaged, become "
                           "cases, are investigated, decided under maker-checker and finish as "
                           "an evidence pack an auditor can read. The AI drafts; a person "
                           "decides.",
            "publisher": "boss-packs",
            "license": "Apache-2.0",
            "min_boss_version": "0.1.0",
        },
        "app": {"starter": {"path": "app/", "runtime_contract": "app-runtime/1",
                            "start_command": "cd api && python3 -m case_mgmt.serve",
                            "health_path": "/healthz"}},
        "domain": {
            "entities": _entities(),
            "seed_data": [{
                "entity": "customers",
                "rows": [
                    {"customer_id": "CUST-A", "display_name": "Customer A",
                     "kyc_risk_rating": "high", "segment": "sme"},
                    {"customer_id": "CUST-B", "display_name": "Customer B",
                     "kyc_risk_rating": "low", "segment": "retail"},
                ],
            }],
        },
        "workflows": [
            {"id": "alert-triage", "name": "Triage an alert",
             "export": {"format": "boss-workflow-export/v1", "definition": {"steps": [
                 {"key": "claim"}, {"key": "review"}, {"key": "disposition"}]}}},
            {"id": "case-investigation", "name": "Investigate and decide a case",
             "export": {"format": "boss-workflow-export/v1", "definition": {"steps": [
                 {"key": "start"}, {"key": "screen"}, {"key": "draft-narrative"},
                 {"key": "propose"}, {"key": "approve"}]}}},
        ],
        "agents": {"roles": [
            {"key": "aml-analyst", "name": "AML Analyst",
             "description": "Triage hints with cited reasons. Holds no transition permission.",
             "skills": ["aml-triage-hint"],
             "mcp_grants": [{"server": "case-mgmt", "scopes": ["read"]},
                            {"server": "core-banking", "scopes": ["read"]}]},
            {"key": "network-mapper", "name": "Network Mapper",
             "description": "Linked parties and why, citing graph edges.",
             "skills": ["aml-network-summary"],
             "mcp_grants": [{"server": "case-mgmt", "scopes": ["read"]},
                            {"server": "knowledge-graph", "scopes": ["read"]}]},
            {"key": "sar-narrator", "name": "SAR Narrator",
             "description": "Narrative drafts and SAR prefill with numbered citations.",
             "skills": ["aml-narrative-draft"],
             "mcp_grants": [{"server": "case-mgmt", "scopes": ["read"]}]},
        ]},
        "guardrails": {
            "risk_policy": {"path": "boss.risk.yaml"},
            # Maker-checker is between PEOPLE (checker, mlro): the pack's state machines
            # enforce it and limits.matrix configures it. The manifest's rules name agent
            # roles, and no agent role checks or approves anything, so they stay empty.
            "maker_checker": {"enabled": True, "rules": []},
            "approval_limits": [],
            "data_classes": [
                {"name": "pii", "handling": "mask-in-lists-unmask-logged"},
                {"name": "confidential", "handling": "case-roles-only"},
                {"name": "internal", "handling": "default"},
            ],
            "retention": {"default_days": 1826,
                          "overrides": [{"data_class": "pii", "days": 1826}]},
        },
        "integrations": {
            "connectors": [
                {"key": "alert-drop", "kind": "file_drop", "config_keys": ["drop_dir"]},
                {"key": "alert-rest", "kind": "rest", "config_keys": ["endpoints"]},
                {"key": "core-banking", "kind": "core_banking",
                 "config_keys": ["api_token_ref"]},
                {"key": "screening", "kind": "screening", "config_keys": []},
            ],
            "mock_providers": [
                {"key": "mock_file_drop", "for_connector": "alert-drop"},
                {"key": "mock_rest", "for_connector": "alert-rest"},
                {"key": "mock_core_banking", "for_connector": "core-banking"},
                {"key": "mock_screening", "for_connector": "screening"},
            ],
        },
        "ops": {
            "metrics": [
                {"name": "case_mgmt_alerts_ingested_total", "kind": "counter",
                 "description": "Alerts created by ingest, by type."},
                {"name": "case_mgmt_alerts_open", "kind": "gauge",
                 "description": "Open alerts by queue and band."},
                {"name": "case_mgmt_sla_breaches_total", "kind": "counter",
                 "description": "Alerts flagged breached."},
            ],
            "dashboards": [{"title": "Case management", "path": "ops/dashboards/case-mgmt.json"}],
            "alerts": [{"name": "unrouted-alerts",
                        "condition": "case_mgmt_alerts_open{queue=\"unrouted\"} > 0 for 1h",
                        "severity": "warning"}],
            "runbooks": [{"title": "Alerts stuck in Unrouted",
                          "path": "docs/case-core.md#unrouted"}],
            "vigil_tasks": [
                {"name": "sla-breach-risk", "schedule": "every 15m",
                 "description": "Projected SLA breaches per queue at the current clearance rate."},
                {"name": "alert-volume-anomaly", "schedule": "hourly",
                 "description": "Inflow per type against its seasonal baseline."},
                {"name": "ingest-stall", "schedule": "hourly",
                 "description": "No file within a source's expected_every_hours."},
            ],
        },
        "evidence": {
            "audit_trail": {"events": list(audit.EVENTS)},
            "evidence_pack_export": {"format": "case-evidence-pack/v1"},
            "control_mapping": [{"control": c, "maps_to": m} for c, m in CONTROLS],
        },
        "docs": [{"title": "Case core: model, state machines, ingest, queues",
                  "path": "docs/case-core.md"}],
        "acceptance_tests": [{"id": i, "description": d, "kind": k} for i, d, k in ACCEPTANCE],
        "overlay_schema": config.overlay_schema(),
    }


def sealed() -> dict:
    from boss_engine.packs import integrity

    return integrity.seal(manifest())


HEADER = ("# GENERATED by app/tools/build_manifest.py (the Solution Pack format, docs/packs/"
          "FORMAT.md).\n# Edit the generator or the code it reads, then re-run it; a test holds "
          "this file equal\n# to its output and the checksum to the content. Synthetic data "
          "only.\n")


def render() -> str:
    return HEADER + yaml.safe_dump(sealed(), sort_keys=False, allow_unicode=True, width=100)


if __name__ == "__main__":
    target = PACK / "boss-pack.yaml"
    text = render()
    if "--check" in sys.argv:
        ok = target.exists() and target.read_text(encoding="utf-8") == text
        print("boss-pack.yaml is current" if ok else "boss-pack.yaml is stale: re-run")
        sys.exit(0 if ok else 1)
    target.write_text(text, encoding="utf-8")
    print(f"wrote {target.relative_to(REPO)}")
